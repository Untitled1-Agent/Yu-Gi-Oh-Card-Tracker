"""Opening sealed products pack by pack.

An opening is an ``open`` transaction plus one ``pull`` record per card. Counts, packs
left and costs are derived from those records, so every correction (move, release, another
pack, another printing) changes them all together, and an opening survives restarts for
as long as it takes.

Assigning a card never touches a collection, and cards already in a collection are never
claimed: only a card handed in here with its own ``source_ref`` (the scan) can be assigned,
and each ``source_ref`` at most once.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as date_type
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.services.ledger.book import OpeningResult, opening_progress
from src.services.ledger.model import Line, OpenInfo, Pull, Source, Transaction, UnitInfo, Valuation
from src.services.ledger.money import BASE_CURRENCY, parse_amount
from src.services.ledger.service import (
    Amount, ConflictError, Draft, LedgerService, NotFoundError, Outcome, ledger_service, new_id,
)
from src.services.sealed import prices
from src.services.sealed.matching import OpeningState, Suggestion, place, suggest
from src.services.sealed.products import SealedProduct
from src.services.sealed.yugioh import CardInput, check_language


class MissingValues(ValueError):
    """The product's contents are not known yet; ``fields`` must be entered once."""

    def __init__(self, fields: List[str]) -> None:
        super().__init__("enter once what the product contains: " + ", ".join(fields))
        self.fields = fields


class IncompleteOpening(ValueError):
    """Finishing now would leave cards unrecorded; the owner has to agree to that."""

    def __init__(self, packs: Optional[int], cards: Optional[int]) -> None:
        self.packs, self.cards = packs, cards
        parts = ["an unknown number of packs" if packs is None else _count(packs, "pack") if packs else "",
                 "an unknown number of cards from recorded packs" if cards is None
                 else f"{_count(cards, 'card')} from recorded packs" if cards else ""]
        super().__init__("not recorded yet: " + " and ".join(p for p in parts if p))


def _count(number: int, one: str) -> str:
    return f"{number} {one}" if number == 1 else f"{number} {one}s"


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartOpening(_Input):
    product_id: str
    lot_id: Optional[str] = Field(None, description="Which purchase the copy comes from; default: the oldest")
    date: Optional[str] = Field(None, description="Opening day (YYYY-MM-DD); default: today")
    language: Optional[str] = Field(None, description="Language of the product, if the purchase does not say")
    packs: Optional[int] = Field(None, ge=0, le=1000, description="Packs in this copy, if the product does not say")
    cards_per_pack: Optional[int] = Field(None, ge=1, le=1000)
    fixed_count: Optional[int] = Field(None, ge=0, le=1000)
    set_codes: Optional[List[str]] = None
    remember: bool = Field(True, description="Keep the values entered here for the product")
    allow_unknown: bool = Field(False, description="Open although the contents are not fully known")
    method: Literal["value", "equal"] = "value"

    @field_validator("language")
    @classmethod
    def _language(cls, value: Optional[str]) -> Optional[str]:
        return check_language(value)

    @field_validator("date")
    @classmethod
    def _date(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else date_type.fromisoformat(value).isoformat()


class Assignment(_Input):
    """One card to record. Without ``opening_id`` it is assigned only if there is one clear fit."""

    card: CardInput
    source_ref: Optional[str] = Field(None, min_length=1, max_length=200,
                                      description="Unique id of the scan; needed for automatic assignment")
    opening_id: Optional[str] = Field(None, description="The owner's choice; overrides the suggestion")
    pack: Optional[int] = Field(None, ge=0, le=1000, description="0: fixed contents or promo. Default: the pack in progress")
    value: Optional[Amount] = Field(None, description="Value of the card on opening day in EUR, if you know better")


class OpeningChange(_Input):
    """Correct what is known about an opening; fields left out stay as they are."""

    packs: Optional[int] = Field(None, ge=0, le=1000)
    cards_per_pack: Optional[int] = Field(None, ge=1, le=1000)
    language: Optional[str] = None
    date: Optional[str] = None
    method: Optional[Literal["value", "equal"]] = None
    unrecorded_cards: Optional[int] = Field(None, ge=0, le=100000)
    unrecorded_value: Optional[Amount] = Field(None, description="Value of one card that was not recorded, in EUR")

    @field_validator("language")
    @classmethod
    def _language(cls, value: Optional[str]) -> Optional[str]:
        return check_language(value)

    @field_validator("date")
    @classmethod
    def _date(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else date_type.fromisoformat(value).isoformat()


@dataclass
class AssignResult:
    status: Literal["assigned", "already_assigned", "needs_choice", "ordinary"]
    source_ref: Optional[str]
    pull_id: Optional[str] = None
    opening_id: Optional[str] = None
    pack: Optional[int] = None
    suggestion: Optional[Suggestion] = None
    warnings: List[str] = field(default_factory=list)


@dataclass
class OpeningView:
    transaction: Transaction
    result: OpeningResult
    pulls: List[Pull]
    costs: Dict[str, Optional[int]]
    sold: Dict[str, bool]


class OpeningService:
    def __init__(self, ledger: LedgerService) -> None:
        self.ledger = ledger

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _opening(draft: Draft, opening_id: str) -> Transaction:
        tx = draft.transactions().get(opening_id)
        if tx is None or tx.type != "open":
            raise NotFoundError(f"opening {opening_id} not found")
        return tx.model_copy(deep=True)

    @staticmethod
    def _states(transactions: Dict[str, Transaction], pulls: Dict[str, Pull]) -> Dict[str, OpeningState]:
        """Running openings; cases unpacked in one step are finished and never appear."""
        grouped: Dict[str, List[Pull]] = defaultdict(list)
        for pull in pulls.values():
            grouped[pull.opening_id].append(pull)
        return {tx.id: OpeningState.build(tx, grouped[tx.id]) for tx in transactions.values()
                if tx.type == "open" and not tx.open.finished}

    def _separate_lots(self) -> List[Any]:
        return [lot for lot in self.ledger.book().lots.values()
                if lot.origin != "open" and lot.item.kind == "card" and lot.remaining > 0]

    @staticmethod
    def _value(card_item: Any, day: str, given: Optional[Amount]) -> Valuation:
        if given is not None:
            return Valuation(amount=parse_amount(given, BASE_CURRENCY), as_of=day, set_by="owner", confidence="high",
                             rule="owner")
        return prices.price_adapter.quote(card_item, day)

    @staticmethod
    def _add(state: OpeningState, pull: Pull) -> None:
        """Count a pull in the working state, so the next card of the same batch sees it."""
        state.pulls.append(pull)
        state.progress = opening_progress(state.info, state.pulls)
        state.last_used = max(state.last_used + 1, pull.seq)
        if pull.slot is not None:
            state.slot_counts[pull.slot] += 1
        if pull.item.facets.get("language"):
            state.languages[pull.item.facets["language"]] += 1

    # ------------------------------------------------------------------ opening a product
    def start(self, data: StartOpening, *, request_id: Optional[str] = None) -> Outcome:
        """Take one sealed copy out of stock and start recording its cards."""
        day = data.date or date_type.today().isoformat()

        def change(draft: Draft) -> Dict[str, Any]:
            product = draft.get("product", data.product_id, SealedProduct)
            if product.type == "case":
                raise ConflictError("a case is unpacked into its boxes, not opened pack by pack")
            entered = {"packs_per_box": data.packs, "cards_per_pack": data.cards_per_pack,
                       "fixed_count": None if product.fixed_cards else data.fixed_count, "set_codes": data.set_codes}
            entered = {k: v for k, v in entered.items() if v not in (None, [])}
            if entered:
                details = {**product.model_dump(), **entered}
                filled = SealedProduct(**{**details, "origin": {**product.origin, **{k: "owner" for k in entered}}})
                if data.remember and any(getattr(product, k) in (None, []) for k in entered):
                    kept = {k: v for k, v in entered.items() if getattr(product, k) in (None, [])}
                    draft.put("product", product.id, SealedProduct(**{
                        **product.model_dump(), **kept, "origin": {**product.origin, **{k: "owner" for k in kept}}}))
                product = filled
            missing = product.missing_values()
            if missing and not data.allow_unknown:
                raise MissingValues(missing)
            lot = self._sealed_lot(draft, product, data.lot_id, data.language, day)
            language = lot.item.facets.get("language") or data.language
            plan = {"product_id": product.id, "product_name": product.name, "product_type": product.type,
                    "set_codes": product.set_codes, "language": language,
                    "fixed_cards": [{"slot": str(i), "item": c.item.model_dump(mode="json"), "quantity": c.quantity}
                                    for i, c in enumerate(product.fixed_cards)]}
            tx = Transaction(
                id=new_id("open-"), type="open", date=day,
                lines=[Line(id="1", item=product.item(language), quantity=1, sources=[Source(lot=lot.id, quantity=1)])],
                open=OpenInfo(units_total=product.packs_per_box, unit_size=product.cards_per_pack,
                              fixed_total=product.fixed_total, fixed_slots=bool(product.fixed_cards),
                              method=data.method, plan=plan))
            draft.put_transaction(tx)
            return {"id": tx.id, "missing": missing}

        return self.ledger.run("start opening", change, summary="Opened a sealed product", request_id=request_id,
                               payload=data, entity="opening", action="create")

    @staticmethod
    def _sealed_lot(draft: Draft, product: SealedProduct, lot_id: Optional[str], language: Optional[str],
                    day: str) -> Any:
        lots = [lot for lot in draft.book().lots.values()
                if lot.item.kind == "sealed" and lot.item.key == product.id and lot.remaining > 0]
        if lot_id is not None:
            lots = [lot for lot in lots if lot.id == lot_id]
        if language is not None:
            lots = [lot for lot in lots if lot.item.facets.get("language", language) == language]
        if not lots:
            raise ConflictError(f"no sealed copy of {product.name} is in stock"
                                + (f" in {language}" if language else "") + "; add it first")
        in_time = [lot for lot in lots if lot.date <= day]
        if not in_time:
            raise ConflictError(f"{product.name} was bought on {min(l.date for l in lots)}, after the opening day {day}")
        return min(in_time, key=lambda l: (l.date, l.seq, l.order))

    def unpack_case(self, product_id: str, *, lot_id: Optional[str] = None, language: Optional[str] = None,
                    date: Optional[str] = None, request_id: Optional[str] = None) -> Outcome:
        """Turn one case into its sealed boxes; each box takes an equal share of the cost."""
        day = date or date_type.today().isoformat()

        def change(draft: Draft) -> Dict[str, Any]:
            product = draft.get("product", product_id, SealedProduct)
            if product.type != "case":
                raise ConflictError(f"{product.name} is not a case")
            if product.missing_values():
                raise MissingValues(product.missing_values())
            inner = draft.get("product", product.contains_product_id, SealedProduct)
            lot = self._sealed_lot(draft, product, lot_id, language, day)
            speaks = lot.item.facets.get("language") or language
            tx = draft.put_transaction(Transaction(
                id=new_id("open-"), type="open", date=day,
                lines=[Line(id="1", item=product.item(speaks), quantity=1, sources=[Source(lot=lot.id, quantity=1)])],
                open=OpenInfo(units_total=0, fixed_total=product.boxes_per_case, finished=True, finished_on=day,
                              method="equal", plan={"product_id": product.id, "product_name": product.name,
                                                    "product_type": product.type, "language": speaks})))
            for order in range(product.boxes_per_case):
                pull = Pull(id=new_id("p-"), seq=draft.seq, order=order, opening_id=tx.id, item=inner.item(speaks), unit=0,
                            assigned_by="checklist", created_at=draft.now)
                draft.put("pull", pull.id, pull)
            return {"id": tx.id, "boxes": product.boxes_per_case, "product_id": inner.id}

        return self.ledger.run("unpack case", change, summary=lambda r: f"Unpacked a case into {r['boxes']} boxes",
                               request_id=request_id, payload=[product_id, lot_id, language, date],
                               entity="opening", action="create")

    # ------------------------------------------------------------------ matching
    def suggest(self, cards: List[Tuple[CardInput, Optional[str]]], *,
                preferred_id: Optional[str] = None) -> List[Suggestion]:
        """Where cards in the scan preview would go. Cards earlier in the list count as placed."""
        with self.ledger.journal.lock:
            transactions = self.ledger.records("tx", Transaction)
            pulls = self.ledger.records("pull", Pull)
            separate = self._separate_lots()
        states = self._states(transactions, pulls)
        known = {p.source_ref: p for p in pulls.values() if p.source_ref}
        out = []
        for card, ref in cards:
            pull = known.get(ref) if ref else None
            if pull is not None:
                out.append(Suggestion("assigned", pull.opening_id, pull.unit, pull.slot, reasons=pull.reasons,
                                      pull_id=pull.id))
                continue
            found = suggest(card, states.values(), separate, preferred_id)
            if found.opening_id is not None:
                self._add(states[found.opening_id], Pull(id="preview", opening_id=found.opening_id, item=card.item(),
                                                         unit=found.unit, slot=found.slot))
            out.append(found)
        return out

    def assign(self, assignments: List[Assignment], *, preferred_id: Optional[str] = None,
               request_id: Optional[str] = None, by: Literal["owner", "agent"] = "owner") -> Tuple[Outcome, List[AssignResult]]:
        """Record cards. Those without a clear fit are reported back, never forced."""
        def change(draft: Draft) -> Dict[str, Any]:
            transactions, pulls = draft.transactions(), draft.pulls()
            states = self._states(transactions, pulls)
            separate = self._separate_lots()
            known = {p.source_ref: p for p in pulls.values() if p.source_ref}
            rows: List[Dict[str, Any]] = []
            for given in assignments:
                row: Dict[str, Any] = {"source_ref": given.source_ref, "warnings": []}
                rows.append(row)
                earlier = known.get(given.source_ref) if given.source_ref else None
                if earlier is not None:
                    row.update(status="already_assigned", pull_id=earlier.id)
                    if given.opening_id not in (None, earlier.opening_id):
                        row["warnings"].append("This scan already belongs to another opened product; move it instead.")
                    continue
                if given.opening_id is None:
                    if given.source_ref is None:
                        raise ValueError("automatic assignment needs source_ref, so that no scan is counted twice")
                    found = suggest(given.card, states.values(), separate, preferred_id)
                    if found.decision != "auto":
                        row.update(status="needs_choice" if found.decision == "choose" else "ordinary",
                                   opening_id=found.opening_id)
                        continue
                    state, unit, slot = states[found.opening_id], found.unit, found.slot
                    assigned_by, reasons = "auto", found.reasons
                else:
                    tx = self._opening(draft, given.opening_id)
                    state = states.get(tx.id) or states.setdefault(tx.id, OpeningState.build(
                        tx, [p for p in draft.pulls().values() if p.opening_id == tx.id]))
                    unit, slot, reason = self._place_by_owner(state, given.card, given.pack, row["warnings"])
                    assigned_by, reasons = by, ["Chosen by you." if by == "owner" else "Chosen by an assistant.", reason]
                item = given.card.item()
                pull = Pull(id=new_id("p-"), seq=draft.seq, order=len(rows), opening_id=state.id, item=item, unit=unit, slot=slot,
                            valuation=self._value(item, transactions[state.id].date, given.value),
                            source_ref=given.source_ref, assigned_by=assigned_by, reasons=[r for r in reasons if r],
                            created_at=draft.now)
                draft.put("pull", pull.id, pull)
                self._add(state, pull)
                if pull.source_ref:
                    known[pull.source_ref] = pull
                row.update(status="assigned", pull_id=pull.id)
            return {"rows": rows}

        def summary(result: Dict[str, Any]) -> str:
            count = sum(1 for r in result["rows"] if r["status"] == "assigned")
            return f"Recorded {_count(count, 'card')} from opened products"

        outcome = self.ledger.run("assign cards", change, summary=summary, request_id=request_id,
                                  payload=[assignments, preferred_id], entity="opening", action="create")
        return outcome, self._assign_results(outcome, assignments, preferred_id)

    def _assign_results(self, outcome: Outcome, assignments: List[Assignment],
                        preferred_id: Optional[str]) -> List[AssignResult]:
        pulls = self.ledger.records("pull", Pull)
        out = []
        for given, row in zip(assignments, outcome.result["rows"]):
            pull = pulls.get(row.get("pull_id") or "")
            result = AssignResult(row["status"], row["source_ref"], row.get("pull_id"),
                                  pull.opening_id if pull else row.get("opening_id"), pull.unit if pull else None,
                                  warnings=row["warnings"])
            if row["status"] in ("needs_choice", "ordinary"):
                [result.suggestion] = self.suggest([(given.card, given.source_ref)], preferred_id=preferred_id)
            out.append(result)
        return out

    @staticmethod
    def _place_by_owner(state: OpeningState, card: CardInput, pack: Optional[int],
                        warnings: List[str]) -> Tuple[int, Optional[str], str]:
        """The owner may put any card anywhere; what looks odd is said, not refused."""
        total = state.info.units_total
        if pack is not None and total is not None and pack > total:
            raise ConflictError(f"{state.name} has only {total} packs; correct the number of packs first")
        unit, slot, reason = place(state, card)
        if unit is None:
            warnings.append(reason)
            if pack is None:
                pack = state.progress.current_unit if state.progress.current_unit is not None else 0
                if pack == 0 and total:
                    raise ConflictError(f"every pack of {state.name} is full; say which pack the card came from")
        if pack is None:
            return unit, slot, reason
        if pack:
            unit_now = next((u for u in state.progress.units if u.unit == pack), None)
            if unit_now is not None and unit_now.size is not None and unit_now.count >= unit_now.size:
                warnings.append(f"Pack {pack} now has {unit_now.count + 1} cards instead of {unit_now.size}.")
            return pack, None, f"Pack {pack}."
        slot = state.free_slot(card)[1]
        if slot is None and state.info.fixed_slots:
            warnings.append("The card is not on the list of contents; it is counted as an extra card.")
        return 0, slot, "Fixed contents or promo."

    # ------------------------------------------------------------------ corrections
    def _selected(self, draft: Draft, ids: List[str]) -> List[Pull]:
        """Pulls named by their own id or by the scan they came from."""
        pulls = draft.pulls()
        by_ref = {p.source_ref: p for p in pulls.values() if p.source_ref}
        chosen: Dict[str, Pull] = {}
        for name in ids:
            pull = pulls.get(name) or by_ref.get(name)
            if pull is None:
                raise NotFoundError(f"card {name} is not recorded in any opened product")
            if pull.item.kind != "card":
                raise ConflictError("boxes out of a case cannot be moved; cancel unpacking the case instead")
            chosen[pull.id] = pull.model_copy(deep=True)
        return list(chosen.values())

    def move(self, ids: List[str], opening_id: str, *, pack: Optional[int] = None,
             request_id: Optional[str] = None) -> Outcome:
        """Move cards to another opened product or pack; their cost follows."""
        def change(draft: Draft) -> Dict[str, Any]:
            chosen = self._selected(draft, ids)
            tx = self._opening(draft, opening_id)
            moving = {p.id for p in chosen}
            state = OpeningState.build(tx, [p for p in draft.pulls().values()
                                            if p.opening_id == tx.id and p.id not in moving])
            for order, pull in enumerate(sorted(chosen, key=lambda p: (p.seq, p.order))):
                warnings: List[str] = []
                unit, slot, reason = self._place_by_owner(state, _card_of(pull), pack, warnings)
                draft.warnings.extend(f"{pull.item.label}: {w}" for w in warnings)
                if pull.opening_id != tx.id and (pull.valuation is None or pull.valuation.set_by == "market"):
                    pull.valuation = self._value(pull.item, tx.date, None)
                pull.opening_id, pull.unit, pull.slot, pull.seq, pull.order = tx.id, unit, slot, draft.seq, order
                pull.assigned_by, pull.reasons = "owner", ["Moved here by you.", reason]
                draft.put("pull", pull.id, pull)
                self._add(state, pull)
            return {"id": tx.id, "pull_ids": sorted(moving)}

        return self.ledger.run("move cards", change, summary=lambda r: f"Moved {_count(len(r['pull_ids']), 'card')} to another opened product or pack",
                               request_id=request_id, payload=[ids, opening_id, pack], entity="opening", action="move")

    def release(self, ids: List[str], *, request_id: Optional[str] = None) -> Outcome:
        """Turn recorded cards back into ordinary cards (not from any opened product)."""
        def change(draft: Draft) -> Dict[str, Any]:
            chosen = self._selected(draft, ids)
            self._release(draft, {p.id: p for p in chosen})
            return {"id": chosen[0].opening_id if chosen else None, "pull_ids": sorted(p.id for p in chosen)}

        return self.ledger.run("release cards", change, summary=lambda r: f"Released {_count(len(r['pull_ids']), 'card')} from an opened product",
                               request_id=request_id, payload=ids, entity="opening", action="delete")

    @staticmethod
    def _release(draft: Draft, pulls: Dict[str, Pull]) -> None:
        """Remove pulls. Copies already sold stay sold, but their cost becomes unknown."""
        for tx in list(draft.transactions().values()):
            if not any(source.lot in pulls for line in tx.lines for source in line.sources):
                continue
            tx = tx.model_copy(deep=True)
            for line in tx.lines:
                gone = [s for s in line.sources if s.lot in pulls]
                if not gone:
                    continue
                name = pulls[gone[0].lot].item.label
                if tx.type != "sell":
                    raise ConflictError(f"{name} is used by another entry ({line.reason or tx.type}, {tx.date}); "
                                        "remove that first", tx.id)
                line.sources = [s for s in line.sources if s.lot not in pulls]
                line.unknown_quantity += sum(s.quantity for s in gone)
                draft.warnings.append(f"{name} was sold on {tx.date}; the cost of that sale is now unknown")
            draft.put_transaction(tx)
        for pull_id in pulls:
            draft.remove("pull", pull_id)

    def correct_card(self, pull_id: str, *, card: Optional[CardInput] = None, value: Optional[Amount] = None,
                     market_value: bool = False, request_id: Optional[str] = None) -> Outcome:
        """The scanner read the printing wrong, or the owner knows the opening-day value better."""
        def change(draft: Draft) -> Dict[str, Any]:
            [pull] = self._selected(draft, [pull_id])
            tx = self._opening(draft, pull.opening_id)
            if card is not None:
                pull.item = card.item()
                state = OpeningState.build(tx, [p for p in draft.pulls().values()
                                                if p.opening_id == tx.id and p.id != pull.id])
                if state.info.fixed_slots and pull.unit == 0:
                    pull.slot = state.free_slot(card)[1]
                if place(state, card)[0] is None:
                    draft.warnings.append(f"{pull.item.label} does not look like a card of {state.name}")
            if value is not None or market_value or (
                    card is not None and (pull.valuation is None or pull.valuation.set_by == "market")):
                pull.valuation = self._value(pull.item, tx.date, value)
            draft.put("pull", pull.id, pull)
            return {"id": pull.opening_id, "pull_ids": [pull.id]}

        return self.ledger.run("correct card", change, summary="Corrected a card from an opened product",
                               request_id=request_id, payload=[pull_id, card, value, market_value], entity="opening")

    def set_pack(self, opening_id: str, pack: int, *, closed: bool = True, actual_cards: Optional[int] = None,
                 request_id: Optional[str] = None) -> Outcome:
        """Close a pack early. ``actual_cards``: the pack really held that many. Otherwise the
        missing cards count as not recorded. ``closed=False`` opens it again."""
        def change(draft: Draft) -> Dict[str, Any]:
            tx = self._opening(draft, opening_id)
            count = sum(1 for p in draft.pulls().values() if p.opening_id == tx.id and p.unit == pack)
            if pack < 0 or (tx.open.units_total is not None and pack > tx.open.units_total):
                raise ConflictError(f"there is no pack {pack}")
            if closed and pack and not count:
                raise ConflictError("no card of this pack is recorded; leave it unopened, or finish the opening early")
            if actual_cards is not None and actual_cards < count:
                raise ConflictError(f"{count} cards are already recorded in this pack")
            if closed:
                tx.open.units[str(pack)] = UnitInfo(size=actual_cards, closed=True)
            else:
                tx.open.units.pop(str(pack), None)
            draft.put_transaction(tx)
            return {"id": tx.id}

        return self.ledger.run("close pack" if closed else "reopen pack", change,
                               summary=f"{'Closed' if closed else 'Opened again'} pack {pack}", request_id=request_id,
                               payload=[opening_id, pack, closed, actual_cards], entity="opening")

    def change(self, opening_id: str, data: OpeningChange, *, request_id: Optional[str] = None) -> Outcome:
        def change(draft: Draft) -> Dict[str, Any]:
            tx = self._opening(draft, opening_id)
            info, given = tx.open, data.model_fields_set
            pulls = [p for p in draft.pulls().values() if p.opening_id == tx.id]
            if "packs" in given:
                used = max((p.unit for p in pulls), default=0)
                if data.packs is not None and data.packs < used:
                    raise ConflictError(f"cards are already recorded in pack {used}")
                info.units_total = data.packs
            if "cards_per_pack" in given:
                info.unit_size = data.cards_per_pack
            if "language" in given:
                info.plan["language"] = data.language
            if data.method is not None:
                info.method = data.method
            if "unrecorded_cards" in given:
                info.unrecorded_cards = data.unrecorded_cards
            if "unrecorded_value" in given:
                info.unrecorded_value = None if data.unrecorded_value is None else parse_amount(data.unrecorded_value)
            if data.date is not None and data.date != tx.date:
                lot = draft.book().lots[tx.lines[0].sources[0].lot]
                if data.date < lot.date:
                    raise ConflictError(f"the product was bought on {lot.date}, after {data.date}")
                tx.date = data.date
                for pull in pulls:  # another opening day means other opening-day values
                    if pull.item.kind == "card" and (pull.valuation is None or pull.valuation.set_by == "market"):
                        pull = pull.model_copy(deep=True)
                        pull.valuation = self._value(pull.item, tx.date, None)
                        draft.put("pull", pull.id, pull)
            draft.put_transaction(tx)
            return {"id": tx.id}

        return self.ledger.run("change opening", change, summary="Corrected an opening", request_id=request_id,
                               payload=[opening_id, data, sorted(data.model_fields_set)], entity="opening")

    def tick_fixed(self, opening_id: str, slots: Optional[Dict[str, int]] = None, *,
                   request_id: Optional[str] = None) -> Outcome:
        """Record cards from the list of fixed contents without scanning them (default: all that are left)."""
        def change(draft: Draft) -> Dict[str, Any]:
            tx = self._opening(draft, opening_id)
            state = OpeningState.build(tx, [p for p in draft.pulls().values() if p.opening_id == tx.id])
            entries = {e["slot"]: e for e in tx.open.plan.get("fixed_cards") or []}
            if not entries:
                raise ConflictError("no list of contents is known for this product")
            added = []
            for slot, wanted in (slots if slots is not None else {s: e["quantity"] for s, e in entries.items()}).items():
                if slot not in entries:
                    raise NotFoundError(f"no entry {slot} on the list of contents")
                left = entries[slot]["quantity"] - state.slot_counts[slot]
                if slots is not None and wanted > left:
                    raise ConflictError(f"only {left} left of {entries[slot]['item']['label']}")
                for _ in range(min(wanted, left)):
                    pull = Pull(id=new_id("p-"), seq=draft.seq, order=len(added), opening_id=tx.id, item=entries[slot]["item"], unit=0,
                                slot=slot, assigned_by="checklist", reasons=["Ticked off the list of contents."],
                                created_at=draft.now)
                    language = tx.open.plan.get("language")
                    if language:
                        pull.item.facets.setdefault("language", language)
                    pull.valuation = self._value(pull.item, tx.date, None)
                    draft.put("pull", pull.id, pull)
                    added.append(pull.id)
            return {"id": tx.id, "pull_ids": added}

        return self.ledger.run("tick contents", change, summary=lambda r: f"Ticked off {_count(len(r['pull_ids']), 'card')}",
                               request_id=request_id, payload=[opening_id, slots], entity="opening", action="create")

    # ------------------------------------------------------------------ ending
    def finish(self, opening_id: str, *, accept_unrecorded: bool = False, date: Optional[str] = None,
               request_id: Optional[str] = None) -> Outcome:
        """Settle the opening. Cards nobody recorded keep their share of the cost, visibly."""
        def change(draft: Draft) -> Dict[str, Any]:
            tx = self._opening(draft, opening_id)
            if tx.open.finished:
                raise ConflictError("this opening is already finished")
            progress = opening_progress(tx.open, [p for p in draft.pulls().values() if p.opening_id == tx.id])
            packs, cards = progress.units_unopened, progress.cards_not_recorded
            if cards is None and tx.open.unrecorded_cards is not None:
                cards = tx.open.unrecorded_cards
            if (packs != 0 or cards != 0) and not accept_unrecorded:
                raise IncompleteOpening(packs, cards)
            tx.open.finished = True
            tx.open.finished_on = date_type.fromisoformat(date).isoformat() if date else date_type.today().isoformat()
            draft.put_transaction(tx)
            return {"id": tx.id, "packs_not_recorded": packs, "cards_not_recorded": cards}

        return self.ledger.run("finish opening", change, summary="Finished an opening", request_id=request_id,
                               payload=[opening_id, accept_unrecorded, date], entity="opening")

    def reopen(self, opening_id: str, *, request_id: Optional[str] = None) -> Outcome:
        def change(draft: Draft) -> Dict[str, Any]:
            tx = self._opening(draft, opening_id)
            if not tx.open.finished:
                raise ConflictError("this opening is still running")
            if tx.open.plan.get("product_type") == "case":
                raise ConflictError("a case is unpacked in one step; cancel it instead")
            tx.open.finished, tx.open.finished_on = False, None
            draft.put_transaction(tx)
            return {"id": tx.id}

        return self.ledger.run("reopen opening", change, summary="Continued a finished opening", request_id=request_id,
                               payload=opening_id, entity="opening")

    def cancel(self, opening_id: str, *, request_id: Optional[str] = None) -> Outcome:
        """The product was not opened after all: back to sealed, its cards become ordinary cards."""
        def change(draft: Draft) -> Dict[str, Any]:
            self._opening(draft, opening_id)
            mine = {p.id: p for p in draft.pulls().values() if p.opening_id == opening_id}
            self._release(draft, mine)
            draft.remove("tx", opening_id)
            return {"id": opening_id, "released": len(mine)}

        return self.ledger.run("cancel opening", change, summary=lambda r: f"Cancelled an opening, released {_count(r['released'], 'card')}",
                               request_id=request_id, payload=opening_id, entity="opening", action="delete")

    # ------------------------------------------------------------------ reading
    def view(self, opening_id: str) -> OpeningView:
        found = self.views([opening_id])
        if not found:
            raise NotFoundError(f"opening {opening_id} not found")
        return found[0]

    def views(self, ids: Optional[List[str]] = None, *, running: Optional[bool] = None) -> List[OpeningView]:
        """Openings, the one used last first."""
        with self.ledger.journal.lock:
            transactions = self.ledger.records("tx", Transaction)
            pulls = self.ledger.records("pull", Pull)
            book = self.ledger.book()
        wanted = {tx.id: tx for tx in transactions.values() if tx.type == "open" and (ids is None or tx.id in ids)
                  and (running is None or tx.open.finished != running)}
        grouped: Dict[str, List[Pull]] = defaultdict(list)
        for pull in pulls.values():
            if pull.opening_id in wanted:
                grouped[pull.opening_id].append(pull)
        out = []
        for tx in wanted.values():
            mine = sorted(grouped[tx.id], key=lambda p: (p.unit, p.seq, p.order))
            out.append(OpeningView(tx, book.openings[tx.id], mine, {p.id: book.lots[p.id].cost for p in mine},
                                   {p.id: book.lots[p.id].used > 0 for p in mine}))
        return sorted(out, key=lambda v: max([v.transaction.seq, *(p.seq for p in v.pulls)]), reverse=True)


def _card_of(pull: Pull) -> CardInput:
    info, edition = pull.item.info, pull.item.facets.get("edition")
    return CardInput(card_id=info["card_id"], variant_id=info["variant_id"], set_code=info["set_code"],
                     name=pull.item.label.removesuffix(info["set_code"]).strip(), rarity=info.get("rarity") or "",
                     image_id=info.get("image_id"), language=pull.item.facets.get("language"),
                     condition=pull.item.facets.get("condition"),
                     first_edition=None if edition is None else edition == "1st")


opening_service = OpeningService(ledger_service)
