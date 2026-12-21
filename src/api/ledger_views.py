"""Typed responses of the ledger, sealed product and opening routes.

Money is a decimal string (``"12.34"``) with its currency next to it; ``null`` means
unknown, never zero.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel

from src.services.ledger.book import Lot, UnitProgress
from src.services.ledger.model import ItemRef, Pull, Transaction, Valuation
from src.services.ledger.money import BASE_CURRENCY, format_amount
from src.services.sealed.events import OpeningEvent
from src.services.sealed.matching import Suggestion
from src.services.sealed.openings import AssignResult, OpeningView
from src.services.sealed.products import SealedProduct, Stock


def eur(minor: Optional[int]) -> Optional[str]:
    return format_amount(minor, BASE_CURRENCY)


class PriceSourceOut(BaseModel):
    source: str
    price_type: Optional[str] = None
    date: Optional[str] = None
    amount: Optional[str] = None


class PriceOut(BaseModel):
    """A market value with everything it rests on."""

    amount: Optional[str]
    currency: str = BASE_CURRENCY
    as_of: str
    price_date: Optional[str]
    low: Optional[str]
    high: Optional[str]
    sources: List[PriceSourceOut]
    confidence: Literal["high", "medium", "low", "none"]
    rule: str
    set_by: Literal["market", "owner"]
    notes: List[str]

    @classmethod
    def of(cls, value: Optional[Valuation]) -> Optional["PriceOut"]:
        if value is None:
            return None
        return cls(amount=eur(value.amount), as_of=value.as_of, price_date=value.price_date, low=eur(value.low),
                   high=eur(value.high), confidence=value.confidence, rule=value.rule, set_by=value.set_by,
                   notes=value.notes, sources=[PriceSourceOut(
                       source=s.get("source", ""), price_type=s.get("price_type"), date=s.get("date"),
                       amount=eur(s.get("amount"))) for s in value.sources])


class LotOut(BaseModel):
    id: str
    item: ItemRef
    date: str
    origin: Literal["buy", "open", "adjust"]
    transaction_id: str
    quantity: int
    remaining: int
    cost: Optional[str]
    remaining_cost: Optional[str]
    currency: str = BASE_CURRENCY
    cost_status: Literal["known", "provisional", "unknown"]
    unknown_reason: Optional[str]

    @classmethod
    def of(cls, lot: Lot) -> "LotOut":
        status = "unknown" if lot.cost is None else "provisional" if lot.provisional else "known"
        return cls(id=lot.id, item=lot.item, date=lot.date, origin=lot.origin, transaction_id=lot.transaction_id,
                   quantity=lot.quantity, remaining=lot.remaining, cost=eur(lot.cost),
                   remaining_cost=eur(lot.remaining_cost), cost_status=status,
                   unknown_reason=lot.unknown_reason if lot.cost is None else None)


class SourceOut(BaseModel):
    lot: str
    quantity: int


class LineOut(BaseModel):
    id: str
    item: Optional[ItemRef]
    quantity: int
    amount: Optional[str]
    lot_id: Optional[str]
    sources: List[SourceOut]
    unknown_quantity: int
    reason: Optional[str]
    label: str
    link: Dict[str, str]


class ExtraOut(BaseModel):
    kind: str
    amount: str
    note: str


class TransactionOut(BaseModel):
    id: str
    revision: int
    type: Literal["buy", "sell", "open", "expense", "adjust"]
    date: str
    currency: str
    fx_rate: Optional[str]
    lines: List[LineOut]
    extras: List[ExtraOut]
    total: Optional[str]
    platform: str
    reference: Optional[str]
    counterparty: str
    note: str
    created_at: str
    updated_at: str

    @classmethod
    def of(cls, tx: Transaction, lots: Dict[str, Lot]) -> "TransactionOut":
        def money(minor: Optional[int]) -> Optional[str]:
            return format_amount(minor, tx.currency)

        amounts = [line.amount for line in tx.lines]
        extras = sum(e.amount for e in tx.extras) * (-1 if tx.type == "sell" else 1)
        lines = []
        for line in tx.lines:
            lot_id = f"{tx.id}:{line.id}"
            lines.append(LineOut(
                id=line.id, item=line.item, quantity=line.quantity, amount=money(line.amount),
                lot_id=lot_id if lot_id in lots else None, unknown_quantity=line.unknown_quantity, reason=line.reason,
                sources=[SourceOut(lot=s.lot, quantity=s.quantity) for s in line.sources], label=line.label,
                link=line.link))
        return cls(id=tx.id, revision=tx.revision, type=tx.type, date=tx.date, currency=tx.currency,
                   fx_rate=tx.fx_rate, lines=lines,
                   extras=[ExtraOut(kind=e.kind, amount=money(e.amount), note=e.note) for e in tx.extras],
                   total=None if None in amounts else money(sum(amounts) + extras), platform=tx.platform,
                   reference=tx.reference, counterparty=tx.counterparty, note=tx.note, created_at=tx.created_at,
                   updated_at=tx.updated_at)


class ChangeOut(BaseModel):
    """What every write returns besides the changed thing itself."""

    operation_id: Optional[str]  # for POST /ledger/undo; null: nothing had to change
    replayed: bool = False  # the same Idempotency-Key was used before; nothing was done again
    warnings: List[str] = []


class TransactionChange(ChangeOut):
    transaction: TransactionOut


class RemovedOut(ChangeOut):
    id: str


class TransactionList(BaseModel):
    transactions: List[TransactionOut]


class LotList(BaseModel):
    lots: List[LotOut]


class BalanceOut(BaseModel):
    """Where every known cent of cost is. ``difference`` is ``"0.00"`` unless there is a bug."""

    currency: str = BASE_CURRENCY
    acquired: str
    refunded: str
    in_stock: str
    sold: str
    lost: str
    unopened_packs: str
    unrecorded_cards: str
    difference: str
    unknown_cost_copies: int  # copies still owned whose cost is unknown


class OperationOut(BaseModel):
    id: str
    at: str
    name: str
    summary: str
    actor: str
    undone: bool
    undoes: Optional[str]
    records_changed: int


class OperationList(BaseModel):
    operations: List[OperationOut]


class UndoOut(ChangeOut):
    undone_operation_id: str
    summary: str


# --------------------------------------------------------------------------- sealed products


class StockOut(BaseModel):
    sealed: int
    opening: int
    opened: int
    sold: int
    gone: int
    known_cost: str
    unknown_cost_copies: int
    currency: str = BASE_CURRENCY
    lots: List[LotOut]


class ProductOut(BaseModel):
    product: SealedProduct
    missing: List[str]  # contents that must be entered before a copy can be opened
    stock: StockOut
    price: Optional[PriceOut]

    @classmethod
    def of(cls, row: Stock) -> "ProductOut":
        return cls(product=row.product, missing=row.product.missing_values(), price=PriceOut.of(row.price),
                   stock=StockOut(sealed=row.sealed, opening=row.opening, opened=row.opened, sold=row.sold,
                                  gone=row.gone, known_cost=eur(row.known_cost),
                                  unknown_cost_copies=row.unknown_cost_copies,
                                  lots=[LotOut.of(lot) for lot in row.lots]))


class ProductList(BaseModel):
    products: List[ProductOut]


class ProductChange(ChangeOut):
    product: ProductOut


class FixedCardProposal(BaseModel):
    """Cards the catalog knows for a deck. A proposal: the catalog has no copy counts."""

    cards: List[Dict[str, Any]]  # entries for ``fixed_cards`` of the product
    listed: int
    note: str


# --------------------------------------------------------------------------- openings


class PackOut(BaseModel):
    pack: int
    recorded: int
    size: Optional[int]
    missing: Optional[int]
    status: Literal["in_progress", "full", "closed"]

    @classmethod
    def of(cls, unit: UnitProgress) -> "PackOut":
        status = "closed" if unit.closed else "full" if unit.done else "in_progress"
        return cls(pack=unit.unit, recorded=unit.count, size=unit.size, missing=unit.missing, status=status)


class PacksOut(BaseModel):
    total: Optional[int]
    done: int
    unopened: Optional[int]
    current: Optional[int]  # where the next card goes; null: every pack is full
    cards_per_pack: Optional[int]
    started: List[PackOut]


class CardCountOut(BaseModel):
    recorded: int
    expected: Optional[int]
    left: Optional[int]  # can still be recorded; null: a pack size is unknown
    not_recorded: Optional[int]  # missing from started packs


class OpeningCostOut(BaseModel):
    """``total`` = ``recorded_cards`` + ``unopened_packs`` + ``not_recorded_cards``."""

    currency: str = BASE_CURRENCY
    total: Optional[str]
    recorded_cards: Optional[str]
    unopened_packs: Optional[str]
    not_recorded_cards: Optional[str]
    provisional: bool
    method: Literal["value", "equal"]
    cards_without_price: int
    cards_with_low_confidence: int


class PullOut(BaseModel):
    id: str
    opening_id: str
    item: ItemRef
    pack: int
    source_ref: Optional[str]
    assigned_by: Literal["auto", "owner", "agent", "checklist"]
    reasons: List[str]
    value: Optional[PriceOut]
    cost: Optional[str] = None
    sold: bool = False
    created_at: str

    @classmethod
    def of(cls, pull: Pull, cost: Optional[int] = None, sold: bool = False) -> "PullOut":
        return cls(id=pull.id, opening_id=pull.opening_id, item=pull.item, pack=pull.unit, source_ref=pull.source_ref,
                   assigned_by=pull.assigned_by, reasons=pull.reasons, value=PriceOut.of(pull.valuation),
                   cost=eur(cost), sold=sold, created_at=pull.created_at)


class ContentOut(BaseModel):
    slot: str
    item: ItemRef
    quantity: int
    recorded: int


class OpeningOut(BaseModel):
    id: str
    product_id: Optional[str]
    name: str
    type: Optional[str]
    language: Optional[str]
    set_codes: List[str]
    opened_on: str
    status: Literal["running", "complete", "finished"]  # complete: every card recorded, not settled yet
    finished_on: Optional[str]
    packs: PacksOut
    cards: CardCountOut
    fixed: Optional[PackOut]  # fixed contents and promos; null if the product has none
    cost: OpeningCostOut


class OpeningDetail(OpeningOut):
    contents: List[ContentOut]  # the list of fixed contents, to tick off
    pulls: List[PullOut]


def opening_out(view: OpeningView, detail: bool = False) -> OpeningOut:
    tx, progress, result = view.transaction, view.result.progress, view.result
    info, plan = tx.open, tx.open.plan
    status = "finished" if info.finished else "complete" if progress.complete and progress.recorded else "running"
    fields: Dict[str, Any] = dict(
        id=tx.id, product_id=plan.get("product_id"), name=plan.get("product_name") or "", type=plan.get("product_type"),
        language=plan.get("language"), set_codes=plan.get("set_codes") or [], opened_on=tx.date, status=status,
        finished_on=info.finished_on,
        packs=PacksOut(total=progress.units_total, done=progress.units_done, unopened=progress.units_unopened,
                       current=progress.current_unit, cards_per_pack=progress.unit_size,
                       started=[PackOut.of(u) for u in progress.units]),
        cards=CardCountOut(recorded=progress.recorded, expected=progress.expected, left=progress.cards_left,
                           not_recorded=result.unrecorded_cards),
        fixed=None if info.fixed_total == 0 and not progress.fixed.count else PackOut.of(progress.fixed),
        cost=OpeningCostOut(total=eur(result.cost), recorded_cards=eur(result.recorded_cost),
                            unopened_packs=eur(result.unopened_cost), not_recorded_cards=eur(result.unrecorded_cost),
                            provisional=result.provisional, method=info.method,
                            cards_without_price=result.unpriced_cards,
                            cards_with_low_confidence=result.low_confidence_cards))
    if not detail:
        return OpeningOut(**fields)
    ticked: Dict[str, int] = {}
    for pull in view.pulls:
        if pull.slot is not None:
            ticked[pull.slot] = ticked.get(pull.slot, 0) + 1
    return OpeningDetail(**fields, contents=[
        ContentOut(slot=e["slot"], item=e["item"], quantity=e["quantity"], recorded=ticked.get(e["slot"], 0))
        for e in plan.get("fixed_cards") or []],
        pulls=[PullOut.of(p, view.costs[p.id], view.sold[p.id]) for p in view.pulls])


class OpeningList(BaseModel):
    openings: List[OpeningOut]


class OpeningChangeOut(ChangeOut):
    opening: OpeningDetail


class CandidateOut(BaseModel):
    opening_id: str
    name: str
    pack: int
    likelihood: float  # orders the candidates; a rule of thumb, not a measured probability
    reasons: List[str]
    cautions: List[str]
    packs_unopened: Optional[int]
    cards_left: Optional[int]


class RejectionOut(BaseModel):
    opening_id: str
    name: str
    reason: str


class SuggestionOut(BaseModel):
    source_ref: Optional[str]
    decision: Literal["auto", "choose", "none", "assigned"]
    opening_id: Optional[str]
    pack: Optional[int]
    pull_id: Optional[str]
    reasons: List[str]
    candidates: List[CandidateOut]
    rejected: List[RejectionOut]

    @classmethod
    def of(cls, found: Suggestion, source_ref: Optional[str]) -> "SuggestionOut":
        return cls(source_ref=source_ref, decision=found.decision, opening_id=found.opening_id, pack=found.unit,
                   pull_id=found.pull_id, reasons=found.reasons,
                   candidates=[CandidateOut(opening_id=c.opening_id, name=c.name, pack=c.unit, likelihood=c.likelihood,
                                            reasons=c.reasons, cautions=c.cautions, packs_unopened=c.units_unopened,
                                            cards_left=c.cards_left) for c in found.candidates],
                   rejected=[RejectionOut(opening_id=r.opening_id, name=r.name, reason=r.reason)
                             for r in found.rejected])


class SuggestionList(BaseModel):
    suggestions: List[SuggestionOut]  # same order as the request


class AssignResultOut(BaseModel):
    source_ref: Optional[str]
    status: Literal["assigned", "already_assigned", "needs_choice", "ordinary"]
    opening_id: Optional[str]
    pack: Optional[int]
    pull_id: Optional[str]
    warnings: List[str]
    suggestion: Optional[SuggestionOut]

    @classmethod
    def of(cls, result: AssignResult) -> "AssignResultOut":
        return cls(source_ref=result.source_ref, status=result.status, opening_id=result.opening_id, pack=result.pack,
                   pull_id=result.pull_id, warnings=result.warnings,
                   suggestion=SuggestionOut.of(result.suggestion, result.source_ref) if result.suggestion else None)


class AssignOut(ChangeOut):
    results: List[AssignResultOut]  # same order as the request
    openings: List[OpeningOut]  # every opening that got a card, with its new counts


class CardsChangeOut(ChangeOut):
    pull_ids: List[str]
    openings: List[OpeningOut]


class EventOperation(BaseModel):
    id: str
    name: str
    summary: str
    undoes: Optional[str]
    actor: str
    at: str


class OpeningEventOut(BaseModel):
    type: Literal["hello", "opening.changed", "cards.unassigned", "resync"]
    seq: Optional[int] = None
    operation: Optional[EventOperation] = None
    openings: List[OpeningOut] = []
    removed_opening_ids: List[str] = []
    assigned: List[PullOut] = []
    changed: List[PullOut] = []
    released: List[PullOut] = []
    unassigned: List[AssignResultOut] = []


def event_out(event: OpeningEvent, views: List[OpeningView]) -> OpeningEventOut:
    costs = {pull_id: cost for view in views for pull_id, cost in view.costs.items()}
    sold = {pull_id: value for view in views for pull_id, value in view.sold.items()}

    def pulls(rows: List[Dict[str, Any]]) -> List[PullOut]:
        return [PullOut.of(Pull(**row), costs.get(row["id"]), sold.get(row["id"], False)) for row in rows]

    found = {view.transaction.id for view in views}
    return OpeningEventOut(
        type=event.type, seq=event.seq, operation=event.operation, openings=[opening_out(v) for v in views],
        removed_opening_ids=[i for i in event.opening_ids if i not in found], assigned=pulls(event.assigned),
        changed=pulls(event.changed), released=pulls(event.released), unassigned=event.data or [])
