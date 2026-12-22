"""The journal file: complete writes, the checksum chain, undo chains, and the repair."""

import errno
import json
import os

import pytest

from src import cli
from src.core.audit import audit
from src.services.ledger import journal as journal_module
from src.services.ledger import repair
from src.services.ledger import service as service_module
from src.services.ledger.journal import JournalError, JournalFault, chain
from src.services.ledger.service import LedgerService, NotFoundError
from tests.ledger_helpers import line, tx, world  # noqa: F401


def buy(ledger, key, **more):
    return ledger.record(tx("buy", line(key, 1, "1.00"), **more))


def rows(path):
    with open(path, "rb") as handle:
        return handle.read().splitlines()


def write(path, lines):
    with open(path, "wb") as handle:
        handle.write(b"".join(row + b"\n" for row in lines))


def reseal(lines):
    """Give edited lines a fitting chain again, as another version of the app would have written them."""
    out, previous = [], ""
    for row in lines:
        data = json.loads(row)
        data.pop("sum")
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        previous = chain(previous, body)
        out.append(body[:-1] + b',"sum":"' + previous.encode() + b'"}')
    return out


# ------------------------------------------------------------------------------ writing


@pytest.mark.parametrize("kept", [0, 1, 300, 5000])
def test_a_write_that_stops_halfway_leaves_the_file_as_it_was(world, monkeypatch, kept):
    """The disk is full after ``kept`` bytes, and has room again right afterwards."""
    buy(world.ledger, "a")
    saved, real, state = open(world.path, "rb").read(), os.write, {"left": kept}

    def short(fd, data):
        if state["left"] is None:
            return real(fd, data)
        if not state["left"]:
            state["left"] = None  # room again
            raise OSError(errno.ENOSPC, "No space left on device")
        done = real(fd, bytes(data[:state["left"]]))
        state["left"] -= done
        return done

    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, "write", short)
        with pytest.raises(JournalError, match="could not be saved"):
            buy(world.ledger, "b", note="n" * 4900)
    assert open(world.path, "rb").read() == saved
    assert len(world.ledger.list()) == 1
    buy(world.ledger, "c")
    assert [lot.item.key for lot in LedgerService(world.path).lots()] == ["a", "c"]


@pytest.mark.parametrize("name", ["open", "makedirs"])
def test_every_file_error_is_a_ledger_error(world, monkeypatch, name):
    buy(world.ledger, "a")
    real = getattr(os, name)

    def refuse(path, *args, **kwargs):
        if str(path).endswith("journal.jsonl") or name == "makedirs":
            raise PermissionError(errno.EACCES, "not allowed")
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module.os, name, refuse)
        with pytest.raises(JournalError):
            buy(world.ledger, "b")
    assert len(world.ledger.list()) == 1


def test_an_unfinished_line_that_cannot_be_set_aside_blocks_the_write(world):
    buy(world.ledger, "a")
    with open(world.path, "ab") as handle:
        handle.write(b'{"v":1,')
    os.mkdir(world.path + ".unfinished")
    saved = open(world.path, "rb").read()
    with pytest.raises(JournalError):
        buy(LedgerService(world.path), "b")
    assert open(world.path, "rb").read() == saved


# ------------------------------------------------------------------------------ the chain


def _remove(lines):
    return lines[:1] + lines[2:]


def _swap(lines):
    return [lines[0], lines[2], lines[1], lines[3]]


def _digit(lines):
    return [lines[0], lines[1].replace(b'"amount":100', b'"amount":900', 1), *lines[2:]]


def _twice(lines):
    return [lines[0], lines[1], lines[1], *lines[2:]]


@pytest.mark.parametrize("change, at", [(_remove, 2), (_swap, 2), (_digit, 2), (_twice, 3)])
def test_removed_moved_changed_and_doubled_lines_are_noticed(world, change, at):
    for key in "abcd":
        buy(world.ledger, key)
    write(world.path, change(rows(world.path)))
    service = LedgerService(world.path)
    with pytest.raises(JournalFault, match=f"line {at} of the ledger is damaged") as caught:
        service.book()
    assert "backup" not in str(caught.value)
    with pytest.raises(JournalFault):
        buy(service, "e")
    token = service_module.allow_incomplete.set(True)
    try:  # what comes before can be read by whoever asks for it knowingly
        assert len(service.lots()) == at - 1
        with pytest.raises(JournalFault):
            buy(service, "e")
    finally:
        service_module.allow_incomplete.reset(token)


@pytest.mark.parametrize("edit", [
    lambda d: d.update(v=2), lambda d: d.update(colour="red"),
    lambda d: d["changes"][0]["value"].update(newfield=1)])
def test_a_newer_version_is_named_as_such(world, edit):
    buy(world.ledger, "a")
    data = json.loads(rows(world.path)[0])
    edit(data)
    write(world.path, reseal([json.dumps(data).encode()]))
    service = LedgerService(world.path)
    with pytest.raises(JournalFault, match="newer version") as caught:
        service.book()
    assert caught.value.fault.kind == "newer" and "update the app" in str(caught.value)
    assert service.fault().kind == "newer"
    with pytest.raises(JournalFault):
        buy(service, "b")


def test_a_newer_version_with_another_checksum_rule_is_not_called_damaged(world):
    buy(world.ledger, "a")
    write(world.path, [rows(world.path)[0].replace(b'"v":1', b'"v":2')])
    with pytest.raises(JournalFault, match="newer version"):
        LedgerService(world.path).book()
    assert repair.propose(world.path).state == "newer"


# ------------------------------------------------------------------------------ undo of undo


@pytest.mark.parametrize("length", [1, 2, 3, 4, 5])
def test_an_undo_chain_and_its_flags_always_agree_with_the_records(world, length):
    first = world.ledger.record(tx("buy", line("a", 1, "1.00")), request_id="K")
    last = first.operation_id
    for _ in range(length):
        last = world.ledger.undo(last).operation_id
    there = length % 2 == 0
    for ledger in (world.ledger, LedgerService(world.path)):
        flags = {op["id"]: op["undone"] for op in ledger.operations()}
        assert flags[first.operation_id] is not there
        assert len(ledger.list()) == (1 if there else 0)
    again = world.ledger.record(tx("buy", line("a", 1, "1.00")), request_id="K")
    assert again.replayed is there and len(world.ledger.list()) == 1
    world.ledger.undo()
    assert world.ledger.list() == []
    with pytest.raises(NotFoundError):
        world.ledger.undo()


# ------------------------------------------------------------------------------ repair


@pytest.mark.parametrize("change", [_remove, _swap, _digit, _twice, lambda l: [l[0], l[1][:40], *l[2:]]])
def test_the_history_brings_back_exactly_what_was_written(world, change):
    for key in "abcd":
        buy(world.ledger, key)
    good = open(world.path, "rb").read()
    write(world.path, change(rows(world.path)))
    broken = open(world.path, "rb").read()

    found = repair.propose(world.path)
    assert found.state == "damaged" and found.can_save and found.balance["acquired"] == 400
    assert open(world.path, "rb").read() == broken, "a proposal changes nothing"
    if change is not _twice and change is not _swap:
        assert [(c.seq, c.status) for c in found.changed] == [(2, "restored")] and not found.lost
    kept = repair.save(world.ledger.journal, found.token, accept_lost=bool(found.lost))
    assert open(world.path, "rb").read() == good
    assert open(kept, "rb").read() == broken
    assert len(world.ledger.list()) == 4
    buy(world.ledger, "e")
    assert audit.query(entity_type="ledger")["items"][1]["action"] == "repair"


def test_big_operations_come_back_too(world):
    world.ledger.record(tx("buy", *[line(f"k{n}", 1, "0.10") for n in range(300)]))
    world.ledger.run("many", lambda d: [d.put("note", str(n), {"n": n}) for n in range(60)] and {})
    buy(world.ledger, "z")
    good = open(world.path, "rb").read()
    write(world.path, [b"\0\0", b"garbage", rows(world.path)[2]])
    found = repair.propose(world.path)
    assert [c.status for c in found.changed] == ["restored", "restored"]
    repair.save(world.ledger.journal, found.token)
    assert open(world.path, "rb").read() == good


def test_what_the_history_does_not_have_is_lost_only_with_the_owners_yes(world, tmp_path):
    for key in "abcd":
        buy(world.ledger, key)
    audit.set_directory(str(tmp_path / "other history"))
    lines = rows(world.path)
    write(world.path, [lines[0], b"{broken", *lines[2:]])
    found = repair.propose(world.path)
    assert [(c.seq, c.status) for c in found.changed] == [(2, "lost"), (3, "unproven")]
    with pytest.raises(repair.RepairRefused, match="accepted"):
        repair.save(world.ledger.journal, found.token)
    repair.save(world.ledger.journal, found.token, accept_lost=True)
    assert [lot.item.key for lot in world.ledger.lots()] == ["a", "c", "d"]
    assert [op["name"] for op in world.ledger.operations()][2] == repair.LOST
    buy(world.ledger, "e")
    assert repair.propose(world.path).state == "ok"


def test_a_changed_amount_the_history_does_not_know_is_shown_not_hidden(world, tmp_path):
    for key in "abc":
        buy(world.ledger, key)
    audit.set_directory(str(tmp_path / "other history"))
    write(world.path, _digit(rows(world.path)))
    found = repair.propose(world.path)
    assert [(c.seq, c.status) for c in found.changed][0] == (2, "unproven") and "amounts" in found.changed[0].note
    assert found.balance["acquired"] == 1100 and found.lost


def test_cutting_keeps_only_what_comes_before(world):
    for key in "abcd":
        buy(world.ledger, key)
    write(world.path, _digit(rows(world.path)))
    found = repair.propose(world.path, "cut")
    assert [c.status for c in found.changed] == ["removed"] * 3 and found.kept == 1
    repair.save(world.ledger.journal, found.token, "cut", accept_lost=True)
    assert [lot.item.key for lot in world.ledger.lots()] == ["a"]


def test_a_repair_that_does_not_add_up_or_is_outdated_is_not_saved(world, tmp_path):
    bought = buy(world.ledger, "a").result["id"]
    world.ledger.record(tx("sell", line("a", 1, "2.00", sources=[{"lot": f"{bought}:1", "quantity": 1}])))
    audit.set_directory(str(tmp_path / "other history"))
    write(world.path, [b"{broken", rows(world.path)[1]])
    found = repair.propose(world.path)
    assert found.problems and not found.can_save
    with pytest.raises(repair.RepairRefused, match="add up"):
        repair.save(world.ledger.journal, found.token, accept_lost=True)
    with pytest.raises(repair.RepairRefused, match="changed since"):
        repair.save(world.ledger.journal, "another", accept_lost=True)


def test_entries_missing_at_the_end_are_named_and_added_only_on_request(world):
    for key in "abc":
        buy(world.ledger, key)
    good = open(world.path, "rb").read()
    write(world.path, rows(world.path)[:1])
    found = repair.propose(world.path)
    assert (found.state, len(found.changed), [c.seq for c in found.later]) == ("ok", 0, [2, 3])
    found = repair.propose(world.path, include_later=True)
    repair.save(world.ledger.journal, found.token, include_later=True)
    assert open(world.path, "rb").read() == good


def test_the_command_line_shows_first_and_saves_with_yes(world, tmp_path, capsys):
    for key in "abc":
        buy(world.ledger, key)
    here = ["--data-dir", str(tmp_path)]
    assert cli.main(["ledger", "check", *here]) == 0
    write(world.path, _remove(rows(world.path)))
    assert cli.main(["ledger", "check", *here]) == 1
    capsys.readouterr()
    assert cli.main(["ledger", "repair", *here]) == 0
    assert json.loads(capsys.readouterr().out)["changed"][0]["status"] == "restored"
    assert len(rows(world.path)) == 2
    assert cli.main(["ledger", "repair", "--yes", *here]) == 0
    assert len(rows(world.path)) == 3 and cli.main(["ledger", "check", *here]) == 0
