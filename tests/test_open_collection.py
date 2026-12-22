"""Which collection is open when the open one is gone, and that no change goes into another one."""

import pytest

from src.api import common
from src.core import persistence as persistence_module
from src.core.persistence import PersistenceManager
from src.services import preferences, scanning
from tests.scan_helpers import Scanner
from tests.web_helpers import WEB, server  # noqa: F401


@pytest.fixture
def web(server, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(persistence_module, "DATA_DIR", str(tmp_path / "data"))
    files = PersistenceManager(data_dir=str(tmp_path / "data" / "collections"))
    files.rename_listeners.append(preferences.collection_renamed)
    files.delete_listeners.append(preferences.collection_deleted)
    files.back_listeners.append(preferences.collection_back)
    files.merge_listeners.append(preferences.merge_undone)
    scan = Scanner(tmp_path / "scan").session
    monkeypatch.setattr(scanning, "scan_session", scan)
    files.rename_listeners.append(scanning._collection_renamed)
    files.merge_listeners.append(scanning._merged)
    monkeypatch.setattr(common, "persistence", files)
    client = server.browser()

    def ask(method, path, body=None, status=200):
        answer = client.request(method, "/api/v1" + path, json=body, headers=WEB)
        assert answer.status_code == status, answer.text
        return answer.json() if answer.content else None

    for name in ("beta", "Alpha", "Gamma"):
        ask("POST", "/collections", {"name": name}, 201)
    return ask


def choose(web, name):
    web("PATCH", "/preferences", {"collection": f"{name}.json"})


def opened(web):
    now = web("GET", "/preferences")
    return now["collection"], now["replaced_collection"]


def merge(web, first, second):
    return web("POST", "/collections/merge", {"first": f"{first}.json", "second": f"{second}.json", "name": "All", "same_storage": "rename", "same_copies": "average"}, 201)


def target(web):
    now = web("GET", "/scan/session")["target"]
    return now["collection"], now["gone"]


def test_collections_come_by_name_whatever_the_disk_says(web):
    assert web("GET", "/collections")["collections"] == ["Alpha.json", "beta.json", "Gamma.json"]


def test_the_one_that_was_open_before_opens_again(web):
    for name in ("Gamma", "beta", "Alpha", "beta"):
        choose(web, name)
    web("DELETE", "/collections/beta.json")
    assert opened(web) == ("Alpha.json", "beta.json")
    web("DELETE", "/collections/Alpha.json")
    assert opened(web) == ("Gamma.json", "Alpha.json")
    choose(web, "Gamma")
    assert opened(web) == ("Gamma.json", None)  # now somebody chose it
    web("DELETE", "/collections/Gamma.json")
    assert opened(web) == (None, "Gamma.json")


def test_without_one_before_none_of_several_is_taken(web):
    choose(web, "Alpha")
    web("DELETE", "/collections/Alpha.json")
    assert opened(web) == (None, "Alpha.json")
    assert target(web) == (None, "Alpha.json")


def test_nothing_stored_the_only_collection_is_taken_and_none_of_several(web):
    assert target(web) == (None, None)
    web("POST", "/collections/Gamma.json/rename", {"new_name": "Aaa"})
    assert target(web) == (None, None), "another first one by name changes nothing"
    web("DELETE", "/collections/Aaa.json")
    web("DELETE", "/collections/beta.json")
    assert target(web) == ("Alpha.json", None)


def test_a_damaged_file_is_as_if_nothing_was_stored(web):
    choose(web, "Gamma")
    with open(preferences.preferences_path(), "w", encoding="utf-8") as file:
        file.write("{")
    assert target(web) == (None, None)


def test_deleting_another_one_changes_nothing(web):
    choose(web, "beta")
    web("DELETE", "/collections/Alpha.json")
    assert opened(web) == ("beta.json", None)


def test_a_new_name_is_followed_also_by_the_one_before(web):
    choose(web, "beta")
    choose(web, "Gamma")
    web("POST", "/collections/beta.json/rename", {"new_name": "Delta"})
    web("DELETE", "/collections/Gamma.json")
    assert opened(web) == ("Delta.json", "Gamma.json")


def test_undo_of_a_merge_goes_back_to_the_one_before_it(web):
    choose(web, "beta")
    made = merge(web, "Gamma", "Alpha")
    choose(web, "All")
    web("POST", f"/collections/merges/{made['merge_id']}/undo")
    assert opened(web) == ("beta.json", None), "that is what was asked for, so new cards ask nothing"


def test_new_cards_go_to_the_open_collection_until_one_is_chosen_for_them(web):
    choose(web, "beta")
    assert target(web) == ("beta.json", None)
    web("PATCH", "/scan/session", {"collection": "Gamma.json"})
    choose(web, "Alpha")
    assert target(web) == ("Gamma.json", None)


def test_new_cards_stay_with_the_collection_that_was_open_where_scanning_began(web):
    choose(web, "beta")
    web("PATCH", "/scan/session", {"open_collection": "Gamma.json"})  # the device that scans has another one open
    assert target(web) == ("Gamma.json", None)
    choose(web, "Alpha")  # a second device looks at another one, and opens its scan page
    web("PATCH", "/scan/session", {"open_collection": "Alpha.json"})
    assert target(web) == ("Gamma.json", None)
    web("PATCH", "/scan/session", {"collection": "beta.json"})
    assert target(web) == ("beta.json", None)


def test_scanning_that_begins_with_a_deleted_collection_asks(web):
    choose(web, "beta")
    web("PATCH", "/scan/session", {"open_collection": "Lost.json"})  # deleted while this device was away
    assert target(web) == (None, "Lost.json")


def since(web, last):
    now = web("GET", "/collections")["moves"]
    return [(one["kind"], one["file"], one["to"]) for one in now["moves"] if one["number"] > last]


def test_what_became_of_collections_is_numbered_for_devices_that_were_closed(web):
    last = web("GET", "/collections")["moves"]["last"]
    web("POST", "/collections/Alpha.json/rename", {"new_name": "Delta"})
    web("POST", "/collections/Delta.json/rename", {"new_name": "Echo"})
    web("POST", "/collections", {"name": "Alpha"}, 201)
    made = merge(web, "beta", "Gamma")
    gone = web("DELETE", "/collections/beta.json")
    web("POST", f"/collections/deleted/{gone['deleted_id']}/restore")
    web("POST", f"/collections/merges/{made['merge_id']}/undo")
    assert since(web, last) == [("renamed", "Alpha.json", "Delta.json"), ("renamed", "Delta.json", "Echo.json"), ("merged", "beta.json", "All.json"),
                                ("back", "beta.json", "beta.json"), ("deleted", "All.json", None)]


def test_a_merged_collection_opens_when_the_old_one_is_deleted(web):
    choose(web, "beta")
    merge(web, "beta", "Gamma")
    web("DELETE", "/collections/beta.json")
    assert opened(web) == ("All.json", None)


def test_the_list_of_moves_has_a_limit_and_counts_on(web, monkeypatch):
    monkeypatch.setattr(preferences, "MOST_MOVES", 2)
    for old, new in (("Alpha", "A1"), ("A1", "A2"), ("A2", "A3")):
        web("POST", f"/collections/{old}.json/rename", {"new_name": new})
    now = web("GET", "/collections")["moves"]
    assert [one["number"] for one in now["moves"]] == [now["last"] - 1, now["last"]] and now["list"]


def test_new_cards_ask_when_their_collection_is_gone(web):
    choose(web, "beta")
    web("DELETE", "/collections/beta.json")
    assert target(web) == (None, "beta.json")
    refused = web("POST", "/scan/session/commit", {"items": [{"id": "a", "revision": 1}]}, 422)
    assert (refused["code"], refused["detail"]) == ("collection_needed", "The collection 'beta' was deleted or renamed. Choose where the cards go.")
    choose(web, "Gamma")
    assert target(web) == ("Gamma.json", None)
    web("PATCH", "/scan/session", {"collection": "Gamma.json"})
    web("DELETE", "/collections/Gamma.json")
    assert target(web) == (None, "Gamma.json")
    web("PATCH", "/scan/session", {"collection": "Alpha.json"})
    assert target(web) == ("Alpha.json", None)


def test_without_any_collection_there_is_nowhere_to_go(web):
    for name in ("Alpha", "beta", "Gamma"):
        web("DELETE", f"/collections/{name}.json")
    assert target(web) == (None, None)


def test_the_choice_for_new_cards_follows_a_rename_a_merge_and_its_undo(web):
    web("PATCH", "/scan/session", {"collection": "beta.json"})
    web("POST", "/collections/beta.json/rename", {"new_name": "Delta"})
    assert target(web) == ("Delta.json", None)
    made = merge(web, "Delta", "Alpha")
    assert target(web) == ("All.json", None)
    web("POST", "/collections/Delta.json/rename", {"new_name": "Echo"})
    web("POST", f"/collections/merges/{made['merge_id']}/undo")
    assert target(web) == ("Echo.json", None)


def test_a_merge_takes_nothing_from_a_choice_that_is_not_in_it(web):
    web("PATCH", "/scan/session", {"collection": "beta.json"})
    made = merge(web, "Gamma", "Alpha")
    assert target(web) == ("beta.json", None)
    web("POST", f"/collections/merges/{made['merge_id']}/undo")
    assert target(web) == ("beta.json", None)


def test_undo_of_a_merge_leads_back_from_what_followed_it_but_not_from_a_choice(web):
    web("PATCH", "/scan/session", {"collection": "Gamma.json"})
    web("POST", f"/collections/merges/{merge(web, 'Gamma', 'Alpha')['merge_id']}/undo")
    assert target(web) == ("Gamma.json", None)
    made = merge(web, "Gamma", "Alpha")
    web("PATCH", "/scan/session", {"collection": "All.json"})  # said by a person
    web("POST", f"/collections/merges/{made['merge_id']}/undo")
    assert target(web) == (None, "All.json")


def test_what_the_server_keeps_cannot_be_sent(web):
    choose(web, "beta")
    web("PATCH", "/preferences", {"former_collections": ["Gamma.json"], "replaced_collection": "Gamma.json"})
    now = web("GET", "/preferences")
    assert (now["former_collections"], now["replaced_collection"]) == ([], None)


@pytest.mark.parametrize("method, path, body", [
    ("PATCH", "/entries", {"entry": {"card_id": 1, "set_code": "A-1", "rarity": "Common"}, "changes": {"quantity": 0}}),
    ("PATCH", "/entries", {"entry": {"card_id": 1, "set_code": "A-1", "rarity": "Common"}, "changes": {}, "printing": {"set_code": "A-2", "rarity": "Common"}}),
    ("POST", "/batch", {"operations": [{"op": "remove", "quantity": 1, "entry": {"card_id": 1, "set_code": "A-1", "rarity": "Common"}}]}),
    ("POST", "/storage", {"name": "Box", "type": "Box"}),
])
def test_a_change_for_a_collection_that_is_gone_is_refused(web, method, path, body):
    choose(web, "beta")
    web("DELETE", "/collections/beta.json")
    before = {name: web("GET", f"/collections/{name}.json") for name in ("Alpha", "Gamma")}
    detail = web(method, f"/collections/beta.json{path}", body, 404)["detail"]
    assert "The collection 'beta' was deleted or renamed." in str(detail)
    assert before == {name: web("GET", f"/collections/{name}.json") for name in ("Alpha", "Gamma")}


def test_a_deleted_one_that_is_brought_back_is_open_again_unless_somebody_chose_since(web):
    choose(web, "Alpha")
    choose(web, "beta")
    gone = web("DELETE", "/collections/beta.json")
    web("POST", f"/collections/deleted/{gone['deleted_id']}/restore")
    assert target(web) == ("beta.json", None)
    gone = web("DELETE", "/collections/beta.json")
    choose(web, "Gamma")
    web("POST", f"/collections/deleted/{gone['deleted_id']}/restore")
    assert target(web) == ("Gamma.json", None)


@pytest.mark.parametrize("happens", [("POST", "/collections/beta.json/rename", {"new_name": "Delta"}), ("DELETE", "/collections/beta.json")])
def test_after_damage_a_rename_or_deletion_does_not_bring_back_the_older_choices(web, happens):
    choose(web, "Gamma")
    with open(preferences.preferences_path(), "w", encoding="utf-8") as file:
        file.write("{damaged")
    web(*happens)
    assert preferences.load_preferences()[preferences.OLDER] is True
    assert target(web) == (None, None)  # several, and nobody knows which one: it asks
