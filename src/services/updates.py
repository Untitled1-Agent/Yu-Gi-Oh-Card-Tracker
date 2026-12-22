"""The app's automatic updates: which jobs exist and in which order. Works in any asyncio process:

    app.add_event_handler("startup", update_scheduler.start)
    app.add_event_handler("shutdown", update_scheduler.stop)
"""

from typing import Any

from src.core.persistence import persistence
from src.services.collection_values import CollectionTotals
from src.services.market_products import MarketProducts
from src.services.market_values import PriceBook
from src.services.price_collection import PriceArchive, PriceCollection
from src.services.sources import SourceClient
from src.services.update_scheduler import UpdateScheduler
from src.services.value_job import ValueJob


def _history() -> Any:
    from src.services.pricing_service import pricing_service

    return pricing_service.history


def _catalog() -> Any:
    from src.services.ygo_api import ygo_service

    return ygo_service


source_client = SourceClient()
price_archive = PriceArchive()
price_book = PriceBook(price_archive, source_client.store, _history)
collection_totals = CollectionTotals(price_book, lambda: persistence)
persistence.rename_listeners.append(collection_totals.rename)
value_job = ValueJob(price_book, collection_totals, _catalog)
update_scheduler = UpdateScheduler([*PriceCollection(source_client, price_archive).jobs(),
                                    *MarketProducts(source_client).jobs(), *value_job.jobs()])
