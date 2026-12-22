"""The owner's last choices (``data/preferences.json``), the same in every browser.

Which collection is open is the exception: every browser keeps its own. The one stored here is where a browser starts
that has none yet, and what an assistant or an old client means that names none."""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any, Dict, List, NamedTuple, Optional

from src.core import live
from src.core import persistence as persistence_module
from src.core.file_locks import lock_for
from src.core.persistence import collection_order, collections_in, persistence

logger = logging.getLogger(__name__)
MOST_CHOICES = 200
MOST_FORMER = 20
MOST_MOVES = 500
MOVES = "collection_moves"
OLDER = "older_pages"  # marks that the choices of the pages before the web app were taken over


def preferences_path() -> str:
    return os.path.join(persistence_module.DATA_DIR, "preferences.json")


def _files() -> List[str]:
    return collections_in(os.path.join(persistence_module.DATA_DIR, "collections"))


def _stored() -> Optional[Dict[str, Any]]:
    """None: there is a file, but it cannot be read."""
    try:
        with open(preferences_path(), encoding="utf-8") as file:
            stored = json.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        logger.warning("The last choices could not be read: %s", error)
        return None
    return stored if isinstance(stored, dict) else None


def load_preferences() -> Dict[str, Any]:
    """What is stored; empty if nothing is, or if the file cannot be read. Losing a last choice is no failure."""
    return _stored() or {}


def _to_change() -> Dict[str, Any]:
    """For whoever writes the file. If it is damaged, nobody knows any more whether the older choices were taken over; they
    are not taken again."""
    stored = _stored()
    return {OLDER: True} if stored is None else stored


def open_collection(stored: Dict[str, Any], files: List[str]) -> Optional[str]:
    """The one chosen last; if it is gone the last one that was open before it. If nothing says it, only a single one is
    taken. Never the first of several: another one could come before it tomorrow."""
    return next((name for name in (stored.get("collection"), *_former(stored)) if name in files), files[0] if len(files) == 1 else None)


def _former(stored: Dict[str, Any]) -> List[str]:
    former = stored.get("former_collections")
    return [name for name in former if isinstance(name, str)] if isinstance(former, list) else []


class Target(NamedTuple):
    """Where new cards go. Neither: there is no collection, or there are several and nobody ever chose one."""

    collection: Optional[str]
    gone: Optional[str] = None  # they were to go there, and it is not there any more: a person has to choose


def where_cards_go(chosen: Optional[str] = None, files: Optional[List[str]] = None) -> Target:
    """The only answer to it, for scans, opened products, questions and imports: ``chosen`` for them, otherwise the open
    collection. ``files``: the collections that there are."""
    files = _files() if files is None else files
    if chosen:
        return Target(chosen) if chosen in files else Target(None, chosen)
    stored = load_preferences()
    was = stored.get("collection")
    gone = was if was and was not in files else stored.get("replaced_collection")
    return Target(None, gone) if gone and files else Target(open_collection(stored, files))


def merge_undone(merged: str, _sources: List[str], undone: bool) -> None:
    """Going back to the collection before a merge is what its Undo is for: nobody has to be asked."""
    with lock_for(preferences_path()):
        stored = load_preferences()
        if undone and stored.get("replaced_collection") == merged:
            _store({**stored, "replaced_collection": None})


def moves(stored: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What became of collections, numbered. A browser follows what happened since it asked last, also if it was closed
    meanwhile and there is another collection with the old name now. ``list``: another data folder counts anew."""
    kept = (load_preferences() if stored is None else stored).get(MOVES)
    if isinstance(kept, dict) and isinstance(kept.get("last"), int) and isinstance(kept.get("moves"), list) and isinstance(kept.get("list"), str):
        return kept
    return {"list": "", "last": 0, "moves": []}


def _moved(stored: Dict[str, Any], kind: str, file: str, to: Optional[str] = None) -> Dict[str, Any]:
    kept = moves(stored)
    move = {"number": kept["last"] + 1, "kind": kind, "file": file, "to": to}
    return {**stored, MOVES: {"list": kept["list"] or uuid.uuid4().hex, "last": move["number"], "moves": [*kept["moves"], move][-MOST_MOVES:]}}


def collection_renamed(old: str, new: str) -> None:
    """A collection stays open, or stays the one that was open before, under its new file name."""
    if old == new:
        return
    with lock_for(preferences_path()):
        stored = _to_change()
        now = {"collection": new if stored.get("collection") == old else stored.get("collection"),
               "former_collections": [new if name == old else name for name in _former(stored)]}
        _store(_moved({**stored, **now}, "renamed", old, new))


def collection_deleted(gone: str, _change: Any = None, into: Optional[str] = None) -> None:
    """If it was the open one, the one before it is open now. ``replaced_collection`` stays until somebody chooses a
    collection: whatever new cards went to without anybody naming a collection has to ask. ``into``: its copies live on
    in this merged one, which is open instead of it."""
    with lock_for(preferences_path()):
        stored, files = _to_change(), _files()
        into = into if into in files else None
        if open_collection(stored, sorted({*files, gone}, key=collection_order)) == gone:
            now = into or open_collection({**stored, "collection": None}, files)
            stored = {**stored, "collection": now, "former_collections": [name for name in _former(stored) if name != now], "replaced_collection": None if into else gone}
        _store(_moved(stored, "merged" if into else "deleted", gone, into))


def collection_back(was: str, now: str, _deleted_by: str) -> None:
    """It is open again, if nobody has chosen another one since."""
    with lock_for(preferences_path()):
        stored = _to_change()
        if stored.get("replaced_collection") == was:
            stored = {**stored, "collection": now, "replaced_collection": None}
        _store(_moved(stored, "back", was, now))


def add_older(found: Dict[str, Any]) -> bool:
    """Take over the choices of the older pages, once. What was chosen here stays, also a choice that was forgotten.

    A file that cannot be read stays too: it held choices, and the older ones must not come back in their place.
    """
    with lock_for(preferences_path()):
        stored = _stored()
        if stored is None or stored.get(OLDER):
            return False
        for name, value in found.items():
            if isinstance(value, dict):
                chosen = stored.get(name)
                stored[name] = {**value, **(chosen if isinstance(chosen, dict) else {})}
            else:
                stored.setdefault(name, value)
        stored[OLDER] = True
        _store(stored)
    return True


def update_preferences(changes: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``changes`` one level deep and store the result. ``None`` forgets a choice."""
    with lock_for(preferences_path()):
        stored = _to_change()
        if changes.get("collection"):
            was = open_collection(stored, _files())
            former = [name for name in dict.fromkeys([was, *_former(stored)]) if name and name != changes["collection"]]
            changes = {**changes, "former_collections": former[:MOST_FORMER], "replaced_collection": None}
        for name, value in changes.items():
            if isinstance(value, dict) and isinstance(stored.get(name), dict):
                stored[name] = {**stored[name], **value}
            else:
                stored[name] = value
        if isinstance(stored.get("choices"), dict):  # these names come and go with the pages
            stored["choices"] = dict([(name, value) for name, value in stored["choices"].items() if value is not None][-MOST_CHOICES:])
        _store(stored)
    return stored


def _store(stored: Dict[str, Any]) -> None:
    before = load_preferences()
    persistence._atomic_write_text(preferences_path(), lambda file: json.dump(stored, file, indent=2, ensure_ascii=False))
    if any(before.get(name) != stored.get(name) for name in ("collection", "replaced_collection")):
        live.publish("changes", "changed", {"areas": ["scan"]})  # new cards may go somewhere else now, see where_cards_go()


persistence.rename_listeners.append(collection_renamed)
persistence.delete_listeners.append(collection_deleted)
persistence.back_listeners.append(collection_back)
persistence.merge_listeners.append(merge_undone)
