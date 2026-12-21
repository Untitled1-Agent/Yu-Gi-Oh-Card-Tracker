"""Append-only journal behind the ledger: ``data/ledger/journal.jsonl``.

One JSON object per line is one operation. It lists the records it changed with their
complete new value (``null``: removed), so the current state is the journal read from top
to bottom, nothing is ever rewritten, and undoing an operation is a new operation that
puts the previous values back. A line is written with one call and flushed to disk; an
operation is either in the journal completely or not at all.

A damaged line stops the ledger with an error instead of being skipped, because the
figures after it could not be trusted. Only an unfinished last line (a crash while
writing, never reported as saved) is dropped, and kept next to the journal.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.core.file_locks import lock_for

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
Key = Tuple[str, str]  # (kind of record, id)


class JournalError(RuntimeError):
    """The journal cannot be read or written."""


@dataclass
class Operation:
    id: str
    seq: int
    at: str
    name: str
    summary: str
    changes: Dict[Key, Optional[Dict[str, Any]]]
    before: Dict[Key, Optional[Dict[str, Any]]] = field(default_factory=dict)  # derived, not stored
    result: Dict[str, Any] = field(default_factory=dict)
    request_id: Optional[str] = None
    fingerprint: Optional[str] = None
    undoes: Optional[str] = None
    actor: str = ""

    def to_json(self) -> str:
        return json.dumps({
            "v": SCHEMA_VERSION, "op": self.id, "seq": self.seq, "at": self.at, "name": self.name,
            "summary": self.summary, "actor": self.actor, "request_id": self.request_id,
            "fingerprint": self.fingerprint, "undoes": self.undoes, "result": self.result,
            "changes": [{"kind": k, "id": i, "value": v} for (k, i), v in self.changes.items()],
        }, ensure_ascii=False, separators=(",", ":"))


class Journal:
    def __init__(self, path: str) -> None:
        self.path = path
        self._reset()

    def _reset(self) -> None:
        self.records: Dict[Key, Dict[str, Any]] = {}
        self.operations: List[Operation] = []
        self.by_id: Dict[str, Operation] = {}
        self.undone: set = set()
        self.by_request: Dict[str, Operation] = {}
        self._signature: Optional[Tuple[int, int, int]] = None
        self._good_size = 0

    @property
    def lock(self):
        return lock_for(self.path)

    def _file_signature(self) -> Optional[Tuple[int, int, int]]:
        try:
            info = os.stat(self.path)
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size, info.st_mtime_ns

    def refresh(self) -> bool:
        """Read the file again if it is not the one in memory (first use, restored backup)."""
        signature = self._file_signature()
        if signature == self._signature and (signature is not None or not self.operations):
            return False
        self._reset()
        if signature is None:
            return True
        with open(self.path, "rb") as handle:
            data = handle.read()
        offset = 0
        for number, raw in enumerate(data.split(b"\n"), start=1):
            end = offset + len(raw) + 1
            complete = end <= len(data)
            if raw.strip():
                try:
                    self._apply(self._parse(json.loads(raw)))
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    if not complete:
                        logger.warning("Ledger journal: ignoring an unfinished last line (%d bytes)", len(raw))
                        break
                    self._reset()
                    raise JournalError(f"{self.path}, line {number} is damaged ({exc}); "
                                       "restore it from a backup") from exc
            offset = min(end, len(data))
        self._good_size = offset
        self._signature = signature
        return True

    @staticmethod
    def _parse(raw: Dict[str, Any]) -> Operation:
        if raw["v"] != SCHEMA_VERSION:
            raise ValueError(f"unsupported version {raw['v']}")
        return Operation(
            id=raw["op"], seq=raw["seq"], at=raw["at"], name=raw["name"], summary=raw.get("summary", ""),
            changes={(c["kind"], c["id"]): c["value"] for c in raw["changes"]}, result=raw.get("result") or {},
            request_id=raw.get("request_id"), fingerprint=raw.get("fingerprint"), undoes=raw.get("undoes"),
            actor=raw.get("actor", ""))

    def _apply(self, op: Operation) -> None:
        for key, value in op.changes.items():
            op.before[key] = self.records.get(key)
            if value is None:
                self.records.pop(key, None)
            else:
                self.records[key] = value
        self.operations.append(op)
        self.by_id[op.id] = op
        if op.request_id:
            self.by_request[op.request_id] = op
        if op.undoes:
            self.undone.add(op.undoes)
            target = self.by_id.get(op.undoes)
            if target is not None and target.undoes:  # undoing an undo brings the original back
                self.undone.discard(target.undoes)

    @property
    def next_seq(self) -> int:
        return self.operations[-1].seq + 1 if self.operations else 1

    def append(self, op: Operation) -> None:
        """Write ``op`` durably, then apply it. The caller holds :attr:`lock` and has refreshed."""
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        data = op.to_json().encode("utf-8") + b"\n"
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(fd, "r+b") as handle:
            handle.seek(self._good_size)
            unfinished = handle.read()
            if unfinished:
                with open(self.path + ".unfinished", "ab") as keep:
                    keep.write(unfinished + b"\n")
                handle.truncate(self._good_size)
            if self._good_size:
                handle.seek(self._good_size - 1)
                if handle.read(1) != b"\n":
                    data = b"\n" + data
            handle.seek(self._good_size)
            try:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            except OSError as exc:
                self._signature = (-1, -1, -1)  # read the file again before trusting memory
                try:
                    os.ftruncate(handle.fileno(), self._good_size)
                except OSError:  # pragma: no cover - an unfinished line is dropped on the next read
                    logger.error("Ledger journal: could not remove an unfinished line")
                raise JournalError(f"the ledger could not be saved: {exc}") from exc
        self._apply(op)
        self._good_size += len(data)
        self._signature = self._file_signature()
