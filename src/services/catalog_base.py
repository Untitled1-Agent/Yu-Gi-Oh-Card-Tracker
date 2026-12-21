"""The base card database and the view on top of it (#643).

``data/db/card_db*.json`` is the **base**: what the sources say, without the owner's edits. The app works on
the **view**: the base with the catalog overlay applied (``catalog_overlay.apply_overlay``). Everything that
edits the catalog changes the view and hands it to ``save_card_database``. This module works out which part
of that view belongs in the base, so a local edit is never written there:

* :func:`base_from_view` compares the view with what base + overlay gives, and only carries over what the
  overlay does not explain (a source update, a Cardmarket link, ...). Nothing the view holds is lost: a
  value that fits nowhere else goes into the base.
* :func:`find_baked` lists edits that older versions wrote into the base.
* :func:`unbake` takes them out again during a refresh, when the upstream value is at hand.
* :func:`check_view` is the guard every automatic update has to pass before anything is written.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from src.core.models import ApiCard, ApiCardSet
from src.core.utils import generate_variant_id
from src.services import catalog_overlay
from src.services.catalog_corrections import _AFFECTED_IDS

RawCard = Dict[str, Any]
Parse = Callable[[Sequence[Mapping[str, Any]]], List[ApiCard]]


class CatalogGuardError(RuntimeError):
    """An update would have changed or lost something it must not touch. Nothing was written."""

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        shown = "; ".join(self.problems[:5])
        more = f" and {len(self.problems) - 5} more" if len(self.problems) > 5 else ""
        super().__init__(f"Catalog update refused, nothing changed: {shown}{more}")


def dump_card(card: ApiCard) -> RawCard:
    return card.model_dump(mode="json", by_alias=True, exclude_unset=True)


def _full(model: Any) -> Dict[str, Any]:
    """Every field with its default: an absent key and an empty value compare equal."""
    return model.model_dump(mode="json", by_alias=True)


def _touches(raw: Mapping[str, Any], entries: Mapping[str, Any], prefixes: Set[str]) -> bool:
    if str(raw.get("id")) in entries or raw.get("id") in _AFFECTED_IDS:
        return True
    return bool(prefixes) and any(
        catalog_overlay._prefix(str(s.get("set_code") or "")) in prefixes for s in raw.get("card_sets") or [])


def _rule_prefixes(lang_doc: Optional[Mapping[str, Any]]) -> Set[str]:
    found: Set[str] = set()
    for rule in (lang_doc or {}).get("set_rules") or []:
        found.update(str(rule[k]) for k in ("old", "prefix") if rule.get(k))
    return found


class Rendered:
    """Base + overlay for the cards an overlay touches (the others are the base record itself)."""

    def __init__(self, base: Sequence[RawCard], lang_doc: Optional[Mapping[str, Any]], parse: Parse):
        entries = (lang_doc or {}).get("cards") or {}
        prefixes = _rule_prefixes(lang_doc)
        positions = [i for i, raw in enumerate(base) if _touches(raw, entries, prefixes)]
        cards = parse([base[i] for i in positions])
        self._keep = [list(c.card_sets) for c in cards]  # alive, so the ids below stay unique
        origin_card = {id(card): pos for card, pos in zip(cards, positions)}
        self.origin_variant = {id(v): i for sets in self._keep for i, v in enumerate(sets)}
        view, _ = catalog_overlay.apply_overlay(cards, lang_doc)
        self.touched = set(positions)
        self.at: Dict[int, ApiCard] = {}      # base position -> card as shown
        self.local: List[ApiCard] = []        # cards only the overlay has
        for card in view:
            pos = origin_card.get(id(card))
            if pos is None:
                self.local.append(card)
            else:
                self.at[pos] = card


def render(base: Sequence[RawCard], lang_doc: Optional[Mapping[str, Any]], parse: Parse) -> List[RawCard]:
    """The view as raw records, in base order."""
    shown = Rendered(base, lang_doc, parse)
    out = []
    for i, raw in enumerate(base):
        if i not in shown.touched:
            out.append(raw)
        elif i in shown.at:
            out.append(dump_card(shown.at[i]))
    return out + [dump_card(c) for c in shown.local]


# --------------------------------------------------------------------------- view -> base


def base_from_view(view: Sequence[ApiCard], base: Sequence[RawCard], lang_doc: Optional[Mapping[str, Any]],
                   parse: Parse) -> List[RawCard]:
    """The base that, with the overlay on top, shows ``view``. Returns ``base``'s own records where nothing
    but the overlay differs, so an unchanged base stays equal."""
    shown = Rendered(base, lang_doc, parse)
    waiting: Dict[Any, List[int]] = {}
    for i, raw in enumerate(base):
        if i not in shown.touched or i in shown.at:
            waiting.setdefault(raw.get("id"), []).append(i)
    local = {card.id: card for card in shown.local}
    entries = (lang_doc or {}).get("cards") or {}

    kept: Dict[int, RawCard] = {i: raw for i, raw in enumerate(base) if i in shown.touched and i not in shown.at}
    appended: List[RawCard] = []
    for card in view:
        now = dump_card(card)
        slots = waiting.get(card.id)
        if slots:
            i = slots.pop(0)
            if i not in shown.touched:
                kept[i] = base[i] if now == base[i] else now
                continue
            expected = shown.at[i]
            kept[i] = _merge_card(base[i], expected, shown.origin_variant, card)
            continue
        if card.id in local:
            expected = local.pop(card.id)
            if _full(card) == _full(expected):
                continue
            appended.append(now)  # a change to a local card that the overlay does not hold: keep it
            continue
        appended.append(_without_local(now, entries.get(str(card.id))))
    return [kept[i] for i in sorted(kept)] + appended


def _merge_card(base: RawCard, expected: ApiCard, origin: Mapping[int, int], card: ApiCard) -> RawCard:
    now, shown = _full(card), _full(expected)
    if now == shown:
        return base
    out = dict(base)
    for key, value in now.items():
        if key != "card_sets" and shown.get(key) != value:
            out[key] = value
    base_sets = list(base.get("card_sets") or [])
    if now["card_sets"] == shown["card_sets"]:
        return out
    by_id: Dict[Any, ApiCardSet] = {}
    by_key: Dict[Any, ApiCardSet] = {}
    for variant in expected.card_sets:
        by_id.setdefault(variant.variant_id, variant)
        by_key.setdefault(catalog_overlay._variant_key(variant), variant)
    drop: Set[int] = {origin[id(v)] for v in expected.card_sets if id(v) in origin}
    changed: Dict[int, Dict[str, Any]] = {}
    added: List[Dict[str, Any]] = []
    for variant in card.card_sets:
        raw = _full(variant)
        known = by_id.get(raw.get("variant_id")) if raw.get("variant_id") else None
        if known is None:
            known = by_key.get(catalog_overlay._identity_key(
                raw.get("set_code"), raw.get("set_rarity"), raw.get("card_image_id"), raw.get("set_name")))
        if known is None:
            added.append(variant.model_dump(mode="json", by_alias=True, exclude_unset=True))
            continue
        before = _full(known)
        delta = {k: v for k, v in raw.items() if before[k] != v}
        index = origin.get(id(known))
        if index is not None:
            drop.discard(index)
            if delta:
                changed[index] = {**base_sets[index], **delta}
        elif delta:
            added.append(raw)  # the overlay's own printing, changed outside it: the base keeps the newer one
    out["card_sets"] = [changed.get(i, raw) for i, raw in enumerate(base_sets) if i not in drop] + added
    return out


def _without_local(raw: RawCard, entry: Optional[Mapping[str, Any]]) -> RawCard:
    """A card new to the base, without the printings the overlay adds by itself."""
    ops = (entry or {}).get("variants") or {}
    adds = {vid for vid, op in ops.items() if op.get("op") == "add"}
    if not adds:
        return raw
    return {**raw, "card_sets": [s for s in raw.get("card_sets") or [] if s.get("variant_id") not in adds]}


# --------------------------------------------------------------------------- edits baked into the base


def find_baked(base: Sequence[RawCard], lang_doc: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Base values that equal a local edit: written there by versions before #643 (or upstream agrees now)."""
    found: List[Dict[str, Any]] = []
    entries = (lang_doc or {}).get("cards") or {}
    if not entries:
        return found
    for raw in base:
        entry = entries.get(str(raw.get("id")))
        if not entry:
            continue
        where = {"card_id": raw["id"], "name": raw.get("name")}
        if entry.get("card") is not None:
            found.append({**where, "kind": "card"})
        for key, value in (entry.get("fields") or {}).items():
            if raw.get(key) == value:
                found.append({**where, "kind": "field", "field": key})
        sets = {s.get("variant_id"): s for s in raw.get("card_sets") or []}
        for vid, op in (entry.get("variants") or {}).items():
            variant = sets.get(vid)
            if variant is None or op.get("op") == "delete":
                continue
            data = op.get("data") or {}
            if op["op"] == "add" or data and all(variant.get(k) == v for k, v in data.items()):
                found.append({**where, "kind": f"variant_{op['op']}", "variant_id": vid,
                              "set_code": variant.get("set_code")})
    return found


def unbake(base: Sequence[RawCard], upstream: Sequence[RawCard],
           lang_doc: Optional[Mapping[str, Any]]) -> Tuple[List[RawCard], Dict[str, int]]:
    """The base without local edits, using a fresh download for the original values.

    Every step only removes what the overlay puts back unchanged, so the view stays the same:

    * a local card leaves when the overlay holds the card and all its printings,
    * an added printing leaves when the overlay holds it (unless upstream lists it too),
    * an edited printing gets its original set code, rarity and artwork back,
    * a renamed prefix is turned back where upstream still lists the printing under the old one.

    Card fields need no step: a refresh takes them from upstream.
    """
    counts: Counter = Counter()
    if not lang_doc or not (lang_doc.get("cards") or lang_doc.get("set_rules")):
        return list(base), {}
    fresh = {raw.get("id"): raw for raw in upstream}
    entries = lang_doc.get("cards") or {}
    renames = [r for r in lang_doc.get("set_rules") or [] if r.get("op") == "rename"]
    new_prefixes = {r["new"] for r in renames}
    rules = catalog_overlay._RuleMapper(lang_doc.get("set_rules") or [])
    out: List[RawCard] = []
    for raw in base:
        entry = entries.get(str(raw.get("id"))) or {}
        ops = entry.get("variants") or {}
        sets = raw.get("card_sets") or []
        up = fresh.get(raw.get("id"))
        if not ops and entry.get("card") is None and not any(
                catalog_overlay._prefix(str(s.get("set_code") or "")) in new_prefixes for s in sets):
            out.append(raw)
            continue
        adds = {vid for vid, op in ops.items() if op.get("op") == "add"}
        if entry.get("card") is not None and up is None and all(s.get("variant_id") in adds for s in sets):
            counts["cards"] += 1
            continue
        up_sets = (up or {}).get("card_sets") or []
        up_keys = {(s.get("set_code"), s.get("set_rarity")): s for s in up_sets}
        cleaned: List[Dict[str, Any]] = []
        for s in sets:
            op = ops.get(s.get("variant_id"))
            if op and op.get("op") == "add":
                if (s.get("set_code"), s.get("set_rarity")) not in up_keys and _holds(op, s):
                    counts["variants_added"] += 1
                    continue
            elif op and op.get("op") == "edit" and op.get("match"):
                data, match = op.get("data") or {}, op["match"]
                if data and all(s.get(k) == v for k, v in data.items()) and match.get("set_code") is not None:
                    original = up_keys.get((match.get("set_code"), match.get("set_rarity")))
                    s = {**s, "set_code": match["set_code"], "set_rarity": match.get("set_rarity") or s["set_rarity"]}
                    if match.get("card_image_id") is not None:
                        s["card_image_id"] = match["card_image_id"]
                    for key in set(data) - {"set_code", "set_rarity", "card_image_id"} if original else ():
                        s.pop(key, None)  # the overlay sets it again
                        if original.get(key) is not None:
                            s[key] = original[key]
                    counts["variants_edited"] += 1
            elif not op:
                s = _unrename(raw["id"], s, renames, rules, up_keys, counts)
            cleaned.append(s)
        out.append(raw if cleaned == sets else {**raw, "card_sets": cleaned})
    return out, dict(counts)


def _holds(op: Mapping[str, Any], raw: Mapping[str, Any]) -> bool:
    """The overlay's printing says everything this record says."""
    data = op.get("data") or {}
    return all(value is None or key in ("variant_id", "set_price") or data.get(key) == value
               for key, value in raw.items())


def _unrename(card_id: int, raw: Dict[str, Any], renames: Sequence[Mapping[str, Any]], rules: Any,
              upstream: Mapping[Tuple[Any, Any], Any], counts: Counter) -> Dict[str, Any]:
    code = str(raw.get("set_code") or "")
    prefix = catalog_overlay._prefix(code)
    if (code, raw.get("set_rarity")) in upstream:
        return raw
    for rule in reversed(renames):
        if rule["new"] != prefix:
            continue
        old = catalog_overlay._with_prefix(code, rule["old"])
        if (old, raw.get("set_rarity")) not in upstream or rules.code(old) != code:
            continue
        # A printing that was always called this has the id of this code; leave it alone.
        if raw.get("variant_id") == generate_variant_id(card_id, code, raw.get("set_rarity"),
                                                        raw.get("card_image_id")):
            continue
        counts["renames"] += 1
        return {**raw, "set_code": old}
    return raw


# --------------------------------------------------------------------------- guard


def _printings(view: Iterable[Any]) -> Dict[Tuple[int, str], Tuple[Any, Any, Any]]:
    out: Dict[Tuple[int, str], Tuple[Any, Any, Any]] = {}
    for card in view:
        for s in card.card_sets:
            if s.variant_id:
                out.setdefault((card.id, s.variant_id), (s.set_code, s.set_rarity, s.image_id))
    return out


def check_view(before: Sequence[ApiCard], after: Sequence[ApiCard], lang_doc: Optional[Mapping[str, Any]],
               *, allow_removed: Iterable[Tuple[int, str]] = (),
               allow_changed: Iterable[Tuple[int, str]] = ()) -> None:
    """Raise :class:`CatalogGuardError` unless ``after`` keeps everything ``before`` promised:

    * every card is still there,
    * every printing keeps its id, set code, rarity and artwork (collections refer to them),
    * every local card edit is in effect, and nothing deleted locally came back.
    """
    problems: List[str] = []
    now_cards = {}
    for card in after:
        now_cards.setdefault(card.id, card)
    removed, changed = set(allow_removed), set(allow_changed)
    old, new = _printings(before), _printings(after)
    for card in before:
        if card.id not in now_cards and not any((card.id, s.variant_id) in removed for s in card.card_sets):
            problems.append(f"card {card.id} ({card.name}) would disappear")
    for key, identity in old.items():
        if key not in new:
            if key not in removed and key[0] in now_cards:
                problems.append(f"printing {identity[0]} ({identity[1]}) of card {key[0]} would disappear")
        elif new[key] != identity and key not in changed and not (
                identity[2] is None and new[key][:2] == identity[:2]):  # a missing artwork id may be filled in
            problems.append(f"printing {identity[0]} ({identity[1]}) of card {key[0]} would become "
                            f"{new[key][0]} ({new[key][1]})")
    for cid, entry in ((lang_doc or {}).get("cards") or {}).items():
        card = now_cards.get(int(cid))
        if entry.get("deleted"):
            if card is not None:
                problems.append(f"card {cid} was deleted locally and would come back")
            continue
        if card is None:
            continue
        for key, value in (entry.get("fields") or {}).items():
            if getattr(card, catalog_overlay._MODEL_ATTR.get(key, key)) != value:
                problems.append(f"local edit of {key} on card {cid} would be lost")
        present = {s.variant_id for s in card.card_sets}
        for vid, op in (entry.get("variants") or {}).items():
            if op.get("op") == "delete" and vid in present:
                problems.append(f"printing {vid} of card {cid} was deleted locally and would come back")
    if problems:
        raise CatalogGuardError(problems)


