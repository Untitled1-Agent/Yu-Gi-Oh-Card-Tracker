"""What a printing or a sealed product is worth: today, on an earlier day, and as a line over time.

``PriceBook`` joins three things: the product links (:mod:`market_links`), the collected prices
(:mod:`price_series`) and the one value rule (:mod:`price_rule`). Screens, the ledger and collection totals all ask
here, so they never disagree. Results are not stored as truth: a chart is calculated from the collected prices when it
is asked for, and ``current.json.gz`` is a cache of the newest day for the whole catalog.

Items are written ``card:<card id>/<variant id>`` or ``sealed:<product id>``. A sealed product id is Cardmarket's
number with the prefix ``cm-``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import statistics
import threading
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.core import rarities
from src.core.audit import audit
from src.core.file_locks import lock_for
from src.services import market_links, price_rule
from src.services.art_sources import code_key
from src.services.market_links import OPEN, RECORDED, Link, Printing
from src.services.price_collection import PriceArchive
from src.services.price_history import PURCHASE_SOURCES, PriceHistoryStore
from src.services.price_rule import Combined
from src.services.price_series import EDITIONS, PriceSeries, tcg_key
from src.services.sources import SourceStore, iso, now, read_json, write_atomic, write_json

logger = logging.getLogger(__name__)

LINKS_VERSION = 1
PRICE_AGE = 7  # a collected price is used for this many days when a later day is missing
RECORDED_AGE = 30  # and one that a person or an assistant recorded for this many
HISTORY_DAYS = 30
MAX_POINTS = 400
ITEM = re.compile(r"^(?:card:(?P<card>\d{1,12})/(?P<variant>[A-Za-z0-9_-]{1,64})|sealed:(?P<sealed>[A-Za-z0-9_-]{1,64}))$")


@dataclass(frozen=True)
class CardRef:
    card_id: int
    set_code: str
    rarity: str
    image_id: Optional[int] = None
    variant_id: str = ""

    @property
    def printing(self) -> Printing:
        return self.card_id, self.set_code, self.rarity

    @property
    def key(self) -> str:
        return f"card:{self.card_id}|{self.set_code.upper()}|{rarities.key(self.rarity)}|{self.image_id or ''}"


@dataclass(frozen=True)
class Products:
    """The products an item can be. ``contains``: a box id and how many of it a case holds."""

    link: Link
    tcgplayer: Optional[int] = None
    sealed: bool = False
    contains: Optional[Tuple[int, int]] = None


@dataclass(frozen=True)
class Value:
    price: Combined
    price_date: Optional[str]
    confirmed: bool
    link: Optional[str]
    source: str = "cardmarket"
    raw: Optional[float] = None
    us_market: Optional[float] = None
    us_date: Optional[str] = None
    rate: Optional[float] = None


NOTHING = Combined(None, None, None, None, price_rule.NONE, ("no product found",), None)


class PriceBook:
    """``sealed_number``: hook for other sealed product ids (the ledger's ``sp-...``) -> Cardmarket's number, or -1."""

    def __init__(self, archive: PriceArchive, sources: SourceStore, history: Callable[[], PriceHistoryStore],
                 today: Callable[[], date] = date.today, sealed_number: Optional[Callable[[str], int]] = None):
        self.archive, self.sources, self.history, self.today = archive, sources, history, today
        self.sealed_number = sealed_number or product_number
        self.series = PriceSeries(archive)
        self._lock = threading.RLock()
        self._links: Optional[Tuple[Any, Dict[str, Any]]] = None
        self._current: Optional[Tuple[Any, Dict[str, Any]]] = None
        self._recorded: Optional[Tuple[Any, Dict[str, Dict[str, Any]]]] = None
        self._recorded_index: Optional[Tuple[Any, Dict[str, List[Dict[str, Any]]]]] = None

    # files ---------------------------------------------------------------

    @property
    def links_path(self) -> str:
        return os.path.join(self.archive.directory, "links.json.gz")

    @property
    def recorded_path(self) -> str:
        return os.path.join(self.archive.directory, "recorded_links.json")

    @property
    def current_path(self) -> str:
        return os.path.join(self.archive.directory, "current.json.gz")

    @staticmethod
    def _stamp(path: str) -> Optional[int]:
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return None

    @staticmethod
    def _load(path: str) -> Optional[Dict[str, Any]]:
        try:
            with gzip.open(path, "rb") as handle:
                return json.loads(handle.read())
        except FileNotFoundError:
            return None
        except (OSError, EOFError, ValueError) as exc:
            logger.error("%s is damaged and will be built again: %s", path, exc)
            try:
                os.remove(path)  # so that the job sees that it is missing
            except OSError:
                pass
            return None

    def recorded(self) -> Dict[str, Dict[str, Any]]:
        """Links a person or an assistant stated, by item key."""
        return (read_json(self.recorded_path) or {}).get("links") or {}

    def record_link(self, key: str, link: Optional[Mapping[str, Any]], summary: str) -> Optional[Dict[str, Any]]:
        """Store or (None) forget a link. Returns the previous one."""
        with lock_for(self.recorded_path):
            links = self.recorded()
            before = links.pop(key, None)
            if link is not None:
                links[key] = {**link, "recorded_at": iso(now())}
            if link is None and before is None:
                return None
            write_json(self.recorded_path, {"schema_version": 1, "links": links})
            audit.record("price_link", key, "update" if before and link else "create" if link else "delete",
                         before=before, after=links.get(key), summary=summary)
        return before

    def link_key(self, item: Any) -> str:
        return item.key if isinstance(item, CardRef) else f"sealed:cm-{self.sealed_number(str(item))}"

    def known_product(self, product: int) -> bool:
        day = max(self.series.days("cardmarket"), default=None)
        return bool(day and self.series.read("cardmarket", product, day, day))

    def product_values(self, products: Sequence[int], sealed: bool) -> Dict[int, Combined]:
        """Today's value of single products, to choose between them."""
        wanted = [Products(Link((i,), market_links.EXACT), sealed=sealed) for i in products]
        context = self._context(self.today().isoformat(), wanted)
        return {i: self._market(p, context).price for i, p in zip(products, wanted)}

    # building ------------------------------------------------------------

    def signature(self, catalog: Any) -> str:
        """Changes when the values have to be calculated again."""
        days = {source: self.archive.days(source) for source in ("cardmarket", "tcgplayer")}
        parts = [price_rule.RULE, LINKS_VERSION, catalog, self._stamp(self.recorded_path),
                 *([len(d), self._stamp(self.archive.path(source, d[-1]))] for source, d in days.items() if d),
                 self._stamp(self.archive.rates_path),
                 *(self._stamp(self.sources.document_path(n)) for n in ("cardmarket_singles", "cardmarket_sealed", "tcgplayer_products"))]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:20]

    def build(self, cards: Iterable[Any], signature: str, owned: Iterable[CardRef] = ()) -> Dict[str, Any]:
        """Links and today's values for the whole catalog. ``cards``: the English catalog as the app shows it,
        ``owned``: printings of other languages that should have a value too."""
        self.series.catch_up()
        days = self.archive.days("cardmarket")
        guide = self._day("cardmarket", days[-1]) if days else {}
        us_days = self.archive.days("tcgplayer")
        us = self._us_day(us_days[-1]) if us_days else {}
        singles = (self.sources.read("cardmarket_singles") or {}).get("products") or []
        sealed = (self.sources.read("cardmarket_sealed") or {}).get("products") or []
        theirs = self.sources.read("tcgplayer_products") or {"products": [], "sets": {}}
        sets = market_links.sets_of(cards)
        tcg = market_links.tcgplayer_links(sets, theirs["products"], theirs["sets"])
        us_price = {p: us[ids[0]] for p, ids in tcg.items() if len(ids) == 1 and ids[0] in us}
        europe = {i: g.get("avg30") or g.get("trend") or 0.0 for i, g in guide.items()}
        links = market_links.cardmarket_links(sets, singles, market_links.match_expansions(singles, sealed, sets), europe, us_price)
        rows = [[*p, list(link.products), link.method, tcg[p][0] if len(tcg.get(p, ())) == 1 else None]
                for p, link in sorted(links.items())]
        rows += [[*p, [], OPEN, ids[0]] for p, ids in sorted(tcg.items()) if p not in links and len(ids) == 1]
        document = {"schema_version": LINKS_VERSION, "made_at": iso(now()), "printings": rows,
                    "sealed": market_links.sealed_rows(sealed, theirs["products"])}
        write_atomic(self.links_path, gzip.compress(json.dumps(document, separators=(",", ":")).encode(), 6, mtime=0))
        return self._build_current(signature, owned)

    def _build_current(self, signature: str, owned: Iterable[CardRef]) -> Dict[str, Any]:
        links = self._link_index()
        day = self.today().isoformat()
        context = self._context(day, None)
        columns: Dict[str, List[Any]] = defaultdict(list)
        count: Dict[str, int] = defaultdict(int)
        sealed_columns: Dict[str, List[Any]] = defaultdict(list)

        def put(target: Dict[str, List[Any]], value: Value) -> None:
            price = value.price
            for name, number in (("value", price.value), ("low", price.low), ("high", price.high), ("offer", price.lowest_offer)):
                target[name].append(None if number is None else max(1, round(number * 100)))
            target["state"].append(price.state)
            target["date"].append(value.price_date)
            target["confirmed"].append(value.confirmed)

        extra = {ref.printing for ref in owned} - set(links["printings"])
        for card_id, code, rarity in [*links["printings"], *sorted(extra)]:
            value = self._market(self._products(CardRef(card_id, code, rarity)), context)
            columns["card_id"].append(card_id)
            columns["set_code"].append(code)
            columns["rarity"].append(rarity)
            put(columns, value)
            count[value.price.state] += 1
        for product in links["sealed"].values():
            value = self._market(self._sealed(f"cm-{product['id']}"), context)
            for name in ("id", "name", "category"):
                sealed_columns[name].append(f"cm-{product['id']}" if name == "id" else product[name])
            put(sealed_columns, value)
        document = {"schema_version": 1, "signature": signature, "day": day, "currency": "EUR", "rule_version": price_rule.RULE,
                    "price_date": context.guide_day, "rate": context.rate, "printings": columns, "sealed": sealed_columns}
        body = json.dumps(document, separators=(",", ":")).encode()
        document["version"] = hashlib.sha256(body).hexdigest()[:16]
        write_atomic(self.current_path, gzip.compress(json.dumps(document, separators=(",", ":")).encode(), 6, mtime=0))
        return {"day": day, "price_date": context.guide_day, "printings": len(columns["card_id"]), "states": dict(count),
                "sealed": len(sealed_columns["id"])}

    def current(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            stamp = self._stamp(self.current_path)
            if stamp is None:
                return None
            if self._current is None or self._current[0] != stamp:
                document = self._load(self.current_path)
                if document is None:
                    return None
                self._current = (stamp, document)
            return self._current[1]

    def current_file(self, version: str) -> Optional[bytes]:
        """The compressed document if it is this version."""
        with self._lock:
            document = self.current()
            if document is None or document["version"] != version:
                return None
            with open(self.current_path, "rb") as handle:
                return handle.read()

    # daily files ---------------------------------------------------------

    def _day(self, source: str, day: str) -> Dict[int, Dict[str, Optional[float]]]:
        columns = (self.archive.read(source, day) or {"columns": {"product": []}})["columns"]
        names = [n for n in ("trend", "avg", "low", "avg7", "avg30") if n in columns]
        return {product: {n: columns[n][row] for n in names} for row, product in enumerate(columns["product"])}

    def _us_day(self, day: str) -> Dict[int, float]:
        """TCGplayer market price per product; the middle one if editions differ."""
        columns = (self.archive.read("tcgplayer", day) or {"columns": {"product": [], "market": []}})["columns"]
        found: Dict[int, List[float]] = defaultdict(list)
        for product, price in zip(columns["product"], columns["market"]):
            if price:
                found[product].append(price)
        return {product: statistics.median(prices) for product, prices in found.items()}

    @dataclass
    class Context:
        """Everything known on one day."""

        guide_day: Optional[str]
        us_day: Optional[str]
        guide: Dict[int, Dict[str, Optional[float]]]
        us: Dict[int, float]
        rate: Optional[float]
        trends: Mapping[int, Sequence[float]]

    def _context(self, day: str, wanted: Optional[Sequence[Optional[Products]]]) -> "PriceBook.Context":
        """``wanted`` None: everything, from the daily files. Else only these products, from the series."""
        guide_day = _last(sorted(self.series.days("cardmarket")), day)
        us_day = _last(sorted(self.series.days("tcgplayer")), day)
        rate = self.archive.rate(us_day or day)
        since = _before(guide_day or day, HISTORY_DAYS)
        if wanted is None:
            return self.Context(guide_day, us_day, self._day("cardmarket", guide_day) if guide_day else {},
                                self._us_day(us_day) if us_day else {}, rate[1] if rate else None,
                                self.series.trends_since(list(self._link_index()["sealed"]), since))
        products = [p for p in wanted if p]
        guide: Dict[int, Dict[str, Optional[float]]] = {}
        trends: Dict[int, List[float]] = {}
        us: Dict[int, float] = {}
        singles = {i for p in products if not p.sealed for i in p.link.products}
        sealed = {i for p in products if p.sealed for i in (*p.link.products, *(p.contains or ())[:1])}
        if guide_day:
            guide = {i: dict(d[-1].prices) for i, d in self.series.read_many("cardmarket", list(singles), guide_day, guide_day).items() if d}
            for i, days in self.series.read_many("cardmarket", list(sealed), since, guide_day).items():
                trends[i] = [d.prices["trend"] for d in days if d.prices["trend"]]
                if days and days[-1].date == guide_day:
                    guide[i] = dict(days[-1].prices)
        if us_day:
            keys = {tcg_key(p.tcgplayer, e): p.tcgplayer for p in products if p.tcgplayer for e in (*EDITIONS, "Other")}
            found: Dict[int, List[float]] = defaultdict(list)
            for key, days in self.series.read_many("tcgplayer", list(keys), us_day, us_day).items():
                found[keys[key]] += [d.prices["market"] for d in days if d.prices["market"]]
            us = {product: statistics.median(prices) for product, prices in found.items() if prices}
        return self.Context(guide_day, us_day, guide, us, rate[1] if rate else None, trends)

    # links ---------------------------------------------------------------

    def _link_index(self) -> Dict[str, Any]:
        with self._lock:
            stamp = self._stamp(self.links_path)
            if self._links is None or self._links[0] != stamp:
                document = self._load(self.links_path) or {"printings": [], "sealed": []}
                printings, general = {}, {}
                for card_id, code, rarity, products, method, tcg in document["printings"]:
                    entry = Products(Link(tuple(products), method), tcg)
                    printings[card_id, code, rarity] = entry
                    known = rarities.find(rarity)
                    key = (card_id, code_key(code), known.name if known else rarity)
                    # Two printings of other regions with the same number: neither may answer for a third.
                    general[key] = entry if key not in general or general[key] == entry else None
                self._links = (stamp, {"printings": printings, "general": general,
                                       "sealed": {p["id"]: p for p in document["sealed"]}})
            return self._links[1]

    def _products(self, ref: CardRef) -> Optional[Products]:
        index = self._link_index()
        found = index["printings"].get(ref.printing)
        if found is None:
            known = rarities.find(ref.rarity)
            found = index["general"].get((ref.card_id, code_key(ref.set_code), known.name if known else ref.rarity))
        recorded = self._recorded_links()
        stated = recorded.get(ref.key) or recorded.get(CardRef(*ref.printing).key)
        if stated:
            old = found or Products(Link((), OPEN))
            return Products(Link((stated["cardmarket"],), RECORDED) if stated.get("cardmarket") else old.link,
                            stated.get("tcgplayer") or old.tcgplayer)
        return found

    def _recorded_links(self) -> Dict[str, Dict[str, Any]]:
        stamp = self._stamp(self.recorded_path)
        cached = self._recorded
        if cached is None or cached[0] != stamp:
            cached = self._recorded = (stamp, self.recorded())
        return cached[1]

    def _sealed(self, item: str) -> Optional[Products]:
        product = self.sealed_number(item)
        row = self._link_index()["sealed"].get(product)
        if row is None:
            return None
        stated = self._recorded_links().get(f"sealed:cm-{product}") or {}
        return Products(Link((product,), market_links.EXACT), stated.get("tcgplayer") or row["tcgplayer"], True,
                        tuple(row["contains"]) if row["contains"] else None)

    def products(self, item: Any) -> Optional[Products]:
        return self._products(item) if isinstance(item, CardRef) else self._sealed(str(item))

    # values --------------------------------------------------------------

    def _market(self, products: Optional[Products], context: "PriceBook.Context") -> Value:
        if products is None:
            return Value(NOTHING, None, False, None)
        us = context.us.get(products.tcgplayer) if products.tcgplayer else None
        us_eur = us / context.rate if us and context.rate else None
        ids = products.link.products
        if len(ids) > 1 or (ids and not products.link.confirmed):
            price = price_rule.unconfirmed([price_rule.combine(context.guide.get(i, {})) for i in ids])
            return Value(price, context.guide_day if price.value or price.lowest_offer else None, False, products.link.method)
        guide = context.guide.get(ids[0], {}) if ids else {}
        price = price_rule.combine(guide, sealed=products.sealed, us_eur=us_eur, contents=self._contents(products, context),
                                   history=context.trends.get(ids[0]) if products.sealed and ids else None)
        day = context.us_day if price.state == "converted" else None if price.state == "none" else context.guide_day
        return Value(price, day, products.link.confirmed or not ids,
                     products.link.method if ids else None, raw=guide.get("trend"), us_market=us,
                     us_date=context.us_day if us else None, rate=context.rate)

    def _contents(self, products: Products, context: "PriceBook.Context") -> Optional[float]:
        if not products.contains:
            return None
        box, boxes = products.contains
        value = price_rule.combine(context.guide.get(box, {}), sealed=True, history=context.trends.get(box)).value
        return value * boxes * price_rule.CASE_FACTOR if value else None

    def values(self, items: Iterable[Any], day: Optional[str] = None) -> List[Value]:
        """Values of many items on one day. Items are :class:`CardRef` or a sealed product id."""
        day, items = day or self.today().isoformat(), list(items)
        products = [self.products(item) for item in items]
        context = self._context(day, products)
        found = []
        for item, known in zip(items, products):
            value = self._market(known, context)
            if value.price.value is None or not value.confirmed:
                value = self._stated_price(item, day) or value
            found.append(value)
        return found

    def _stated_price(self, item: Any, day: str) -> Optional[Value]:
        """The newest EUR price a person or an assistant recorded; only used where the market gives no sure value."""
        earliest = (date.fromisoformat(day) - timedelta(days=RECORDED_AGE)).isoformat()
        points = [(p["t"], float(p["p"]), s["source"]) for s in self._recorded_series(item)
                  if s["currency"] == "EUR" and (s["source"] == "manual" or s["source"].startswith("agent:"))
                  and s["price_type"] not in ("offer", "low", "purchase")
                  for p in s["points"] if p.get("p") and earliest <= p["t"][:10] <= day]
        if not points:
            return None
        stamp, price, source = max(points)
        return Value(Combined(price, price, price, "recorded price", price_rule.MEDIUM, ("recorded by hand",), None),
                     stamp[:10], True, RECORDED, source=source, raw=price)

    def _recorded_series(self, item: Any) -> List[Dict[str, Any]]:
        store = self.history()
        everything = store.series()
        with self._lock:
            mark = (id(everything), self._stamp(store.path), len(everything))
            if self._recorded_index is None or self._recorded_index[0] != mark:
                index: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
                for series in list(everything.values()):
                    subject = series["subject"]
                    if series["source"] in PURCHASE_SOURCES or series["price_type"] == "purchase":
                        continue  # what the owner paid is not a market price; the ledger shows it
                    if subject["kind"] == "variant":
                        index[f"{subject['card_id']}/{subject['variant_id']}"].append(series)
                    elif subject["kind"] == "product" and subject.get("name"):
                        index[subject["name"].lower()].append(series)
                self._recorded_index = (mark, index)
            index = self._recorded_index[1]
        if isinstance(item, CardRef):
            return index.get(f"{item.card_id}/{item.variant_id}", [])
        row = self._link_index()["sealed"].get(self.sealed_number(str(item)))
        return index.get(row["name"].lower(), []) if row else []

    # history -------------------------------------------------------------

    def chart(self, item: Any, ref: str, since: Optional[str] = None, until: Optional[str] = None,
              max_points: int = MAX_POINTS) -> List[Dict[str, Any]]:
        """All series of one item. A day without a price has no point; gaps stay gaps."""
        products = self.products(item)
        found: List[Dict[str, Any]] = []

        def add(name: str, source: str, currency: str, kind: str, label: str, points: List[Dict[str, Any]],
                confirmed: bool = True) -> None:
            if points:
                found.append({"id": name, "item_ref": ref, "source": source, "currency": currency, "kind": kind,
                              "label": label, "starts_on": points[0]["date"], "link_confirmed": confirmed,
                              "points": thin(points, max_points)})

        if products:
            rates = self.archive.rates()
            us = self._us_points(products, since, until)
            combined = self._combined_points(products, us, rates, since, until)
            ids = products.link.products
            add("combined", "cardmarket", "EUR", "combined", "Europe, Cardmarket", combined, products.link.confirmed)
            if products.link.confirmed and not products.sealed and len(ids) == 1:
                add("average", "cardmarket", "EUR", "average", "Average before the first recorded day",
                    self._averages(ids[0], since, until))
            for edition, days in us.items():
                add(f"tcgplayer:{edition}", "tcgplayer", "USD", "trend", f"US, TCGplayer, {edition}", [
                    _point(d.date, d.prices["market"], low=d.prices["low"]) for d in days if d.prices["market"]])
            for edition, days in us.items():
                converted = [_point(d.date, d.prices["market"] / rate[1], raw=d.prices["market"], rate=rate[1])
                             for d in days if d.prices["market"] and (rate := _rate(rates, d.date))]
                add(f"converted:{edition}", "tcgplayer", "EUR", "converted", f"US price in EUR, {edition}", converted)
        for series in self._recorded_series(item):
            points: Dict[str, Dict[str, Any]] = {}
            for point in series["points"]:
                day = point["t"][:10]
                if point.get("p") and (not since or day >= since) and (not until or day <= until):
                    points[day] = _point(day, float(point["p"]))
            details = [series["price_type"], *(str(series[k]) for k in ("condition", "language") if series.get(k))]
            add(f"recorded:{series['source']}:{':'.join(details)}", series["source"], series["currency"], "archived",
                f"{series['source']}, {', '.join(details)}", [points[d] for d in sorted(points)])
        return found

    def _us_points(self, products: Products, since: Optional[str], until: Optional[str]) -> Dict[str, List[Any]]:
        if not products.tcgplayer:
            return {}
        keys = {tcg_key(products.tcgplayer, edition): edition for edition in (*EDITIONS, "Other")}
        found = self.series.read_many("tcgplayer", list(keys), since, until)
        return {keys[key]: days for key, days in found.items() if days}

    def _combined_points(self, products: Products, us: Mapping[str, List[Any]], rates: Mapping[str, float],
                         since: Optional[str], until: Optional[str]) -> List[Dict[str, Any]]:
        earlier = _before(since, HISTORY_DAYS) if since and products.sealed else since
        box = products.contains[0] if products.contains else None
        found = self.series.read_many("cardmarket", [*products.link.products, *([box] if box else [])], earlier, until)
        by_product = {i: {d.date: d.prices for d in found[i]} for i in products.link.products}
        box_days = {d.date: d.prices for d in found[box]} if box else {}
        us_by_day: Dict[str, List[float]] = defaultdict(list)
        for days in us.values():
            for day in days:
                if day.prices["market"]:
                    us_by_day[day.date].append(day.prices["market"])
        us_days = sorted(self.series.days("tcgplayer"))
        points = []
        for day in sorted({d for days in by_product.values() for d in days}):
            if since and day < since:
                continue
            if not products.link.confirmed:
                price = price_rule.unconfirmed([price_rule.combine(days[day]) for days in by_product.values() if day in days])
                if price.value is not None:  # a range, never a line through the cheapest version
                    points.append({**_point(day, None, price.low, price.high, price.confidence)})
                continue
            prices = next(iter(by_product.values()))
            us_day = _last(us_days, day)
            us_rate = _rate(rates, us_day) if us_day else None
            us_eur = statistics.median(us_by_day[us_day]) / us_rate[1] if us_rate and us_by_day.get(us_day) else None
            contents = None
            if box and day in box_days:
                value = price_rule.combine(box_days[day], sealed=True, history=_trends(box_days, day)).value
                contents = value * products.contains[1] * price_rule.CASE_FACTOR if value else None
            price = price_rule.combine(prices[day], sealed=products.sealed, us_eur=us_eur, contents=contents,
                                       history=_trends(prices, day) if products.sealed else None)
            if price.value is not None:
                points.append(_point(day, price.value, price.low, price.high, price.confidence, prices[day]["trend"],
                                     us_rate[1] if us_eur and us_rate else None))
        return points

    def _averages(self, product: int, since: Optional[str], until: Optional[str]) -> List[Dict[str, Any]]:
        """What Cardmarket's own averages say about the weeks before the first recorded day."""
        first = next(iter(self.series.read("cardmarket", product)), None)
        if first is None:
            return []
        points = []
        for name, days in (("avg30", 30), ("avg7", 7)):
            start = (date.fromisoformat(first.date) - timedelta(days=days)).isoformat()
            if first.prices[name] and (not since or first.date >= since) and (not until or start <= until):
                points.append({**_point(first.date, first.prices[name]), "from_date": start})
        return points

    def revision(self) -> str:
        """Changes when any chart may have changed."""
        parts = [price_rule.RULE, self.series.revision(), self._stamp(self.links_path), self._stamp(self.recorded_path),
                 self._stamp(self.archive.rates_path), self._stamp(self.history().path)]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:20]


def product_number(item: Any) -> int:
    """``cm-123`` -> 123; -1 (no product) for anything else."""
    match = re.fullmatch(r"cm-(\d{1,12})", str(item))
    return int(match.group(1)) if match else -1


def _point(day: str, value: Optional[float], low: Optional[float] = None, high: Optional[float] = None,
           confidence: Optional[str] = None, raw: Optional[float] = None, rate: Optional[float] = None) -> Dict[str, Any]:
    def money(number: Optional[float]) -> Optional[float]:
        return None if number is None else round(number, 2)

    return {"date": day, "value": money(value), "low": money(low), "high": money(high), "confidence": confidence,
            "raw": money(raw), "rate": rate}


def _rate(rates: Mapping[str, float], day: str) -> Optional[Tuple[str, float]]:
    """The rate of the day, or the last one before it (weekends, holidays) up to a week back."""
    moment = date.fromisoformat(day)
    for back in range(PRICE_AGE + 1):
        stamp = (moment - timedelta(days=back)).isoformat()
        if stamp in rates:
            return stamp, rates[stamp]
    return None


def _before(day: str, days: int) -> str:
    return (date.fromisoformat(day) - timedelta(days=days)).isoformat()


def _last(days: Sequence[str], day: str) -> Optional[str]:
    """The newest of ``days`` (sorted) up to ``day``, unless it is too old to be used."""
    at = bisect_right(days, day)
    return days[at - 1] if at and days[at - 1] >= _before(day, PRICE_AGE) else None


def _trends(days: Mapping[str, Mapping[str, Optional[float]]], day: str) -> List[float]:
    since = _before(day, HISTORY_DAYS)
    return [p["trend"] for d, p in days.items() if since <= d <= day and p["trend"]]


def thin(points: List[Dict[str, Any]], most: int) -> List[Dict[str, Any]]:
    """At most ``most`` points. Each stretch keeps its lowest and highest one, so no peak disappears."""
    if len(points) <= most:
        return points
    if most < 4:
        return [points[0], points[-1]][:most]
    inner, stretches = points[1:-1], (most - 2) // 2
    kept = [points[0]]
    height: Callable[[Dict[str, Any]], float] = lambda p: p["value"] if p["value"] is not None else p["high"]  # noqa: E731
    for n in range(stretches):
        part = inner[n * len(inner) // stretches:(n + 1) * len(inner) // stretches]
        if part:
            kept += sorted({id(p): p for p in (min(part, key=height), max(part, key=height))}.values(), key=lambda p: p["date"])
    return kept + [points[-1]]
