"""Which opened product does a scanned card belong to? Pure functions, nothing is written.

A product *fits* when it is being opened, contains the card's set (or lists the card
itself), was sold in the card's language, and still has room for a card. Then:

* one clear fit: ``auto``;
* several fits: ``choose``, with the product used last as the suggestion;
* the owner said which product they are scanning into: ``auto`` for that product;
* anything that could make an automatic answer wrong (a copy of the same printing that was
  bought or recorded separately, an unclear language): ``choose``, never ``auto``;
* no fit: ``none``, an ordinary card.

``likelihood`` orders the candidates and helps explain them. It is a rule of thumb, not a
measured probability, and it never decides about ``auto``.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, List, Literal, Optional, Tuple

from src.services.ledger.book import Lot, Progress, opening_progress
from src.services.ledger.model import OpenInfo, Pull, Transaction
from src.services.sealed.yugioh import CardInput, code_language, same_printing, set_prefix

Decision = Literal["auto", "choose", "none", "assigned"]
LEARN_LANGUAGE_AFTER = 3  # recorded cards that agree before they speak for the box


@dataclass
class OpeningState:
    """One running opening as the matcher sees it."""

    id: str
    name: str
    info: OpenInfo
    progress: Progress
    last_used: int  # journal position of the last card or of the start
    slot_counts: Counter = field(default_factory=Counter)
    languages: Counter = field(default_factory=Counter)
    pulls: List[Pull] = field(default_factory=list)

    @classmethod
    def build(cls, tx: Transaction, pulls: Iterable[Pull]) -> "OpeningState":
        mine = list(pulls)
        return cls(
            id=tx.id, name=str(tx.open.plan.get("product_name") or tx.lines[0].item.label), info=tx.open,
            progress=opening_progress(tx.open, mine), last_used=max([tx.seq, *(p.seq for p in mine)]),
            slot_counts=Counter(p.slot for p in mine if p.slot is not None),
            languages=Counter(p.item.facets["language"] for p in mine if p.item.facets.get("language")), pulls=mine)

    @property
    def language(self) -> Optional[str]:
        return self.info.plan.get("language")

    def free_slot(self, card: CardInput) -> Tuple[bool, Optional[str]]:
        """(the fixed contents list this card, a slot that is still free)."""
        listed, wanted = False, card.item()
        for entry in self.info.plan.get("fixed_cards") or []:
            if entry["item"]["key"] == wanted.key or same_printing(entry["item"].get("info") or {}, wanted.info):
                listed = True
                if self.slot_counts[entry["slot"]] < entry["quantity"]:
                    return True, entry["slot"]
        return listed, None


@dataclass
class Candidate:
    opening_id: str
    name: str
    unit: int  # 0: fixed contents or promo
    slot: Optional[str]
    likelihood: float
    reasons: List[str]
    cautions: List[str]
    units_unopened: Optional[int]
    cards_left: Optional[int]


@dataclass
class Rejection:
    opening_id: str
    name: str
    reason: str


@dataclass
class Suggestion:
    decision: Decision
    opening_id: Optional[str] = None  # assigned, or suggested for "choose"
    unit: Optional[int] = None
    slot: Optional[str] = None
    candidates: List[Candidate] = field(default_factory=list)
    rejected: List[Rejection] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    pull_id: Optional[str] = None


def place(state: OpeningState, card: CardInput) -> Tuple[Optional[int], Optional[str], str]:
    """Where the card would go: (unit, slot, reason). Unit ``None``: it does not fit, and why."""
    listed, slot = state.free_slot(card)
    if slot is not None:
        return 0, slot, "It is on the list of fixed contents and not ticked off yet."
    if listed:
        return None, None, "Every copy of this card in this product is already recorded."
    prefix = set_prefix(card.set_code)
    if prefix not in (state.info.plan.get("set_codes") or []):
        return None, None, f"It does not contain cards of {prefix}."
    if state.progress.current_unit is not None:
        return state.progress.current_unit, None, f"The product contains packs of {prefix}."
    if state.progress.complete:
        return None, None, "Every card of this product is already recorded."
    if state.info.units_total == 0 and state.info.fixed_slots:
        return None, None, "The card is not on its list of contents."
    if state.info.units_total == 0 and not state.progress.fixed.done:
        return 0, None, f"The product contains cards of {prefix}."
    return None, None, "Every pack of this product is already recorded."


def _language_check(state: OpeningState, card: CardInput) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """(rejection, caution, reason)."""
    mine = code_language(card.set_code) or card.language
    if state.language:
        if mine is None:
            return None, f"The language of the card is not known; the product is {state.language}.", None
        if mine != state.language:
            return f"The product is {state.language}, the card is {mine}.", None, None
        return None, None, f"Language {mine} matches."
    if mine and sum(state.languages.values()) >= LEARN_LANGUAGE_AFTER and mine not in state.languages:
        usual = state.languages.most_common(1)[0][0]
        return None, f"The cards recorded so far are {usual}, this one is {mine}.", None
    return None, None, None


def suggest(card: CardInput, states: Iterable[OpeningState], separate: Iterable[Lot] = (),
            preferred_id: Optional[str] = None) -> Suggestion:
    """``separate``: lots with copies left that did not come out of an opened product."""
    fits: List[Tuple[OpeningState, Candidate]] = []
    rejected: List[Rejection] = []
    running = list(states)
    last = max(running, key=lambda s: s.last_used, default=None)
    for state in running:
        unit, slot, reason = place(state, card)
        if unit is None:
            rejected.append(Rejection(state.id, state.name, reason))
            continue
        refusal, caution, match = _language_check(state, card)
        if refusal:
            rejected.append(Rejection(state.id, state.name, refusal))
            continue
        reasons = [reason] + ([match] if match else [])
        weight = 1.0
        progress = state.progress
        started = next((u for u in progress.units if u.unit == unit), None)
        if unit and started is not None and started.count:
            size = f" of {started.size}" if started.size else ""
            reasons.append(f"Pack {unit} is in progress ({started.count}{size} cards).")
            weight += 2
        elif unit:
            total = f" of {progress.units_total}" if progress.units_total else ""
            reasons.append(f"Pack {unit}{total} would be next.")
        if state is last:
            reasons.append("It is the product used last.")
            weight += 3
        if state.id == preferred_id:
            reasons.insert(0, "You are scanning into this product.")
            weight += 20
        fits.append((state, Candidate(state.id, state.name, unit, slot, weight, reasons, [caution] if caution else [],
                                      progress.units_unopened, progress.cards_left)))
    if not fits:
        return Suggestion("none", rejected=rejected, reasons=["No opened product with cards left fits this card."])

    item = card.item()
    copies = [lot for lot in separate if lot.item.kind == "card" and (
        lot.item.key == item.key or same_printing(lot.item.info, item.info))]
    alternative = 0.5
    if copies:
        alternative = 4.0
        count = sum(lot.remaining for lot in copies)
        note = (f"You already recorded {count} separate {'copy' if count == 1 else 'copies'} of this printing "
                f"({copies[-1].date}); this could be that card.")
        for _, candidate in fits:
            candidate.cautions.append(note)
    total = sum(c.likelihood for _, c in fits) + alternative
    fits.sort(key=lambda f: (f[1].opening_id == preferred_id, f[0].last_used), reverse=True)
    for _, candidate in fits:
        candidate.likelihood = round(candidate.likelihood / total, 2)
    candidates = [candidate for _, candidate in fits]
    best = candidates[0]
    clear = len(candidates) == 1 or best.opening_id == preferred_id
    decision: Decision = "auto" if clear and not best.cautions else "choose"
    reasons = list(best.reasons) + list(best.cautions)
    if not clear:
        reasons.append(f"{len(candidates)} opened products fit; please check.")
    return Suggestion(decision, best.opening_id, best.unit, best.slot, candidates, rejected, reasons)
