"""One total per collection and day: ``data/prices/collection_totals.json``.

Written after the daily prices. A past day is never calculated again: it shows what the collection held and was worth
on that day, with the rule that was used then. Days on which the app did not run are missing and stay missing.

    {"schema_version": 1, "collections": {"Main.json": {"2026-12-22": {
        "copies": 120, "value": 45210, "unpriced_copies": 3, "uncertain_copies": 20, "uncertain_value": 9000,
        "price_date": "2026-12-22", "rule_version": "combined-2"}}}}        # money in cents, EUR
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Any, Callable, Dict, List

from src.core.audit import audit
from src.core.file_locks import lock_for
from src.core.persistence import PersistenceManager
from src.services import price_rule
from src.services.market_values import CardRef, PriceBook
from src.services.sources import read_json, write_json

logger = logging.getLogger(__name__)


def total(book: PriceBook, collection: Any, day: str) -> Dict[str, Any]:
    """Copies, value and how much of it is not sure. A copy without a price counts as unpriced, never as 0 euro."""
    rows = [(CardRef(card.card_id, variant.set_code, variant.rarity, variant.image_id, variant.variant_id), variant.total_quantity)
            for card in collection.cards for variant in card.variants if variant.total_quantity > 0]
    found = {"copies": 0, "value": 0, "unpriced_copies": 0, "uncertain_copies": 0, "uncertain_value": 0}
    dates: List[str] = []
    for (_, copies), value in zip(rows, book.values([ref for ref, _ in rows], day)):
        found["copies"] += copies
        if value.price.value is None:
            found["unpriced_copies"] += copies
            continue
        cents = max(1, round(value.price.value * 100)) * copies
        found["value"] += cents
        if value.price.confidence == price_rule.LOW:
            found["uncertain_copies"] += copies
            found["uncertain_value"] += cents
        if value.price_date:
            dates.append(value.price_date)
    return {**found, "price_date": max(dates, default=None), "rule_version": price_rule.RULE}


class CollectionTotals:
    def __init__(self, book: PriceBook, persistence: Callable[[], PersistenceManager], today: Callable[[], date] = date.today):
        self.book, self.persistence, self.today = book, persistence, today

    def rename(self, old: str, new: str) -> None:
        """The history follows a renamed collection."""
        with lock_for(self.path):
            stored = self._all()
            if old != new and old in stored:
                stored[new] = {**stored.get(new, {}), **stored.pop(old)}
                write_json(self.path, {"schema_version": 1, "currency": "EUR", "collections": stored})

    @property
    def path(self) -> str:
        return os.path.join(self.book.archive.directory, "collection_totals.json")

    def _all(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        return (read_json(self.path) or {}).get("collections") or {}

    def history(self, collection: str) -> Dict[str, Dict[str, Any]]:
        return self._all().get(collection) or {}

    def written_today(self) -> bool:
        day, stored = self.today().isoformat(), self._all()
        return all(day in stored.get(name, {}) for name in self.persistence().list_collections())

    def record(self) -> Dict[str, Any]:
        """Write today's totals (again, if they are there: the last run of a day counts)."""
        day, manager, totals, failed = self.today().isoformat(), self.persistence(), {}, []
        for name in manager.list_collections():
            try:
                totals[name] = total(self.book, manager.load_collection(name), day)
            except Exception as exc:  # one unreadable collection must not cost the others their day
                logger.warning("No total for collection %s: %s", name, exc)
                failed.append(name)
        with lock_for(self.path):
            stored = self._all()
            before = {name: stored.get(name, {}).get(day) for name in totals}
            for name, value in totals.items():
                stored.setdefault(name, {})[day] = value
            if totals and before != totals:
                write_json(self.path, {"schema_version": 1, "currency": "EUR", "collections": stored})
                audit.record("price", "collection_totals", "update", before={day: before}, after={day: totals},
                             summary=f"Recorded the value of {len(totals)} collection(s) on {day}")
        return {"day": day, "collections": len(totals), "failed": failed}
