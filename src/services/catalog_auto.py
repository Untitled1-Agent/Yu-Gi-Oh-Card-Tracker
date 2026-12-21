"""Decides what an automatic update may change in the base card database (docs/Updates.md).

:func:`plan` is a pure function: base, sources and the owner's overlay in, a new base and three lists out:
what was changed, what the owner should look at, and what is only announced. The rules:

* Nothing is ever removed, and an existing printing keeps its id, code, rarity and artwork.
* A new printing needs a rarity the app knows, a release date that has passed, and no disagreement between the
  sources. The same goes for a new card, which needs at least one such printing.
* Texts follow the source only where the catalog still holds what the source said before. Names and stats also
  need Yugipedia's agreement. Everything else goes to the review list.
* What the owner added, edited or deleted is left alone.
"""

from __future__ import annotations

import copy
import hashlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.core.utils import generate_variant_id
from src.services import catalog_printings
from src.services.catalog_printings import CONFLICT, CardIndex
from src.services.catalog_update import STAT_FIELDS, _eq, _proposed, normalize_rarity

RawCard = Dict[str, Any]
CARD_FIELDS = ("name", "type", "frameType", "desc", "typeline", "race", "atk", "def", "level", "scale", "linkval",
               "linkmarkers", "attribute", "archetype")


@dataclass
class Inputs:
    language: str
    base: Sequence[RawCard]
    view: Sequence[RawCard]
    overlay: Optional[Mapping[str, Any]]
    ygo: Sequence[RawCard]  # the new YGOPRODeck download, parsed and dumped like the base
    previous: Mapping[int, RawCard]  # the download before it, by card id
    yugipedia_rows: Sequence[Mapping[str, Any]]  # yugipedia_sets.printings()
    yugipedia_cards: Mapping[int, Mapping[str, Any]]  # names and stats, where the reviewed update fetched them
    set_date: Callable[[str, str], Optional[str]]  # (set code, set name) -> release date
    today: str
    codes: Optional[Dict[str, Dict[str, Any]]] = None  # facts() of the English download, shared by all languages
    decided: frozenset = frozenset()  # ids of changes the owner undid or dismissed


@dataclass
class Plan:
    base: List[RawCard]
    changes: List[Dict[str, Any]] = field(default_factory=list)
    review: List[Dict[str, Any]] = field(default_factory=list)
    announced: List[Dict[str, Any]] = field(default_factory=list)
    codes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    prices: int = 0

    def counts(self) -> Dict[str, int]:
        kinds = Counter(c["kind"] for c in self.changes)
        return {"cards": kinds["card"], "printings": kinds["printing"], "fields": kinds["field"],
                "prices": self.prices, "review": len(self.review), "announced": len(self.announced)}


def _review_id(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


SAME_CARD_STOCK = {"common", "short print", "super short print"}  # sources differ on which commons are short prints


def facts(cards: Sequence[RawCard], rows: Sequence[Mapping[str, Any]], today: str) -> Dict[str, Dict[str, Any]]:
    """What the sources say per set code. ``cards`` is the English download: Yugipedia rows use English names."""
    listed: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for card in cards:
        for s in card.get("card_sets") or []:
            rarity = normalize_rarity(s.get("set_rarity"))
            if s.get("set_code") and rarity:
                listed[s["set_code"].strip().upper()].append(
                    {"card_id": card["id"], "rarity": rarity, "set_name": s.get("set_name") or ""})
    return catalog_printings.build(listed, rows, CardIndex(cards), today)


class _Planner:
    def __init__(self, inputs: Inputs):
        self.i = inputs
        self.result = Plan(base=[])
        view = {c["id"]: c for c in inputs.view}
        counts = Counter(c["id"] for c in inputs.base)
        self.doubled = {cid for cid, n in counts.items() if n > 1}
        self.view = view
        self.ids: Dict[int, Set[str]] = defaultdict(set)  # printing ids in use, base and view
        for card in list(inputs.base) + list(inputs.view):
            self.ids[card["id"]].update(s["variant_id"] for s in card.get("card_sets") or [] if s.get("variant_id"))
        self.overlay_cards = (inputs.overlay or {}).get("cards") or {}

    # findings ------------------------------------------------------------

    def review(self, kind: str, card_id: int, name: str, reason: str, **extra: Any) -> None:
        self.result.review.append({"id": self._id(kind, card_id, extra), "kind": kind, "language": self.i.language,
                                   "card_id": card_id, "name": name, "reason": reason, "seen": self.i.today, **extra})

    def change(self, kind: str, card_id: int, **extra: Any) -> bool:
        """Note a change; False when the owner has undone or dismissed exactly this one before."""
        change_id = self._id(kind, card_id, extra)
        if change_id in self.i.decided:
            return False
        self.result.changes.append({"id": change_id, "kind": kind, "card_id": card_id, **extra})
        return True

    def _id(self, kind: str, card_id: int, facts: Mapping[str, Any]) -> str:
        return _review_id(self.i.language, kind, card_id,
                          *(facts.get(k) for k in ("set_code", "rarity", "field", "proposed")))

    # printings -----------------------------------------------------------

    def _candidates(self) -> Dict[int, Dict[Tuple[str, str], Dict[str, Any]]]:
        """Per card every printing a source lists, by code and canonical rarity."""
        found: Dict[int, Dict[Tuple[str, str], Dict[str, Any]]] = defaultdict(dict)
        for card in self.i.ygo:
            for s in card.get("card_sets") or []:
                code, rarity = (s.get("set_code") or "").strip(), normalize_rarity(s.get("set_rarity"))
                if code and rarity is None:
                    self.unknown.append((card, s))
                if not code or rarity is None:
                    continue
                found[card["id"]].setdefault((code.upper(), rarity.lower()), {**s, "set_code": code, "set_rarity": rarity})
        for code, item in self.result.codes.items():
            if item["region"] not in ("EN", "NA", "EU", "OC", "AU") or item["card_id"] is None:
                continue
            for rarity, seen in item["rarities"].items():
                if "yugipedia" in seen["sources"]:
                    found[item["card_id"]].setdefault((code, rarity.lower()), {
                        "set_name": seen["sets"][0], "set_code": code, "set_rarity": rarity})
        return found

    def _verdict(self, printing: Mapping[str, Any], have: Mapping[str, Set[str]]) -> Tuple[str, str]:
        """("add" | "review" | "announced", reason) for a printing the catalog does not have."""
        code, rarity = printing["set_code"].upper(), printing["set_rarity"]
        seen = self.result.codes.get(code) or {}
        found = (seen.get("rarities") or {}).get(rarity) or {}
        released = seen.get("released") or self.i.set_date(printing["set_code"], printing["set_name"])
        if released and released > self.i.today:
            return "announced", f"released {released}"
        if seen.get("problems"):
            return "review", seen["problems"][0]
        if found.get("status") == CONFLICT:
            other = sorted(r for r, f in seen["rarities"].items() if set(f["sources"]) != set(found["sources"]))
            source = "Yugipedia" if "yugipedia" in found["sources"] else "YGOPRODeck"
            return "review", f"only {source} lists this rarity; the other source lists {', '.join(other) or 'none'}"
        if not released:
            return "review", "release date unknown"
        listed = {r.lower() for r in seen.get("rarities") or {}}
        extra = sorted(have.get(code, set()) - listed)
        if extra:
            return "review", f"the catalog has this code as {', '.join(extra)}, which no source lists"
        return "add", ""

    def _image(self, card: RawCard) -> Optional[int]:
        images = card.get("card_images") or []
        return images[0]["id"] if images else None

    def _new_printings(self, card: RawCard, candidates: Mapping[Tuple[str, str], Dict[str, Any]],
                       new_card: bool = False) -> List[Dict[str, Any]]:
        card_id = card["id"]
        have: Dict[str, Set[str]] = defaultdict(set)
        shown = (self.view.get(card_id) or {}).get("card_sets") or []
        for s in list(card.get("card_sets") or []) + list(shown):
            have[(s.get("set_code") or "").upper()].add((normalize_rarity(s.get("set_rarity")) or s.get("set_rarity") or "").lower())
        added = []
        for (code, rarity_key), printing in sorted(candidates.items()):
            if rarity_key in have.get(code, ()) or (
                    rarity_key in SAME_CARD_STOCK and have.get(code, set()) & SAME_CARD_STOCK):
                continue
            verdict, reason = self._verdict(printing, have)
            facts = {"set_code": printing["set_code"], "set_name": printing["set_name"], "rarity": printing["set_rarity"]}
            if verdict == "announced":
                self.result.announced.append({"language": self.i.language, "card_id": card_id, "name": card["name"],
                                              "reason": reason, **facts})
                continue
            image = printing.get("card_image_id") or self._image(card)
            variant_id = generate_variant_id(card_id, printing["set_code"], printing["set_rarity"], image)
            if verdict == "add" and variant_id in self.ids[card_id]:
                verdict, reason = "review", "its id is taken by another printing"
            if verdict == "review":
                if not new_card:
                    self.review("printing", card_id, card["name"], reason, image_id=image, **facts)
                continue
            self.ids[card_id].add(variant_id)
            added.append({**printing, "variant_id": variant_id, "card_image_id": image})
        return added

    # fields --------------------------------------------------------------

    def _fields(self, card: RawCard, new: RawCard) -> Dict[str, Any]:
        card_id, language = card["id"], self.i.language
        old = self.i.previous.get(card_id)
        yp = self.i.yugipedia_cards.get(card_id)
        local = set(((self.overlay_cards.get(str(card_id)) or {}).get("fields") or {}))
        changed = {}
        for key in CARD_FIELDS:
            current, proposed = card.get(key), new.get(key)
            if current == proposed or (current in (None, "") and proposed in (None, "")):
                continue
            if old is None or old.get(key) == proposed:
                continue  # an old difference, not news: the reviewed update lists those
            facts = {"field": key, "current": current, "proposed": proposed}
            if key in local:
                continue
            if old.get(key) != current:
                self.review("field", card_id, card["name"], "the catalog holds neither the old nor the new value", **facts)
                continue
            if proposed in (None, "", []):
                self.review("field", card_id, card["name"], "the source no longer has a value", **facts)
                continue
            if key == "desc":
                changed[key] = proposed
            elif key == "name":
                confirmed = ((yp or {}).get("names") or {}).get(language)
                if confirmed and confirmed.strip() == proposed.strip():
                    changed[key] = proposed
                else:
                    self.review("field", card_id, card["name"], "Yugipedia does not confirm the new name", **facts)
            elif key in STAT_FIELDS:
                if yp and _eq(key, _proposed(key, current, proposed, yp)[0], proposed) and _eq(key, yp.get(key), proposed):
                    changed[key] = proposed
                else:
                    self.review("field", card_id, card["name"], "Yugipedia does not confirm the new value", **facts)
            else:
                self.review("field", card_id, card["name"], "only YGOPRODeck says so", **facts)
        return changed

    # run -----------------------------------------------------------------

    def run(self) -> Plan:
        i, result = self.i, self.result
        self.unknown: List[Tuple[RawCard, RawCard]] = []
        result.codes = i.codes if i.codes is not None else facts(i.ygo, i.yugipedia_rows, i.today)
        candidates = self._candidates()
        fresh = {c["id"]: c for c in i.ygo}
        known = {c["id"] for c in i.base}
        for card in i.base:
            result.base.append(self._update(card, fresh.get(card["id"]), candidates.get(card["id"]) or {}))
        for card_id, new in fresh.items():
            if card_id in known or card_id in self.view:
                continue
            if (self.overlay_cards.get(str(card_id)) or {}).get("deleted"):
                continue
            added = self._new_printings({**new, "card_sets": []}, candidates.get(card_id) or {}, new_card=True)
            if added and self.change("card", card_id, name=new["name"], printings=len(added)):
                result.base.append({**copy.deepcopy(new), "card_sets": added})
        self._unlisted_rows()
        for card, s in self.unknown:
            have = {(v.get("set_code"), v.get("set_rarity")) for v in (self.view.get(card["id"]) or {}).get("card_sets") or []}
            codes = {code for code, _ in have}
            if card["id"] in self.view and s.get("set_code") not in codes:
                self.review("rarity", card["id"], card["name"], "unknown rarity name; never imported",
                            set_code=s.get("set_code"), set_name=s.get("set_name"), rarity=s.get("set_rarity"))
        return result

    def _update(self, card: RawCard, new: Optional[RawCard], candidates: Mapping[Tuple[str, str], Dict[str, Any]]) -> RawCard:
        card_id = card["id"]
        if card_id in self.doubled:
            return card  # a passcode listed twice is merged by the owner first (#641)
        updated = card
        if new is not None:
            fields = self._fields(card, new)
            fields = {key: value for key, value in fields.items()
                      if self.change("field", card_id, name=card["name"], field=key, current=card.get(key), proposed=value)}
            updated = self._refresh(card, new, fields)
        added = self._new_printings(updated, candidates)
        added = [s for s in added if self.change(
            "printing", card_id, name=card["name"], variant_id=s["variant_id"], set_code=s["set_code"],
            rarity=s["set_rarity"], set_name=s["set_name"])]
        if added:
            updated = {**updated, "card_sets": list(updated.get("card_sets") or []) + added}
        return updated

    def _refresh(self, card: RawCard, new: RawCard, fields: Mapping[str, Any]) -> RawCard:
        """Fields as decided; prices always; pictures only added."""
        updated = {**card, **copy.deepcopy(dict(fields))}
        priced = False
        if new.get("card_prices") and new["card_prices"] != card.get("card_prices"):
            updated["card_prices"], priced = copy.deepcopy(new["card_prices"]), True
        have = {image["id"] for image in card.get("card_images") or []}
        more = [image for image in new.get("card_images") or [] if image["id"] not in have]
        if more:
            updated["card_images"] = list(card.get("card_images") or []) + copy.deepcopy(more)
        prices = {(s.get("set_code"), s.get("set_rarity"), s.get("set_name")): s.get("set_price")
                  for s in new.get("card_sets") or []}
        sets = []
        for s in card.get("card_sets") or []:
            price = prices.get((s.get("set_code"), s.get("set_rarity"), s.get("set_name")))
            if price is not None and price != s.get("set_price"):
                s, priced = {**s, "set_price": price}, True
            sets.append(s)
        if sets:
            updated["card_sets"] = sets
        self.result.prices += priced
        return updated

    def _unlisted_rows(self) -> None:
        """Yugipedia rows of sets that are not out yet, or without a rarity: announced, never a printing."""
        done = {(a["set_code"], a["rarity"]) for a in self.result.announced}
        for row in self.i.yugipedia_rows:
            if row["region"] not in ("EN", "NA", "EU", "OC", "AU"):
                continue
            future = row["released"] and row["released"] > self.i.today
            if not future and not (row["released"] is None and (not row["code"] or not row["rarities"])):
                continue
            card_id = (self.result.codes.get(row["code"]) or {}).get("card_id")
            for rarity in row["rarities"] or [None]:
                if (row["code"], rarity) in done:
                    continue
                done.add((row["code"], rarity))
                self.result.announced.append({
                    "language": self.i.language, "card_id": card_id, "name": row["card"], "set_code": row["code"],
                    "set_name": row["set"], "rarity": rarity,
                    "reason": f"released {row['released']}" if future else "release date unknown"})


def plan(inputs: Inputs) -> Plan:
    return _Planner(inputs).run()
