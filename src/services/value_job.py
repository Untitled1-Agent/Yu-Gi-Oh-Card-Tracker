"""The job after the downloads: today's values for the whole catalog and the total of every collection.

It asks nobody and starts when a price file, a product list or the catalog changed, and once on every new day.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from src.services.collection_values import CollectionTotals
from src.services.market_values import CardRef, PriceBook
from src.services.offload import io_bound
from src.services.sources import read_json, write_json
from src.services.update_scheduler import Job

logger = logging.getLogger(__name__)

PAUSE = timedelta(hours=1)  # an evening of catalog edits must not start it every minute


def collection_refs(persistence: Any) -> List[CardRef]:
    refs = []
    for name in persistence.list_collections():
        try:
            collection = persistence.load_collection(name)
        except Exception as exc:  # reported by the totals
            logger.warning("Collection %s cannot be read: %s", name, exc)
            continue
        refs += [CardRef(card.card_id, v.set_code, v.rarity) for card in collection.cards for v in card.variants]
    return refs


class ValueJob:
    def __init__(self, book: PriceBook, totals: CollectionTotals, catalog: Callable[[], Any]):
        """``catalog``: gives the catalog service, asked late because loading it takes time."""
        self.book, self.totals, self.catalog = book, totals, catalog

    @property
    def state_path(self) -> str:
        return os.path.join(self.book.archive.directory, "values_state.json")

    def signature(self) -> str:
        service = self.catalog()
        return self.book.signature([self.book._stamp(p) for p in (service._get_db_file("en"), service.overlay.path)])

    def due(self, moment: datetime, last: Optional[datetime]) -> bool:
        if last and moment - last < PAUSE:
            return False
        if not self.book.archive.days("cardmarket") and not self.book.archive.days("tcgplayer"):
            return False  # nothing collected yet
        return not self._built(self.signature()) or not self.totals.written_today()

    def _built(self, signature: str) -> bool:
        return ((read_json(self.state_path) or {}).get("signature") == signature
                and os.path.exists(self.book.current_path) and os.path.exists(self.book.links_path))

    async def run(self, progress: Callable[[str], None] = lambda _: None) -> Dict[str, Any]:
        signature = await io_bound(self.signature)
        result: Dict[str, Any] = {}
        if not await io_bound(self._built, signature):
            progress("values of all cards")
            cards = await self.catalog().load_card_database("en")
            owned = await io_bound(collection_refs, self.totals.persistence())
            result = await io_bound(self.book.build, cards, signature, owned)
            await io_bound(write_json, self.state_path, {"signature": signature})
        progress("value of the collections")
        return {**result, "totals": await io_bound(self.totals.record)}

    def jobs(self) -> List[Job]:
        return [Job("values", "Values of cards and collections", None, timedelta(days=1), self.run, self.due)]
