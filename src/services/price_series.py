"""Price history per product, fast to read: ``data/prices/series/<source>/<YYYY-MM>/<shard>.gz``.

Built from the daily files in ``data/prices/raw``; a missing or damaged part is built again from them.
A chart needs one product over many days, a daily file has all products of one day; reading a year from daily files
would mean opening 365 of them. A shard holds 1/32 of the products for one month, one block per day::

    day of month (uint32), number of products n (uint32), n product keys, then n cents per metric (0 = no price)

All numbers are little-endian uint32; keys are sorted. TCGplayer has a price per edition, so its key is
``product * 16 + edition`` with the edition's place in ``EDITIONS``.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import re
import sys
from array import array
from bisect import bisect_left
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from src.core.file_locks import lock_for
from src.services.price_collection import PriceArchive
from src.services.sources import read_json, write_atomic, write_json

logger = logging.getLogger(__name__)

SHARDS = 32
METRICS = {"cardmarket": ("trend", "avg", "low", "avg7", "avg30"), "tcgplayer": ("market", "low")}
EDITIONS = ("Unlimited", "1st Edition", "Limited", "Normal")
OTHER_EDITION = 15
MOST = 0xFFFFFFFF


def tcg_key(product: int, edition: str) -> int:
    return product * 16 + (EDITIONS.index(edition) if edition in EDITIONS else OTHER_EDITION)


@dataclass(frozen=True)
class Day:
    """One product on one day; prices in the source's currency, None when it had none."""

    date: str
    prices: Mapping[str, Optional[float]]


def _numbers(data: bytes) -> array:
    numbers = array("I")
    if numbers.itemsize != 4:  # pragma: no cover - no such platform is supported by Python 3.11 builds in use
        numbers = array("L")
    numbers.frombytes(data)
    if sys.byteorder == "big":  # pragma: no cover
        numbers.byteswap()
    return numbers


def _bytes(numbers: array) -> bytes:
    if sys.byteorder == "big":  # pragma: no cover
        numbers = array(numbers.typecode, numbers)
        numbers.byteswap()
    return numbers.tobytes()


def _blocks(numbers: array, metrics: int) -> Iterator[Tuple[int, int, int]]:
    """(day, start of the keys, number of products) of every block."""
    at = 0
    while at < len(numbers):
        day, count = numbers[at], numbers[at + 1]
        yield day, at + 2, count
        at += 2 + count * (1 + metrics)


class PriceSeries:
    def __init__(self, archive: PriceArchive):
        self.archive = archive

    def _month(self, source: str, month: str) -> str:
        return os.path.join(self.archive.directory, "series", source, month)

    @staticmethod
    def _read(path: str) -> Optional[array]:
        try:
            with gzip.open(path, "rb") as handle:
                return _numbers(handle.read())
        except FileNotFoundError:
            return None
        except (OSError, EOFError, ValueError) as exc:
            logger.error("Price series %s is damaged and will be built again: %s", path, exc)
            try:
                os.remove(os.path.join(os.path.dirname(path), "days.json"))  # the next catch_up repairs it
            except OSError:
                pass
            return None

    # writing -------------------------------------------------------------

    def add(self, document: Mapping[str, Any]) -> None:
        """Put one daily file in, replacing the same day."""
        self._add_month(document["source"], [document])

    def _add_month(self, source: str, documents: Sequence[Mapping[str, Any]]) -> None:
        names, month = METRICS[source], documents[0]["date"][:7]
        fresh: List[Dict[int, List[Tuple[int, int]]]] = []
        for document in documents:
            keys = document["columns"]["product"]
            if source == "tcgplayer":
                keys = [tcg_key(p, e) for p, e in zip(keys, document["columns"]["edition"])]
            by_shard: Dict[int, List[Tuple[int, int]]] = {}
            for row, key in enumerate(keys):
                by_shard.setdefault(key // 16 % SHARDS if source == "tcgplayer" else key % SHARDS, []).append((key, row))
            fresh.append(by_shard)
        folder = self._month(source, month)
        sizes = {d["date"]: self._size(source, d["date"]) for d in documents}
        with lock_for(folder):
            for shard in range(SHARDS):
                blocks: Dict[int, bytes] = {}
                path = os.path.join(folder, f"{shard:02d}.gz")
                old = self._read(path)
                if old is None and os.path.exists(path):
                    os.remove(path)  # damaged: this month comes from the daily files again
                    days = {d: self.archive.read(source, d) for d in self.archive.days(source) if d[:7] == month}
                    days.update({d["date"]: d for d in documents})
                    return self._add_month(source, [days[d] for d in sorted(days) if days[d]])
                if old is not None:
                    for day, start, count in _blocks(old, len(names)):
                        blocks[day] = _bytes(old[start - 2:start + count * (1 + len(names))])
                for document, by_shard in zip(documents, fresh):
                    rows = sorted(by_shard.get(shard, []))
                    block = array("I", [int(document["date"][8:]), len(rows), *(key for key, _ in rows)])
                    for name in names:
                        column = document["columns"].get(name)
                        block.extend(_cents(column[row]) if column else 0 for _, row in rows)
                    blocks[block[0]] = _bytes(block)
                write_atomic(path, gzip.compress(b"".join(blocks[d] for d in sorted(blocks)), 6, mtime=0))
            known = read_json(os.path.join(folder, "days.json")) or {}
            write_json(os.path.join(folder, "days.json"), {**known, **sizes})  # last: a stop before this repeats the day

    def _size(self, source: str, day: str) -> int:
        try:
            return os.path.getsize(self.archive.path(source, day))
        except OSError:
            return 0

    def days(self, source: str) -> Dict[str, int]:
        """Days that are in the series, with the size of the daily file they came from."""
        found: Dict[str, int] = {}
        for month in self._months(source):
            found.update(read_json(os.path.join(self._month(source, month), "days.json")) or {})
        return found

    def catch_up(self) -> int:
        """Put in every daily file that is missing here or was replaced by a later one. Returns how many.

        Days whose daily file is gone stay: once old daily files are thinned out, only the series has them."""
        added = 0
        for source in METRICS:
            known = self.days(source)
            missing = [d for d in self.archive.days(source) if known.get(d) != self._size(source, d)]
            for month in sorted({d[:7] for d in missing}):
                documents = [doc for d in missing if d[:7] == month and (doc := self.archive.read(source, d))]
                if documents:
                    self._add_month(source, documents)
                    added += len(documents)
        return added

    # reading -------------------------------------------------------------

    def _months(self, source: str) -> List[str]:
        try:
            names = os.listdir(os.path.join(self.archive.directory, "series", source))
        except OSError:
            return []
        return sorted(n for n in names if re.fullmatch(r"\d{4}-\d{2}", n))

    def read(self, source: str, key: int, since: Optional[str] = None, until: Optional[str] = None) -> List[Day]:
        """All days of one product, oldest first. Days without this product are left out, never filled in."""
        return self.read_many(source, [key], since, until)[key]

    def read_many(self, source: str, keys: Sequence[int], since: Optional[str] = None,
                  until: Optional[str] = None) -> Dict[int, List[Day]]:
        """Several products, for example all editions; each file is opened once."""
        names = METRICS[source]
        found: Dict[int, List[Day]] = {key: [] for key in keys}
        by_shard: Dict[int, List[int]] = {}
        for key in found:
            by_shard.setdefault(key // 16 % SHARDS if source == "tcgplayer" else key % SHARDS, []).append(key)
        for month in self._months(source):
            if (since and month < since[:7]) or (until and month > until[:7]):
                continue
            for shard, wanted in by_shard.items():
                numbers = self._read(os.path.join(self._month(source, month), f"{shard:02d}.gz"))
                for day, start, count in _blocks(numbers, len(names)) if numbers is not None else ():
                    stamp = f"{month}-{day:02d}"
                    if (since and stamp < since) or (until and stamp > until):
                        continue
                    for key in wanted:
                        at = bisect_left(numbers, key, start, start + count)
                        if at < start + count and numbers[at] == key:
                            values = [numbers[at + count * (n + 1)] for n in range(len(names))]
                            if any(values):
                                found[key].append(Day(stamp, {n: v / 100 if v else None for n, v in zip(names, values)}))
        return found

    def trends_since(self, keys: Sequence[int], since: str) -> Dict[int, List[float]]:
        """Cardmarket trends of many products, each shard opened once."""
        by_shard: Dict[int, List[int]] = {}
        for key in keys:
            by_shard.setdefault(key % SHARDS, []).append(key)
        found: Dict[int, List[float]] = {}
        for month in self._months("cardmarket"):
            if month < since[:7]:
                continue
            for shard, wanted in by_shard.items():
                numbers = self._read(os.path.join(self._month("cardmarket", month), f"{shard:02d}.gz"))
                for day, start, count in _blocks(numbers, len(METRICS["cardmarket"])) if numbers is not None else ():
                    if f"{month}-{day:02d}" < since:
                        continue
                    for key in wanted:
                        at = bisect_left(numbers, key, start, start + count)
                        if at < start + count and numbers[at] == key and numbers[at + count]:
                            found.setdefault(key, []).append(numbers[at + count] / 100)
        return found

    def revision(self) -> str:
        """Changes whenever a day is added."""
        parts = []
        for source in METRICS:
            for month in self._months(source):
                try:
                    parts.append(f"{source}{month}{os.stat(os.path.join(self._month(source, month), 'days.json')).st_mtime_ns:x}")
                except OSError:
                    pass
        return hashlib.sha256("-".join(parts).encode()).hexdigest()[:16]


def _cents(price: Optional[float]) -> int:
    return min(MOST, max(1, round(price * 100))) if price and price > 0 else 0

