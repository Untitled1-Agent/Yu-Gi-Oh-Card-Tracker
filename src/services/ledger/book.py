"""The book: lots, costs and results computed from the recorded transactions.

Pure functions, nothing is stored here. Everything is derived again from the records, so
correcting a purchase price or moving a pull changes every later figure consistently, and
a change that does not add up is refused before it is written.

Cost rules:

* A purchase's extras (shipping, fees, discounts) are spread over its lines by line
  amount (all lines free: by quantity). Lines with an unknown price get no share.
* Sales, openings and losses take copies from the named lots, in the order recorded.
* Unopened packs taken out of an opened product leave with ``packs / all packs`` of its cost,
  running or finished. The following rules share out what is left.
* While an opening is running, recorded cards carry only their part of the cost
  (recorded / expected cards; pack sizes unknown: packs started / packs); the rest stays
  with the unopened packs. All of it is provisional.
* A finished opening first leaves ``unrecorded packs / packs`` of the cost with the packs
  nobody recorded. The rest is spread over recorded and unrecorded cards of the other
  packs by opening-day value. A card without a price that day counts with the median
  value of the priced cards of that opening (lower one of two); if no card has a price,
  or ``method`` is ``equal``, all cards count the same.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from src.services.ledger.model import (
    ADJUST_IN, ADJUST_OUT, ADJUST_REASONS, ItemRef, OpenInfo, Pull, Transaction,
)
from src.services.ledger.money import BASE_CURRENCY, convert, portion, split


class LedgerError(ValueError):
    """The records would not add up; ``problems`` says why, in plain words."""

    def __init__(self, problems: Iterable[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


# --------------------------------------------------------------------------- opening progress


@dataclass
class UnitProgress:
    unit: int
    count: int
    size: Optional[int]
    closed: bool

    @property
    def missing(self) -> Optional[int]:
        return None if self.size is None else max(0, self.size - self.count)

    @property
    def done(self) -> bool:
        return self.closed or (self.size is not None and self.count >= self.size)


@dataclass
class Progress:
    recorded: int
    fixed: UnitProgress
    fixed_extra: int  # copies in unit 0 beyond the known fixed contents
    units: List[UnitProgress]  # started packs, by number
    units_total: Optional[int]  # without the packs taken out unopened
    units_taken: int
    unit_size: Optional[int]
    current_unit: Optional[int]  # the pack the next card belongs to; None: every pack is full

    @property
    def units_started(self) -> int:
        return len(self.units)

    @property
    def units_done(self) -> int:
        return sum(1 for u in self.units if u.done)

    @property
    def units_unopened(self) -> Optional[int]:
        return None if self.units_total is None else max(0, self.units_total - len(self.units))

    @property
    def cards_left(self) -> Optional[int]:
        """Cards that can still be recorded; ``None`` when a pack size is unknown."""
        parts = [0 if self.fixed.closed else self.fixed.missing]
        parts += [0 if u.closed else u.missing for u in self.units]
        unopened = self.units_unopened
        parts.append(0 if unopened == 0 else None if unopened is None or self.unit_size is None
                     else unopened * self.unit_size)
        return None if any(p is None for p in parts) else sum(parts)

    @property
    def cards_not_recorded(self) -> Optional[int]:
        """Cards missing from started packs and the fixed contents (not from unopened packs)."""
        parts = [self.fixed.missing, *(u.missing for u in self.units)]
        return None if any(p is None for p in parts) else sum(parts)

    @property
    def expected(self) -> Optional[int]:
        """Cards in the whole product, counting packs that held more than usual."""
        missing, unopened = self.cards_not_recorded, self.units_unopened
        if missing is None or unopened is None or (unopened and self.unit_size is None):
            return None
        return self.recorded + missing + unopened * (self.unit_size or 0)

    @property
    def complete(self) -> bool:
        return self.units_unopened == 0 and self.fixed.done and all(u.done for u in self.units)


def opening_progress(info: OpenInfo, pulls: Iterable[Pull]) -> Progress:
    counts: Dict[int, int] = defaultdict(int)
    fixed_extra = recorded = taken = 0
    for pull in pulls:
        if pull.whole_unit:
            taken += 1
            continue
        recorded += 1
        if pull.unit == 0 and info.fixed_slots and pull.slot is None:
            fixed_extra += 1
        else:
            counts[pull.unit] += 1

    def unit(number: int) -> UnitProgress:
        special = info.units.get(str(number))
        default = info.fixed_total if number == 0 else info.unit_size
        return UnitProgress(number, counts.get(number, 0), special.size if special and special.size else default,
                            bool(special and special.closed))

    started = sorted({u for u in counts if u > 0} | {int(k) for k, v in info.units.items() if v.closed and k != "0"})
    units = [unit(number) for number in started]
    current: Optional[int] = None
    total = None if info.units_total is None else max(0, info.units_total - taken)
    if units and not units[-1].done:
        current = units[-1].unit
    elif total is None or (started[-1] if started else 0) < total:
        current = (started[-1] if started else 0) + 1
    else:
        current = next((n for n in range(1, total + 1) if not unit(n).done), None)
    return Progress(recorded, unit(0), fixed_extra, units, total, taken, info.unit_size, current)


# --------------------------------------------------------------------------- book


@dataclass
class Lot:
    id: str
    item: ItemRef
    date: str
    seq: int
    order: int
    quantity: int
    origin: str  # "buy", "open", "adjust"
    transaction_id: str
    cost: Optional[int] = None  # base cents for the whole lot, refunds already deducted
    refunded: int = 0
    used: int = 0
    remaining_cost: Optional[int] = None
    provisional: bool = False
    estimated: bool = False  # a pulled card without a price: its share rests on the median value
    expected: int = 0  # copies left that the owner has not confirmed as received
    unknown_reason: Optional[str] = None

    @property
    def remaining(self) -> int:
        return self.quantity - self.used


@dataclass
class Movement:
    """Copies that left a lot (or, with ``lot`` None, sold copies without a recorded purchase)."""

    transaction_id: str
    line_id: str
    type: str
    date: str
    item: ItemRef
    lot: Optional[str]
    quantity: int
    cost: Optional[int] = None
    proceeds: Optional[int] = None  # base cents after the owner's fees; for losses: money refunded
    reason: Optional[str] = None
    provisional: bool = False

    @property
    def result(self) -> Optional[int]:
        return None if self.cost is None or self.proceeds is None else self.proceeds - self.cost


@dataclass
class OpeningResult:
    id: str
    lot: str
    cost: Optional[int]
    recorded_cost: Optional[int]
    unopened_cost: Optional[int]  # with packs not opened yet (running) or never recorded (finished)
    unrecorded_cost: Optional[int]  # with cards missing from recorded packs
    unrecorded_cards: Optional[int]
    taken_cost: Optional[int]  # with packs taken out unopened
    unpriced_cards: int
    low_confidence_cards: int
    by_value: bool  # False: every card carries the same share
    estimate: Optional[int]  # value assumed for cards without a price; None: no card needed it
    provisional: bool
    progress: Progress


@dataclass
class Book:
    lots: Dict[str, Lot] = field(default_factory=dict)
    movements: List[Movement] = field(default_factory=list)
    openings: Dict[str, OpeningResult] = field(default_factory=dict)
    expenses: Dict[str, Optional[int]] = field(default_factory=dict)
    unassigned_extras: int = 0  # shipping of orders where every line price is unknown

    def balance(self) -> Dict[str, int]:
        """Where every known cent of cost went. ``difference`` is always 0."""
        acquired = sum(l.cost + l.refunded for l in self.lots.values() if l.origin != "open" and l.cost is not None)
        out = {
            "acquired": acquired,
            "refunded": sum(l.refunded for l in self.lots.values() if l.cost is not None),
            "in_stock": sum(l.remaining_cost for l in self.lots.values() if l.remaining_cost is not None),
            "sold": sum(m.cost for m in self.movements if m.type == "sell" and m.cost is not None),
            "lost": sum(m.cost for m in self.movements if m.type == "adjust" and m.cost is not None),
            "unopened_packs": sum(o.unopened_cost or 0 for o in self.openings.values()),
            "unrecorded_cards": sum(o.unrecorded_cost or 0 for o in self.openings.values()),
        }
        out["difference"] = acquired - sum(v for k, v in out.items() if k != "acquired")
        return out


def _base_amounts(tx: Transaction) -> Tuple[List[Optional[int]], Optional[int]]:
    """Base cents per line including its share of the extras, and extras no line could take."""
    known = [i for i, line in enumerate(tx.lines) if line.amount is not None]
    sign = -1 if tx.type == "sell" else 1  # fees reduce what a sale brings in
    extras = sign * sum(extra.amount for extra in tx.extras)
    amounts: List[Optional[int]] = [None] * len(tx.lines)
    if not known:
        return amounts, convert(extras, tx.currency, tx.fx_rate)
    weights = [tx.lines[i].amount for i in known]
    if not any(weights):
        weights = [tx.lines[i].quantity for i in known]
    totals = [tx.lines[i].amount + share for i, share in zip(known, split(extras, weights))]
    base_total = convert(sum(totals), tx.currency, tx.fx_rate)
    if base_total is None:
        return amounts, 0
    if tx.currency != BASE_CURRENCY:
        # Net sale lines can be negative (fees above the price); split() wants weights >= 0.
        positive = [max(0, t) for t in totals]
        if any(t < 0 for t in totals):
            singles = [convert(t, tx.currency, tx.fx_rate) for t in totals]
            rest = split(base_total - sum(singles), positive)
            totals = [s + r for s, r in zip(singles, rest)]
        else:
            totals = split(base_total, positive)
    for index, value in zip(known, totals):
        amounts[index] = value
    return amounts, 0


def _shape_problems(tx: Transaction) -> List[str]:
    """Rules one transaction must meet on its own."""
    problems, where = [], f"{tx.type} {tx.reference or tx.id}"
    if len({line.id for line in tx.lines}) != len(tx.lines):
        problems.append(f"{where}: line ids must be unique")
    if (tx.type == "open") != (tx.open is not None):
        problems.append(f"{where}: opening details belong to openings only")
    if tx.extras and tx.type not in ("buy", "sell"):
        problems.append(f"{where}: shipping and fees belong to a purchase or sale")
    for line in tx.lines:
        name = f"{where}, {line.item.label or line.item.key if line.item else line.label or 'line ' + line.id}"
        taken = sum(s.quantity for s in line.sources)
        if line.amount is not None and line.amount < 0:
            problems.append(f"{name}: the amount must not be negative")
        if line.expected and (tx.type != "buy" or line.expected > line.quantity):
            problems.append(f"{name}: only copies that were bought can still be on their way")
        if line.unknown_quantity and tx.type != "sell":
            problems.append(f"{name}: only sales can include copies without a purchase record")
        if tx.type == "expense":
            if line.amount is None or line.sources or line.item:
                problems.append(f"{name}: an expense needs an amount and no item")
        elif line.item is None:
            problems.append(f"{name}: an item is needed")
        elif tx.type == "buy":
            if line.sources or line.quantity < 1:
                problems.append(f"{name}: a purchase needs a quantity of at least 1")
        elif tx.type == "sell":
            if line.amount is None or line.quantity < 1:
                problems.append(f"{name}: a sale needs a quantity and an amount")
            if taken + line.unknown_quantity != line.quantity or any(s.quantity == 0 for s in line.sources):
                problems.append(f"{name}: the copies taken from purchases do not add up to {line.quantity}")
        elif tx.type == "open":
            if len(tx.lines) != 1 or line.quantity != 1 or taken != 1 or len(line.sources) != 1:
                problems.append(f"{name}: an opening opens exactly one sealed copy")
        elif line.reason not in ADJUST_REASONS:
            problems.append(f"{name}: the reason must be one of {', '.join(sorted(ADJUST_REASONS))}")
        elif line.reason in ADJUST_IN:
            if line.sources or line.quantity < 1:
                problems.append(f"{name}: a quantity of at least 1 is needed")
        elif line.reason in ADJUST_OUT:
            if line.quantity < 1 or taken != line.quantity or any(s.quantity == 0 for s in line.sources):
                problems.append(f"{name}: name the purchase each of the {line.quantity} copies came from")
        elif len(line.sources) != 1 or taken or line.quantity or not line.amount:
            problems.append(f"{name}: a refund needs one purchase, an amount and no quantity")
    if tx.type == "buy" and all(l.amount is not None for l in tx.lines):
        if sum(l.amount for l in tx.lines) + sum(e.amount for e in tx.extras) < 0:
            problems.append(f"{where}: discounts are larger than the order")
    return problems


def median_low(values: List[int]) -> int:
    return sorted(values)[(len(values) - 1) // 2]


def typical_value(info: OpenInfo, pulls: Iterable[Pull]) -> Optional[int]:
    """What a card without a price counts as; ``None`` if every card counts the same."""
    known = [p.valuation.amount for p in pulls if p.valuation and p.valuation.amount is not None]
    return median_low(known) if any(known) and info.method == "value" else None


def opening_weights(info: OpenInfo, pulls: List[Pull], missing: int) -> List[int]:
    """Weights of each pull plus one last entry for all unrecorded cards together."""
    typical = typical_value(info, pulls)
    if typical is None:
        return [1] * len(pulls) + [missing]
    values = [p.valuation.amount if p.valuation else None for p in pulls]
    other = typical if info.unrecorded_value is None else info.unrecorded_value
    return [typical if v is None else v for v in values] + [missing * other]


@dataclass
class _Shares:
    cards: List[Optional[int]]  # one per recorded card
    held: Optional[int] = None  # unopened packs still in the product
    unrecorded: Optional[int] = None
    packs: List[Optional[int]] = field(default_factory=list)  # one per pack taken out


def _spread(tx: Transaction, cost: Optional[int], cards: List[Pull], progress: Progress) -> _Shares:
    """Share out the cost of one opened product. The parts always add up to ``cost``."""
    taken = progress.units_taken
    if cost is None:
        return _Shares([None] * len(cards), packs=[None] * taken)
    info = tx.open
    whole = (progress.units_total or 0) + taken
    if not info.finished:
        packs = 0
        if taken:
            packs, cost = split(cost, [taken, whole - taken])
        out = _Shares([], unrecorded=0, packs=split(packs, [1] * taken))
        if not cards:
            out.held = cost
            return out
        expected = progress.expected
        if expected is not None:
            shared, out.held = split(cost, [len(cards), expected - len(cards)])
        elif progress.units_total and progress.units_started:
            shared, out.held = split(cost, [progress.units_started, progress.units_unopened])
        else:
            shared, out.held = cost, 0
        out.cards = split(shared, opening_weights(info, cards, 0)[:-1])
        return out
    closed = progress.units_unopened or 0  # taking one of these out later leaves the cards' cost alone
    packs = held = 0
    if whole and closed + taken:
        outside, cost = split(cost, [closed + taken, whole - closed - taken])
        packs, held = split(outside, [taken, closed])
    out = _Shares([], held, packs=split(packs, [1] * taken))
    missing = progress.cards_not_recorded
    if missing is None:
        missing = info.unrecorded_cards or 0
    if not cards and not missing:
        out.held, out.unrecorded = held + cost, 0
        return out
    parts = split(cost, opening_weights(info, cards, missing))
    out.cards, out.unrecorded = parts[:-1], parts[-1]
    return out


def build_book(transactions: Mapping[str, Transaction], pulls: Mapping[str, Pull]) -> Book:
    """Derive the whole book; raises :class:`LedgerError` if the records do not add up."""
    problems: List[str] = []
    txs = sorted(transactions.values(), key=lambda t: (t.seq, t.id))
    for tx in txs:
        problems.extend(_shape_problems(tx))
    if problems:
        raise LedgerError(problems)

    book = Book()
    amounts: Dict[str, List[Optional[int]]] = {}
    for tx in txs:
        amounts[tx.id], unassigned = _base_amounts(tx)
        if tx.type == "expense":
            book.expenses[tx.id] = None if None in amounts[tx.id] else sum(amounts[tx.id])
        if tx.type == "buy":
            book.unassigned_extras += unassigned or 0
        for order, line in enumerate(tx.lines):
            if tx.type == "buy" or line.reason in ADJUST_IN:
                cost = amounts[tx.id][order]
                reason = None if cost is not None else "no price recorded" if line.amount is None else "no exchange rate"
                lot = Lot(f"{tx.id}:{line.id}", line.item, tx.date, tx.seq, order, line.quantity, tx.type, tx.id,
                          cost=cost, unknown_reason=reason)
                book.lots[lot.id] = lot

    by_opening: Dict[str, List[Pull]] = defaultdict(list)
    for pull in sorted(pulls.values(), key=lambda p: (p.seq, p.order, p.id)):
        tx = transactions.get(pull.opening_id)
        if tx is None or tx.type != "open":
            problems.append(f"{pull.item.label or pull.id}: its opened product does not exist")
            continue
        by_opening[tx.id].append(pull)
        book.lots[pull.id] = Lot(pull.id, pull.item, tx.date, tx.seq, len(by_opening[tx.id]), 1, "open", tx.id)

    for opening_id, mine in by_opening.items():
        name, total = transactions[opening_id].lines[0].item.label, transactions[opening_id].open.units_total
        taken = sum(1 for p in mine if p.whole_unit)
        used = max((p.unit for p in mine if not p.whole_unit), default=0)
        if taken and total is None:
            problems.append(f"{name}: enter first how many packs it has")
        elif taken and taken + used > total:
            problems.append(f"{name}: {taken} packs were taken out unopened and cards are recorded up to pack {used}, "
                            f"but it has only {total} packs")

    # Quantities first: they do not depend on any cost.
    starts: Dict[Tuple[str, str, int], int] = {}
    refunds: Dict[str, int] = defaultdict(int)
    for tx in txs:
        for order, line in enumerate(tx.lines):
            for index, source in enumerate(line.sources):
                lot = book.lots.get(source.lot)
                label = line.item.label or line.item.key if line.item else line.id
                if lot is None:
                    problems.append(f"{label}: the purchase or pull {source.lot} does not exist (any more)")
                    continue
                if line.item and not line.item.same_item(lot.item):
                    problems.append(f"{label}: {source.lot} is a different item ({lot.item.label or lot.item.key})")
                if source.quantity == 0:
                    amount = amounts[tx.id][order]
                    if amount is None:
                        problems.append(f"{label}: enter the exchange rate of the refund first")
                    refunds[lot.id] += amount or 0
                    continue
                starts[(tx.id, line.id, index)] = lot.used
                lot.used += source.quantity
                if lot.used > lot.quantity:
                    problems.append(f"{lot.item.label or lot.id}: {lot.used} copies used, but only {lot.quantity} "
                                    f"came from {lot.id}")
        for line in tx.lines:
            if tx.type == "buy" and line.expected:
                book.lots[f"{tx.id}:{line.id}"].expected = line.expected
    for lot in book.lots.values():
        lot.expected = max(0, min(lot.expected, lot.remaining))
    if problems:
        raise LedgerError(problems)

    # Costs along the chain case -> box -> card.
    ready: set = set()

    def settle(lot: Lot) -> None:
        refund = refunds.get(lot.id, 0)
        if refund:
            if lot.cost is None:
                raise LedgerError([f"{lot.item.label or lot.id}: its cost is unknown, so a refund cannot be deducted; "
                                   "enter the cost first"])
            if refund > lot.cost:
                raise LedgerError([f"{lot.item.label or lot.id}: refunds are higher than its cost"])
            lot.refunded, lot.cost = refund, lot.cost - refund
        if lot.cost is not None:
            lot.remaining_cost = portion(lot.cost, lot.quantity, lot.used, lot.quantity)
        ready.add(lot.id)

    for lot in book.lots.values():
        if lot.origin != "open":
            settle(lot)
    waiting = [tx for tx in txs if tx.type == "open"]
    while waiting:
        later = []
        for tx in waiting:
            line = tx.lines[0]
            source = line.sources[0]
            if source.lot not in ready:
                later.append(tx)
                continue
            lot = book.lots[source.lot]
            start = starts[(tx.id, line.id, 0)]
            cost = None if lot.cost is None else portion(lot.cost, lot.quantity, start, start + 1)
            mine = by_opening.get(tx.id, [])
            progress = opening_progress(tx.open, mine)
            cards = [p for p in mine if not p.whole_unit]
            packs = [p for p in mine if p.whole_unit]
            shares = _spread(tx, cost, cards, progress)
            provisional = lot.provisional or not tx.open.finished
            estimate = typical_value(tx.open, cards)
            unpriced = {p.id for p in cards if p.valuation is None or p.valuation.amount is None}
            for pull, part in zip(cards + packs, shares.cards + shares.packs):
                pulled = book.lots[pull.id]
                pulled.cost = part
                pulled.provisional = lot.provisional if pull.whole_unit else provisional
                pulled.estimated = estimate is not None and pull.id in unpriced
                pulled.unknown_reason = None if part is not None else "the cost of the opened product is unknown"
                settle(pulled)
            missing = progress.cards_not_recorded
            assumed = unpriced or (tx.open.finished and missing and tx.open.unrecorded_value is None)
            book.openings[tx.id] = OpeningResult(
                tx.id, lot.id, cost, None if cost is None else sum(shares.cards), shares.held, shares.unrecorded,
                tx.open.unrecorded_cards if missing is None else missing,
                None if cost is None else sum(shares.packs), len(unpriced),
                sum(1 for p in cards if p.valuation is not None and p.valuation.confidence == "low"),
                estimate is not None, estimate if assumed else None, provisional, progress)
        if len(later) == len(waiting):
            raise LedgerError(["an opened product cannot come out of itself"])
        waiting = later

    for tx in txs:
        if tx.type not in ("sell", "adjust"):
            continue
        for order, line in enumerate(tx.lines):
            if tx.type == "adjust" and line.reason not in ADJUST_OUT:
                continue
            total = amounts[tx.id][order]
            if tx.type == "adjust" and line.amount is None:
                total = 0  # nothing was refunded
            position = 0
            rows = [(s.lot, s.quantity, i) for i, s in enumerate(line.sources)]
            if line.unknown_quantity:
                rows.append((None, line.unknown_quantity, -1))
            for lot_id, quantity, index in rows:
                proceeds = None if total is None else portion(total, line.quantity, position, position + quantity)
                position += quantity
                move = Movement(tx.id, line.id, tx.type, tx.date, line.item, lot_id, quantity,
                                proceeds=proceeds, reason=line.reason)
                if lot_id is not None:
                    lot = book.lots[lot_id]
                    start = starts[(tx.id, line.id, index)]
                    move.provisional = lot.provisional
                    if lot.cost is not None:
                        move.cost = portion(lot.cost, lot.quantity, start, start + quantity)
                book.movements.append(move)
    return book
