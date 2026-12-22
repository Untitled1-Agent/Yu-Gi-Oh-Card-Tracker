"""Applies automatic catalog updates to the base card database, and undoes them (docs/Updates.md).

:func:`run` is the job: check the sources, let :mod:`catalog_auto` decide, guard, back up, write, record. The
owner's edits live in the overlay and are never written here. Undo works on the stored before and after of every
changed card and leaves alone what a collection, a deck or a local edit uses, or what changed since.
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import json
import logging
import os
import re
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

from src.core.audit import audit
from src.core.file_locks import lock_for
from src.core.persistence import persistence
from src.services import catalog_auto, catalog_base, catalog_duplicates, catalog_sets, yugipedia_sets
from src.services.offload import io_bound
from src.services.catalog_printings import PrintingStore
from src.services.sources import Checked, SourceClient, SourceError, iso, now, read_json, write_atomic, write_json

logger = logging.getLogger(__name__)

YGO_API = "https://db.ygoprodeck.com/api/v7/"
KEEP_UPDATES = 60  # undo records; older ones are deleted
RawCard = Dict[str, Any]


class UpdateRefused(Exception):
    """The update was not applied and nothing changed."""


def _without_prices(card: Optional[RawCard]) -> Optional[RawCard]:
    if card is None:
        return None
    bare = {k: v for k, v in card.items() if k != "card_prices"}
    bare["card_sets"] = [{k: v for k, v in s.items() if k != "set_price"} for s in card.get("card_sets") or []]
    return bare


def check_cards(value: Any) -> Checked:
    cards = value["data"]
    if not all(isinstance(c["id"], int) and c["name"] and c["type"] for c in cards):
        return Checked(0, "a card without id, name or type")
    return Checked(sum(len(c.get("card_sets") or []) for c in cards) + len(cards),
                   None if cards else "no cards")


def check_sets(value: Any) -> Checked:
    good = [s for s in value if s["set_name"] and s["set_code"]]
    return Checked(len(good), None if good else "no sets")


class CatalogUpdates:
    def __init__(self, client: SourceClient, service: Any = None, store: Optional[PrintingStore] = None,
                 today: Optional[Callable[[], str]] = None):
        self.client = client
        self._service = service
        self.store = store or PrintingStore()
        self.today = today or (lambda: client.clock().date().isoformat())

    @property
    def service(self) -> Any:
        if self._service is None:
            from src.services.ygo_api import ygo_service

            return ygo_service
        return self._service

    # sources -------------------------------------------------------------

    async def fetch_sets(self) -> int:
        rows = await self.client.download("ygoprodeck_sets", YGO_API + "cardsets.php", check=check_sets)
        if rows is None:
            return 0
        count = await self.service.store_set_list(rows)
        await self.client.keep("ygoprodeck_sets")
        return count

    async def version(self) -> str:
        data = await self.client.json(YGO_API + "checkDBVer.php")
        try:
            return str(data[0]["database_version"])
        except (LookupError, TypeError) as exc:
            raise SourceError("ygoprodeck", "the version answer has another format") from exc

    async def run(self, progress: Callable[[str], None] = lambda _: None, dry_run: bool = False) -> Dict[str, Any]:
        """The daily job. Downloads only what changed, then updates every language on disk."""
        service = self.service
        if not service.database_languages():
            await service.load_card_database("en")  # first start: the full download
        languages = sorted(service.database_languages(), key=lambda lang: (lang != "en", lang))
        version = await self.version()
        state = await io_bound(read_json, self.store.path("state")) or {}
        done = state.get("versions") or {}
        sets_changed = version != state.get("sets_version")
        if sets_changed:
            progress("set list")
            await self.fetch_sets()
        yugipedia = await io_bound(self.client.store.read, yugipedia_sets.DOCUMENT) or yugipedia_sets.empty()
        rows = await io_bound(yugipedia_sets.printings, yugipedia)
        codes = None  # what the sources say per set code: from the English cards, used for every language
        stamp = f"{version}/{yugipedia.get('checked_at') or '-'}/{self.today()}"
        result: Dict[str, Any] = {"version": version, "languages": {}}
        for language in languages:
            if done.get(language) == stamp and not dry_run:
                continue
            progress(f"cards ({language})")
            name = f"ygoprodeck_{language}"
            previous = await io_bound(self.client.store.read, name)
            new = None
            if not str(done.get(language) or "").startswith(f"{version}/") or previous is None:
                params = {} if language == "en" else {"language": language}
                new = await self.client.download(name, YGO_API + "cardinfo.php", params, check=check_cards, reuse=False)
            if codes is None:
                english = new or previous if language == "en" else await io_bound(self.client.store.read, "ygoprodeck_en")
                codes = await io_bound(self.facts, english or new or previous, rows if english else [])
            result["languages"][language] = await self.apply(language, new or previous, previous, rows, dry_run, codes)
            if dry_run:
                self.client._held.pop(name, None)
                await io_bound(self.client.store.drop_held, "ygoprodeck", name)
                continue
            if new is not None:
                await self.client.keep(name)
            done[language] = stamp
            await io_bound(write_json, self.store.path("state"), {"versions": done, "sets_version": version})
        await self.client.succeeded("ygoprodeck")
        totals = [r["counts"] for r in result["languages"].values()]
        result["changed"] = sum(t["cards"] + t["printings"] + t["fields"] for t in totals)
        return result

    # apply ---------------------------------------------------------------

    def facts(self, download: Mapping[str, Any], rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        return catalog_auto.facts(download["data"], rows, self.today())

    async def apply(self, language: str, ygo: Mapping[str, Any], previous: Optional[Mapping[str, Any]],
                    rows: List[Dict[str, Any]], dry_run: bool = False,
                    codes: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Plan and write one language. With ``dry_run`` only the plan is returned."""
        service = self.service
        await service.fetch_all_sets()
        await service.load_card_database(language)
        async with service._catalog_write(language):
            if not await io_bound(service._is_migrated, language):
                raise UpdateRefused(f"The one-time move of local edits ({language}) is not finished yet")
            plan, new_base, old_base, view, before = await io_bound(self._plan, language, ygo, previous, rows, codes)
            summary = {"counts": plan.counts(), "changes": plan.changes[:200], "review": plan.review[:200],
                       "announced": len(plan.announced)}
            if dry_run:
                return summary
            write = asyncio.ensure_future(io_bound(self._write, language, plan, new_base, old_base, view, before))
            try:
                # Once the file is being written, a cancelled job still finishes this step.
                summary["update_id"] = await asyncio.shield(write)
            finally:
                await asyncio.wait([write])
                if not write.cancelled() and write.exception() is None and new_base != old_base:
                    service._publish_view(language, view)
        await io_bound(self._save_facts, language, plan)
        return summary

    def _plan(self, language: str, ygo: Mapping[str, Any], previous: Optional[Mapping[str, Any]],
              rows: List[Dict[str, Any]], codes: Optional[Dict[str, Dict[str, Any]]] = None) -> Tuple[Any, List[RawCard], List[RawCard], Any, List[RawCard]]:
        from src.services.ygo_api import _serialize_cards, parse_cards_data

        service = self.service
        doc = service._strict_overlay()["languages"].get(language)
        old_base = service._read_db_file(language)
        old_view = service._view_of(old_base, doc)[0]
        shown = _serialize_cards(old_view)
        fresh = _serialize_cards(parse_cards_data(ygo["data"]))
        clean, _ = catalog_base.unbake(copy.deepcopy(old_base), fresh, doc)
        clean = _serialize_cards(parse_cards_data(clean))
        before_download = _serialize_cards(parse_cards_data(previous["data"])) if previous else []
        plan = catalog_auto.plan(catalog_auto.Inputs(
            language=language, base=clean, view=shown, overlay=doc, ygo=fresh,
            previous={c["id"]: c for c in before_download}, yugipedia_rows=rows,
            yugipedia_cards=catalog_duplicates.load_yugipedia_cards(), set_date=self._set_dates(),
            today=self.today(), codes=codes, decided=frozenset(self.store.review()["decided"])))
        new_base = _serialize_cards(parse_cards_data(plan.base))
        preferred = {s.variant_id for c in old_view for s in c.card_sets if s.variant_id}
        view, stats = service._view_of(new_base, doc, preferred)
        if stats.get("errors"):
            raise UpdateRefused(f"{stats['errors']} local edits could not be applied to the new data")
        catalog_base.check_view(old_view, view, doc)
        self._check_untouched(clean, new_base)
        return plan, new_base, old_base, view, shown

    @staticmethod
    def _check_untouched(old: List[RawCard], new: List[RawCard]) -> None:
        """A second, simple check on the file itself: every card and printing is still there, unchanged but for
        its price, and in the same order."""
        after = {}
        for card in new:
            after.setdefault(card["id"], card)
        if [c["id"] for c in new[:len(old)]] != [c["id"] for c in old]:
            raise UpdateRefused("the update would drop or reorder cards")
        doubled = _doubled_ids(old)
        for card in old:
            if card["id"] in doubled:
                continue
            kept = (_without_prices(after[card["id"]]) or {})["card_sets"]
            mine = (_without_prices(card) or {})["card_sets"]
            if kept[:len(mine)] != mine:
                raise UpdateRefused(f"the update would change existing printings of card {card['id']}")

    def _set_dates(self) -> Callable[[str, str], Optional[str]]:
        registry = self.service._set_registry
        prefixes: Dict[str, List[str]] = {}
        dates: Dict[Tuple[str, str], str] = {}
        for entry in registry.values():
            code, day = str(entry.get("code") or "").upper(), entry.get("date")
            if day:
                prefixes.setdefault(code, []).append(day)
                for name in [entry.get("name"), *(entry.get("names") or [])]:
                    dates[(code, catalog_sets.name_key(name))] = day

        def find(set_code: str, set_name: str) -> Optional[str]:
            prefix = catalog_sets.prefix_of(set_code).upper()
            # Without the set's own name, only a date that holds for every set with this prefix counts.
            return dates.get((prefix, catalog_sets.name_key(set_name))) or max(prefixes.get(prefix) or [""]) or None

        return find

    def _write(self, language: str, plan: Any, new_base: List[RawCard], old_base: List[RawCard], view: Any,
               before: List[RawCard]) -> Optional[str]:
        from src.services.ygo_api import _serialize_cards

        service, path = self.service, self.service._get_db_file(language)
        if new_base == old_base:
            return None
        with lock_for(path):
            if service._read_db_file(language) != old_base:
                raise UpdateRefused("the card database changed while the update was prepared; it runs again later")
            self._backup_once(language, path)
            old = {c["id"]: c for c in old_base}
            cards = {str(c["id"]): [_without_prices(old.get(c["id"])), _without_prices(c)] for c in new_base
                     if _without_prices(old.get(c["id"])) != _without_prices(c)}
            record_id = None
            counts = plan.counts()
            summary = (f"Automatic catalog update ({language}): {counts['cards']} new cards, {counts['printings']} new "
                       f"printings, {counts['fields']} changed values")
            if cards:
                record_id = str(uuid.uuid4())
                self._save_record({"id": record_id, "language": language, "at": iso(now()), "summary": summary,
                                   "counts": counts, "changes": plan.changes, "cards": cards})
            with audit.batch("Automatic catalog update", reason=summary):
                service._save_json_file(path, new_base)
                service.overlay.unsaved.pop(language, None)
                service._audit_catalog(language, before, _serialize_cards(view))
        return record_id

    def _save_facts(self, language: str, plan: Any) -> None:
        """The derived files. The card database is already safe; if this fails the next run writes them again."""
        if language == "en" or not self.store.announced():
            self.store.save(plan.codes)
            self.store.save_announced(plan.announced)
        self.store.save_review(language, plan.review)

    # backup and undo -----------------------------------------------------

    def _backup_once(self, language: str, path: str) -> None:
        """One untouched copy of the database from before the first automatic update."""
        target = os.path.join(self.store.directory, "backup", f"{os.path.basename(path)}.gz")
        if os.path.exists(target):
            return
        with open(path, "rb") as handle:
            data = handle.read()
        write_atomic(target, gzip.compress(data, 6))
        with gzip.open(target, "rb") as handle:
            if handle.read() != data:
                raise UpdateRefused("the backup copy could not be verified")

    def _record_path(self, record_id: str) -> str:
        if not re.fullmatch(r"[0-9a-f-]{36}", record_id):
            raise LookupError("No such update")
        return os.path.join(self.store.directory, "updates", f"{record_id}.json.gz")

    def _save_record(self, record: Dict[str, Any]) -> None:
        write_atomic(self._record_path(record["id"]),
                     gzip.compress(json.dumps(record, ensure_ascii=False).encode("utf-8"), 6))
        with lock_for(self.store.path("updates")):
            listed = self.updates()
            listed.append({k: record[k] for k in ("id", "language", "at", "summary", "counts")})
            for old in listed[:-KEEP_UPDATES]:
                try:
                    os.remove(self._record_path(old["id"]))
                except OSError:
                    pass
            write_json(self.store.path("updates"), listed[-KEEP_UPDATES:])

    def updates(self) -> List[Dict[str, Any]]:
        return read_json(self.store.path("updates")) or []

    def _references(self) -> Tuple[Set[int], Set[str]]:
        """Card and printing ids that collections and decks use. Unreadable files stop the undo."""
        cards: Set[int] = set()
        printings: Set[str] = set()
        for filename in persistence.list_collections():
            for card in persistence.load_collection(filename).cards:
                cards.add(card.card_id)
                printings.update(v.variant_id for v in card.variants if v.variant_id)
        for folder, _, files in os.walk(persistence.decks_dir):
            for name in files:
                if name.endswith(".ydk"):
                    with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as handle:
                        cards.update(int(line) for line in handle.read().split() if line.isdigit())
        return cards, printings

    async def undo(self, update_id: str) -> Dict[str, Any]:
        """Take one automatic update back. ``kept`` lists cards left as they are and why."""
        listed = next((u for u in await io_bound(self.updates) if u["id"] == update_id), None)
        if listed is None:
            raise LookupError("No such update")
        if listed.get("undone"):
            raise UpdateRefused("This update is already undone")
        language, service = listed["language"], self.service
        await service.load_card_database(language)
        async with service._catalog_write(language):
            view, result = await io_bound(self._undo, update_id, language)
            service._publish_view(language, view)
        return result

    def _undo(self, update_id: str, language: str) -> Tuple[Any, Dict[str, Any]]:
        from src.services.ygo_api import _serialize_cards

        service, path = self.service, self.service._get_db_file(language)
        with gzip.open(self._record_path(update_id), "rb") as handle:
            record = json.loads(handle.read())
        used_cards, used_printings = self._references()
        with lock_for(path):
            doc = service._strict_overlay()["languages"].get(language) or {}
            edited = doc.get("cards") or {}
            base = service._read_db_file(language)
            old_view = service._view_of(base, doc)[0]
            kept, removed, result = [], [], []
            for card in base:
                pair = record["cards"].get(str(card["id"]))
                if pair is None:
                    result.append(card)
                    continue
                before, after = pair
                if _without_prices(card) != after:
                    kept.append({"card_id": card["id"], "reason": "changed since"})
                    result.append(card)
                    continue
                local = (edited.get(str(card["id"])) or {}).get("variants") or {}
                if before is None:
                    ids = {s["variant_id"] for s in card.get("card_sets") or []}
                    if card["id"] in used_cards or ids & used_printings or str(card["id"]) in edited:
                        kept.append({"card_id": card["id"], "reason": "in use"})
                        result.append(card)
                    else:
                        removed += [(card["id"], i) for i in ids]
                    continue
                had = {s["variant_id"] for s in before["card_sets"]}
                sets = []
                for s in card.get("card_sets") or []:
                    if s["variant_id"] not in had:
                        if s["variant_id"] not in used_printings and s["variant_id"] not in local:
                            removed.append((card["id"], s["variant_id"]))
                            continue
                        kept.append({"card_id": card["id"], "variant_id": s["variant_id"], "reason": "in use"})
                    sets.append(s)
                back = {**before, "card_sets": sets}
                if "card_prices" in card:
                    back["card_prices"] = card["card_prices"]
                result.append(back)
            view, stats = service._view_of(result, doc)
            if stats.get("errors"):
                raise UpdateRefused("local edits could not be applied to the earlier data")
            catalog_base.check_view(old_view, view, doc, allow_removed=removed)
            with audit.batch("Undo automatic catalog update", reason=record["summary"]):
                service._save_json_file(path, result)
                service.overlay.unsaved.pop(language, None)
                service._audit_catalog(language, _serialize_cards(old_view), _serialize_cards(view))
        # The next run must not bring the same changes back.
        when = iso(now())
        with lock_for(self.store.path("review")):
            review = self.store.review()
            for change in record["changes"]:
                review["decided"][change["id"]] = {"decision": "undone", "at": when}
            write_json(self.store.path("review"), {"schema_version": 1, **review})
        with lock_for(self.store.path("updates")):
            listed = self.updates()
            for entry in listed:
                if entry["id"] == update_id:
                    entry["undone"] = when
            write_json(self.store.path("updates"), listed)
        return view, {"id": update_id, "reverted": len(record["cards"]) - len({k["card_id"] for k in kept}), "kept": kept}

    # review list ---------------------------------------------------------

    async def accept(self, ids: List[str]) -> Dict[str, Any]:
        """Apply review items the owner chose. That is the owner's decision, so it goes into the overlay."""
        from src.core.models import ApiCardSet
        from src.core.utils import generate_variant_id
        from src.services.catalog_update import _now, normalize_rarity, update_job

        items = [i for i in (await io_bound(self.store.review))["items"] if i["id"] in set(ids)]
        result: Dict[str, Any] = {"applied": 0, "skipped": []}
        for language in sorted({i["language"] for i in items}):
            fields: Dict[int, Dict[str, Any]] = {}
            expected: Dict[int, Dict[str, Any]] = {}
            printings, chosen = [], []
            for item in (i for i in items if i["language"] == language):
                if item["kind"] == "field":
                    fields.setdefault(item["card_id"], {})[item["field"]] = item["proposed"]
                    expected.setdefault(item["card_id"], {})[item["field"]] = item["current"]
                elif item["kind"] == "printing" and normalize_rarity(item["rarity"]):
                    printings.append((item["card_id"], ApiCardSet(
                        variant_id=generate_variant_id(item["card_id"], item["set_code"], item["rarity"], item["image_id"]),
                        set_name=item["set_name"], set_code=item["set_code"], set_rarity=item["rarity"],
                        card_image_id=item["image_id"])))
                else:
                    result["skipped"].append({"id": item["id"], "reason": "cannot be imported"})
                    continue
                chosen.append(item)
            done = await self.service.apply_reviewed_update(fields, [], printings, language=language, expected=expected)
            if done.get("undo"):
                await io_bound(update_job._save_undo, {"id": done["undo"]["id"], "at": _now(), "parts": [done["undo"]]})
            result["applied"] += done["fields"] + done["printings"]
            result["skipped"] += done["skipped"]
            missed = {(s.get("card_id"), s.get("field"), s.get("set_code")) for s in done["skipped"]}
            chosen = [i for i in chosen if (i["card_id"], i.get("field"), i.get("set_code")) not in missed
                      and (i["card_id"], None, None) not in missed]
            await io_bound(self.store.decide, [i["id"] for i in chosen], "applied", iso(now()))
        return result


def _doubled_ids(cards: List[RawCard]) -> Set[int]:
    seen: Set[int] = set()
    doubled: Set[int] = set()
    for card in cards:
        (doubled if card["id"] in seen else seen).add(card["id"])
    return doubled
