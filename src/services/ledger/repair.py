"""The way out of a damaged ledger. Shows what it would do; saves only what was shown.

Every operation is also in the history (``data/audit``), with the checksum of its journal
line. A damaged or missing line is rebuilt from there, and the checksum proves that it is
exactly the line that was written. What the history does not have either is lost: its
place is kept by an empty entry, the entries after it stay (each holds complete values),
and the owner decides, seeing which entries are affected. The damaged file is never
deleted, only moved aside.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple

from pydantic import ValidationError

from src.core.audit import AuditLog, audit
from src.services.ledger.book import LedgerError, build_book
from src.services.ledger.journal import (
    Journal, JournalError, Operation, _LineProblem, _write_all, claimed_sum, read_line,
)
from src.services.ledger.model import Pull, Transaction

Mode = Literal["restore", "cut"]
LOST = "lost entry"


@dataclass
class RepairLine:
    """An entry that is not simply kept."""

    seq: int
    status: Literal["restored", "lost", "unproven", "removed"]
    summary: str
    at: str = ""
    note: str = ""


@dataclass
class Proposal:
    state: Literal["ok", "damaged", "newer"]
    mode: Mode
    reason: str = ""
    line: Optional[int] = None
    kept: int = 0
    changed: List[RepairLine] = field(default_factory=list)
    later: List[RepairLine] = field(default_factory=list)  # in the history, but not at the end of this file
    problems: List[str] = field(default_factory=list)  # why the result would not add up
    balance: Dict[str, int] = field(default_factory=dict)
    data: bytes = b""

    @property
    def token(self) -> str:
        return hashlib.sha256(self.data).hexdigest()[:20]

    @property
    def lost(self) -> int:
        return sum(1 for line in self.changed if line.status in ("lost", "unproven", "removed"))

    @property
    def can_save(self) -> bool:
        return self.state == "damaged" and not self.problems


def history_details(op: Operation) -> Dict[str, Any]:
    """What the history needs besides before and after to rebuild the journal line exactly."""
    return {"seq": op.seq, "sum": op.sum, "op": op.id, "at": op.at, "name": op.name, "summary": op.summary, "actor": op.actor,
            "request_id": op.request_id, "fingerprint": op.fingerprint, "undoes": op.undoes, "result": op.result,
            "keys": [list(key) for key in op.changes]}


class _History:
    """Operations found in the history, by number."""

    def __init__(self, log: AuditLog) -> None:
        self.log = log
        self.by_seq: Dict[int, List[Dict[str, Any]]] = {}
        for entry in log.iter_entries():
            details = (entry.get("metadata") or {}).get("ledger")
            if isinstance(details, dict) and isinstance(details.get("seq"), int):
                self.by_seq.setdefault(details["seq"], []).append(entry)

    def find(self, seq: int, previous: Optional[str]) -> Optional[Operation]:
        """The operation with this number that continues the chain, proven by its checksum.
        ``previous`` None: the chain is broken; the only entry with this number, unproven."""
        entries = self.by_seq.get(seq, [])
        if previous is None and len(entries) != 1:
            return None
        for entry in entries:
            details, after = entry["metadata"]["ledger"], entry.get("after") or {}
            try:
                if "keys" not in details:
                    blob = self.log.load_blob(entry)
                    details, after = blob["operation"], blob["after"]
                op = Operation(id=details["op"], seq=seq, at=details["at"], name=details["name"], summary=details["summary"],
                               changes={(k, i): after.get(f"{k}/{i}") for k, i in details["keys"]}, result=details["result"],
                               request_id=details["request_id"], fingerprint=details["fingerprint"],
                               undoes=details["undoes"], actor=details["actor"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if previous is None:
                op.sum = details["sum"]
                return op
            op.seal(previous)
            if op.sum == details["sum"]:
                return op
        return None


def _lost(seq: int) -> Operation:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return Operation(id=f"op-lost-{seq}", seq=seq, at=now, name=LOST, summary="This entry could not be restored", changes={})


def propose(path: str, mode: Mode = "restore", log: AuditLog = audit, include_later: bool = False) -> Proposal:
    """What a repair would do. ``cut`` keeps only what comes before the first damaged line."""
    journal = Journal(path)
    journal.refresh()
    fault = journal.fault
    out = Proposal("ok" if fault is None else "damaged" if fault.kind == "damaged" else "newer", mode)
    if fault is not None:
        out.reason, out.line = fault.reason, fault.line
        if fault.kind == "newer":
            return out
    try:
        with open(path, "rb") as handle:
            raw_lines = [raw for raw in handle.read().split(b"\n") if raw.strip()]
    except FileNotFoundError:
        raw_lines = []
    good = len(journal.operations)
    lines: List[bytes] = raw_lines[:good]
    ops: List[Operation] = list(journal.operations)
    history = _History(log)
    rest = raw_lines[good:] if fault is not None else []

    for raw in rest:
        try:
            read_line(raw, None)
        except _LineProblem as exc:
            if exc.kind == "newer" and claimed_sum(raw):
                out.state, out.reason = "newer", str(exc)
                return out

    if mode == "cut":
        for raw in rest:
            try:
                op = read_line(raw, None)
                out.changed.append(RepairLine(op.seq, "removed", op.summary or op.name, op.at))
            except _LineProblem:
                out.changed.append(RepairLine(0, "removed", "unreadable line"))
        rest = []

    def add(op: Operation) -> None:
        lines.append(op.seal(ops[-1].sum if ops else ""))
        ops.append(op)

    exact = True  # false once an entry was lost: later lines get new checksums
    known: Optional[str] = ops[-1].sum if ops else ""  # checksum of the original line before; None: not known
    position = 0
    while position < len(rest):
        raw, seq = rest[position], len(ops) + 1
        op, proven = _read(raw, known)
        if proven and op.seq == seq:
            if exact:
                lines.append(raw)
                ops.append(op)
            else:
                add(op)
            known, position = op.sum, position + 1
            continue
        found = history.find(seq, known)
        if found is not None:
            certain = known is not None
            exact = exact and certain
            out.changed.append(RepairLine(seq, "restored" if certain else "unproven", found.summary or found.name, found.at,
                                          "rebuilt from the history" if certain else
                                          "taken from the history; not provable, because the entry before it is lost"))
            known = found.sum
            add(found)  # sealed again: the same checksum, unless an entry before it was lost
            if op is None or op.seq <= seq:  # this line is the damaged one; otherwise it comes later
                position += 1
            continue
        if op is not None and op.seq < seq:
            exact = False
            out.changed.append(RepairLine(op.seq, "removed", op.summary or op.name, op.at, "this entry is there twice"))
            position += 1
            continue
        exact = False
        if op is not None and op.seq == seq:
            why = "the entry before it is lost, so it cannot be checked" if known is None else \
                "it was changed after it was written; compare its amounts"
            out.changed.append(RepairLine(seq, "unproven", op.summary or op.name, op.at, why))
            known, position = claimed_sum(raw), position + 1
            add(op)
            continue
        if op is None:
            known, position = claimed_sum(raw), position + 1
            note = "unreadable, and not in the history"
        else:
            known = None
            note = "a line is missing here, and it is not in the history"
        out.changed.append(RepairLine(seq, "lost", LOST, note=note))
        add(_lost(seq))

    # Entries the history has after the end of this file. A restored backup looks the same, so only say it.
    if mode == "restore":
        seq, previous = len(ops) + 1, known
        while exact and previous is not None:
            found = history.find(seq, previous)
            if found is None:
                break
            line = RepairLine(seq, "restored", found.summary or found.name, found.at, "known to the history, missing at the end")
            previous = found.sum
            if include_later:
                out.changed.append(line)
                add(found)
                if out.state == "ok":
                    out.state, out.reason = "damaged", "entries are missing at the end"
            else:
                out.later.append(line)
            seq += 1

    out.kept = len(ops) - sum(1 for line in out.changed if line.status != "removed")
    out.data = b"".join(line + b"\n" for line in lines)
    out.problems, out.balance = _check(ops)
    return out


def _read(raw: bytes, previous: Optional[str]) -> Tuple[Optional[Operation], bool]:
    """(the entry if it is readable at all, whether its checksum fits)."""
    if previous is not None:
        try:
            return read_line(raw, previous), True
        except _LineProblem:
            pass
    try:
        return read_line(raw, None), False
    except _LineProblem:
        return None, False


def _check(ops: Iterable[Operation]) -> Any:
    records: Dict[Any, Any] = {}
    for op in ops:
        for key, value in op.changes.items():
            if value is None:
                records.pop(key, None)
            else:
                records[key] = value
    try:
        book = build_book({i: Transaction(**v) for (k, i), v in records.items() if k == "tx"},
                          {i: Pull(**v) for (k, i), v in records.items() if k == "pull"})
        return [], book.balance()
    except LedgerError as exc:
        return exc.problems, {}
    except ValidationError as exc:
        return [f"a record has unexpected details: {exc.error_count()} problems"], {}


def save(journal: Journal, token: str, mode: Mode = "restore", *, accept_lost: bool = False, include_later: bool = False,
         log: AuditLog = audit) -> str:
    """Write exactly the proposal with this ``token``. Returns where the damaged file was kept."""
    with journal.exclusive():
        proposal = propose(journal.path, mode, log, include_later)
        if proposal.state != "damaged":
            raise RepairRefused("the ledger needs no repair" if proposal.state == "ok" else
                                "the ledger was written by a newer version; update the app instead")
        if proposal.token != token:
            raise RepairRefused("the ledger changed since this proposal; look at it again")
        if proposal.problems:
            raise RepairRefused("the result would not add up: " + "; ".join(proposal.problems))
        if proposal.lost and not accept_lost:
            raise RepairRefused(f"{proposal.lost} entries cannot be proven or are lost; this has to be accepted")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        kept = f"{journal.path}.damaged-{stamp}"
        fresh = f"{journal.path}.repaired"
        try:
            with open(journal.path, "rb") as handle:
                _write_file(kept, handle.read())
            _write_file(fresh, proposal.data)
            os.replace(fresh, journal.path)
        except OSError as exc:
            raise JournalError(f"the repair could not be saved: {exc}") from exc
        log.record("ledger", "journal", "repair", summary=f"Repaired the ledger from line {proposal.line or 'the end'}",
                   metadata={"mode": mode, "kept_as": os.path.basename(kept), "entries": proposal.kept,
                             "changed": [f"{c.seq}: {c.status}" for c in proposal.changed][:200]})
    return kept


class RepairRefused(ValueError):
    pass


def _write_file(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o644)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
