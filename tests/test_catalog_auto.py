"""Automatic catalog updates: what they add, what they leave alone, guard, undo."""

import asyncio
import copy
import gzip
import json
import random
from types import SimpleNamespace

import pytest

import src.services.catalog_updates as cu
import src.services.ygo_api as ygo_api
from src.core.audit import audit
from src.core.models import Collection, CollectionCard, CollectionVariant
from src.services.catalog_printings import CardIndex, PrintingStore, region_of
from src.services.catalog_updates import CatalogUpdates, UpdateRefused
from src.services.sources import SourceClient, SourceStore
from tests.test_catalog_base import SETS, UPSTREAM, _base, _card, _normal, _reloaded, _Response, _view, run
from tests.test_sources import ok, settings

TODAY = "2026-12-22"
GAMMA = [{"set_name": name, "set_code": code, "num_of_cards": 5, "tcg_date": day} for name, code, day in (
    ("Gamma", "GAM", "2003-01-01"), ("Delta", "DEL", "2003-01-01"), ("Epsilon", "EPS", "2026-12-01"),
    ("Future", "FUT", "2027-02-01"), ("Undated", "UND", None))]


class Web:
    """YGOPRODeck: version, set list, cards."""

    def __init__(self, cards):
        self.cards, self.version, self.calls = {"en": cards}, 1, []

    async def __call__(self, url, params, headers):
        self.calls.append(url.rsplit("/", 1)[1])
        if url.endswith("checkDBVer.php"):
            return ok([{"database_version": str(self.version)}])
        if url.endswith("cardsets.php"):
            return ok(SETS + GAMMA)
        return ok({"data": self.cards[(params or {}).get("language", "en")]})


@pytest.fixture
def env(tmp_path, monkeypatch):
    audit.set_directory(str(tmp_path / "audit"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ygo_api, "DB_DIR", str(tmp_path / "db"))
    monkeypatch.setattr(ygo_api, "SETS_FILE", str(tmp_path / "db" / "sets.json"))
    service = ygo_api.YugiohService()
    monkeypatch.setattr(ygo_api.requests, "get", lambda url, **_: _Response(
        SETS + GAMMA if url == ygo_api.SETS_API_URL else {"data": UPSTREAM}))
    run(service.fetch_card_database("en"))

    async def sleep(_):
        pass

    web = Web(copy.deepcopy(UPSTREAM))
    client = SourceClient(SourceStore(str(tmp_path / "sources")), settings(), web, sleep)
    updates = CatalogUpdates(client, service, PrintingStore(str(tmp_path / "catalog")), lambda: TODAY)
    owned = SimpleNamespace(cards=set(), printings=set())
    monkeypatch.setattr(updates, "_references", lambda: (owned.cards, owned.printings))
    e = SimpleNamespace(service=service, web=web, updates=updates, owned=owned, store=updates.store, tmp=tmp_path)

    def go(cards=None, **kwargs):
        if cards is not None:
            web.cards["en"] = cards
        web.version += 1
        return run(updates.run(**kwargs))

    e.go = go
    go()  # the first run: nothing new, remembers the download
    yield e
    audit.set_directory(None)


def _changed(**by_id):
    cards = copy.deepcopy(UPSTREAM)
    for key, change in by_id.items():
        change(cards[int(key[1:]) - 1])
    return cards


def _add(name, code, rarity):
    return lambda c: c["card_sets"].append({"set_name": name, "set_code": code, "set_rarity": rarity, "set_price": "2"})


def _codes(service, card_id):
    return {(s["set_code"], s["set_rarity"]) for s in _view(service)[card_id]["card_sets"]}


def _reasons(store):
    return {(i["card_id"], i["kind"]): i["reason"] for i in store.review()["items"]}


def _rows(env, *rows):
    """Put Yugipedia rows in place: (code, card, rarities, released)."""
    data = [{"code": code, "card": card, "rarities": rarities, "unknown": [], "arts": None, "other_art": False,
             "set": "Gamma", "region": region_of(code or ""), "released": released} for code, card, rarities, released in rows]
    cu.yugipedia_sets.printings = lambda _: data


@pytest.fixture(autouse=True)
def _restore_rows():
    real = cu.yugipedia_sets.printings
    yield
    cu.yugipedia_sets.printings = real


def test_new_cards_and_printings_arrive_and_old_ids_stay(env):
    before = _view(env.service)
    result = env.go(_changed(c1=_add("Epsilon", "EPS-EN001", "Secret Rare")) + [
        _card(9, "Ninth Knight", [("Epsilon", "EPS-EN009", "Common")])])
    assert result["languages"]["en"]["counts"]["cards"] == 1 and result["changed"] == 2
    assert ("EPS-EN001", "Secret Rare") in _codes(env.service, 1) and _codes(env.service, 9) == {("EPS-EN009", "Common")}
    now = _reloaded(env.service)
    for cid, card in before.items():
        old = {s["variant_id"]: s["set_code"] for s in card["card_sets"]}
        assert old.items() <= {s["variant_id"]: s["set_code"] for s in now[cid]["card_sets"]}.items()
    assert env.store.lookup("eps-en001")["rarities"]["Secret Rare"]["status"] == "one source"
    batch = [x for x in audit.iter_entries() if (x.get("operation") or "").startswith("Automatic catalog")]
    assert batch and len({x["correlation_id"] for x in batch}) == 1


def test_nothing_is_downloaded_twice_for_one_version(env):
    env.web.calls.clear()
    assert run(env.updates.run())["languages"] == {}
    assert env.web.calls == ["checkDBVer.php"]


def test_doubtful_printings_are_listed_or_announced_but_not_added(env):
    env.go(_changed(c1=_add("Future", "FUT-EN001", "Common"), c2=_add("Undated", "UND-EN001", "Common"),
                    c3=_add("Epsilon", "EPS-EN003", "New")))
    assert _normal(_view(env.service)) == _normal(_reloaded(env.service))
    assert not {c for i in (1, 2, 3) for c, _ in _codes(env.service, i)} & {"FUT-EN001", "UND-EN001", "EPS-EN003"}
    assert [(a["set_code"], a["reason"]) for a in env.store.announced()] == [("FUT-EN001", "released 2027-02-01")]
    assert _reasons(env.store) == {(2, "printing"): "release date unknown",
                                   (3, "rarity"): "unknown rarity name; never imported"}


def test_an_announced_printing_joins_on_its_release_day(env):
    cards = _changed(c1=_add("Future", "FUT-EN001", "Common"))
    env.go(cards)
    env.updates.today = lambda: "2027-02-01"
    run(env.updates.run())  # same version, another day
    assert ("FUT-EN001", "Common") in _codes(env.service, 1) and env.store.announced() == []


def test_yugipedia_confirms_adds_or_contradicts(env):
    _rows(env, ("GAM-EN001", "First Dragon", ["Common"], "2003-01-01"),  # only here: added
          ("EPS-EN001", "First Dragon", ["Common"], "2026-12-01"),  # the other source says Ultra Rare
          ("GAM-001", "First Dragon", ["Rare"], "2003-01-01"),  # this code is card 2's
          ("GAM-DE001", "First Dragon", ["Common"], None), ("GAM-EN002", "Unknown Being", ["Common"], "2003-01-01"),
          (None, "Third Imp", [], None))
    env.go(_changed(c1=_add("Epsilon", "EPS-EN001", "Ultra Rare")))
    codes = {c for c, _ in _codes(env.service, 1)}
    assert "GAM-EN001" in codes and not codes & {"EPS-EN001", "GAM-001", "GAM-DE001"}
    assert env.store.lookup("GAM-DE001")["card_id"] == 1  # regional codes are kept in the side file
    assert "lists this rarity" in _reasons(env.store)[(1, "printing")]
    assert any(a["name"] == "Third Imp" and a["set_code"] is None for a in env.store.announced())


def test_a_dropped_printing_or_card_stays(env, monkeypatch):
    monkeypatch.setattr("src.services.sources.MAX_SHRINK", 1)
    before = _normal(_view(env.service))
    cards = _changed(c1=lambda c: c["card_sets"].pop())
    env.go(cards)
    assert _normal(_view(env.service)) == before


def test_texts_follow_the_source_only_where_nobody_changed_them(env):
    run(env.service.update_card_fields(1, {"desc": "Mine"}))
    env.go(_changed(c1=lambda c: c.update(desc="Errata"), c2=lambda c: c.update(desc="Errata", name="Renamed", atk=9)))
    view = _view(env.service)
    assert view[1]["desc"] == "Mine" and view[2]["desc"] == "Errata" and view[2]["name"] == "Second Mage"
    assert "atk" not in view[2] or view[2]["atk"] != 9
    assert {i["field"] for i in env.store.review()["items"]} == {"name", "atk"}
    assert run(env.service.forget_card_edits(1)) and _view(env.service)[1]["desc"] == "Original text."


def test_local_edits_and_deletions_win(env):
    view = _view(env.service)
    vid = view[1]["card_sets"][0]["variant_id"]
    run(env.service.update_card_variant(1, vid, "ALP-EN001", "Secret Rare", 1))
    run(env.service.delete_card_variant(2, view[2]["card_sets"][1]["variant_id"]))
    run(env.service.add_card_variant(3, "Epsilon", "EPS-EN003", "Common", image_id=3))
    run(env.service.delete_card(3))
    run(env.service.create_custom_card({"id": 900000001, "name": "House Card", "type": "Spell Card"}))
    shown = _normal(_view(env.service))
    env.go(_changed(c1=_add("Alpha", "ALP-EN001", "Secret Rare"), c3=_add("Epsilon", "EPS-EN003", "Common"))
           + [_card(900000001, "Somebody", [("Epsilon", "EPS-EN007", "Common")])])
    assert _normal(_view(env.service)) == shown == _normal(_reloaded(env.service))


def test_undo_restores_the_base_and_the_same_change_does_not_return(env):
    before = _base(env.service)
    cards = _changed(c1=_add("Epsilon", "EPS-EN001", "Secret Rare"), c2=lambda c: c.update(desc="Errata")) + [
        _card(9, "Ninth Knight", [("Epsilon", "EPS-EN009", "Common")])]
    update_id = env.go(cards)["languages"]["en"]["update_id"]
    assert run(env.updates.undo(update_id)) == {"id": update_id, "reverted": 3, "kept": []}
    assert _base(env.service) == before and _normal(_view(env.service)) == _normal(_reloaded(env.service))
    with pytest.raises(UpdateRefused):
        run(env.updates.undo(update_id))
    env.go(cards)
    assert _base(env.service) == before


def test_undo_keeps_what_is_in_use_or_changed_since(env):
    update_id = env.go(_changed(c1=_add("Epsilon", "EPS-EN001", "Secret Rare"), c3=_add("Epsilon", "EPS-EN003", "Common"))
                       + [_card(9, "Ninth", [("Epsilon", "EPS-EN009", "Common")]),
                          _card(10, "Tenth", [("Epsilon", "EPS-EN010", "Common")])])["languages"]["en"]["update_id"]
    new = next(s for s in _view(env.service)[1]["card_sets"] if s["set_code"] == "EPS-EN001")
    env.owned.printings.add(new["variant_id"])
    env.owned.cards.add(9)
    run(env.service.update_card_fields(10, {"desc": "Mine"}))
    result = run(env.updates.undo(update_id))
    assert {k["card_id"] for k in result["kept"]} == {1, 9, 10} and result["reverted"] == 1
    view = _reloaded(env.service)
    assert {9, 10} <= set(view) and ("EPS-EN001", "Secret Rare") in _codes(env.service, 1)
    assert "EPS-EN003" not in {c for c, _ in _codes(env.service, 3)}


def test_references_read_collections_and_decks_and_fail_loudly(env, monkeypatch, tmp_path):
    collection = Collection(name="x", cards=[CollectionCard(card_id=7, name="n", variants=[
        CollectionVariant(variant_id="v7", set_code="A-1", rarity="Common")])])
    decks = tmp_path / "decks" / "sub"
    decks.mkdir(parents=True)
    (decks / "a.ydk").write_text("#main\n42\n42\n!side\n43")
    fake = SimpleNamespace(list_collections=lambda: ["x.json"], load_collection=lambda _: collection,
                           decks_dir=str(tmp_path / "decks"))
    monkeypatch.setattr(cu, "persistence", fake)
    assert CatalogUpdates._references(env.updates) == ({7, 42, 43}, {"v7"})

    def broken(_):
        raise ValueError("damaged")

    fake.load_collection = broken
    with pytest.raises(ValueError):
        CatalogUpdates._references(env.updates)


def test_a_dry_run_writes_nothing(env):
    files = {p: p.read_bytes() for p in env.tmp.rglob("*") if p.is_file() and "status" not in p.name}
    result = env.go(_changed(c1=_add("Epsilon", "EPS-EN001", "Secret Rare")), dry_run=True)
    assert result["languages"]["en"]["counts"]["printings"] == 1
    after = {p: p.read_bytes() for p in env.tmp.rglob("*") if p.is_file() and "status" not in p.name}
    assert {p for p in after if after[p] != files.get(p)} <= {p for p in after if "set" in p.name}


def test_the_first_update_keeps_a_copy_of_the_untouched_file(env):
    before = open(env.service._get_db_file("en"), "rb").read()
    env.go(_changed(c1=_add("Epsilon", "EPS-EN001", "Secret Rare")))
    env.go(_changed(c1=_add("Epsilon", "EPS-EN002", "Secret Rare")))
    with gzip.open(env.tmp / "catalog" / "backup" / "card_db.json.gz") as handle:
        assert handle.read() == before


@pytest.mark.parametrize("damage", ["overlay", "unmigrated", "raced"])
def test_an_update_that_cannot_be_safe_changes_nothing(env, monkeypatch, damage):
    run(env.service.update_card_fields(1, {"desc": "Mine"}))
    path = env.service._get_db_file("en")
    before = open(path, "rb").read()
    if damage == "overlay":
        with open(ygo_api.overlay_path(), "w", encoding="utf-8") as handle:
            handle.write("{broken")
    elif damage == "unmigrated":
        monkeypatch.setattr(env.service, "_is_migrated", lambda _: False)
    else:
        reads = iter([True])
        original = env.service._read_db_file

        def read(language):
            data = original(language)
            return data if next(reads, False) else data[:-1]

        monkeypatch.setattr(env.service, "_read_db_file", read)
    with pytest.raises(Exception):
        env.go(_changed(c1=_add("Epsilon", "EPS-EN001", "Secret Rare")))
    assert open(path, "rb").read() == before


def test_review_items_can_be_accepted_or_dismissed_for_good(env):
    cards = _changed(c2=_add("Undated", "UND-EN001", "Common"), c3=_add("Undated", "UND-EN003", "Common"))
    env.go(cards)
    items = {i["card_id"]: i["id"] for i in env.store.review()["items"]}
    assert run(env.updates.accept([items[2]]))["applied"] == 1
    env.store.decide([items[3]], "dismissed", TODAY)
    assert env.store.review()["items"] == [] and ("UND-EN001", "Common") in _codes(env.service, 2)
    env.go(cards)
    assert env.store.review()["items"] == []
    assert not run(env.service.baked_edits())["total"]  # the owner's decision went into the overlay


@pytest.mark.parametrize("seed", range(12))
def test_random_edits_and_updates_keep_every_promise(env, seed):
    """Edits by the owner and changing sources in any order: ids stay, edits stay, undo never removes what is used."""
    rng = random.Random(seed)
    cards = copy.deepcopy(UPSTREAM)
    held, texts, ids = {}, {}, []
    for step in range(20):
        view = _view(env.service)
        for card in view.values():
            for s in card["card_sets"]:
                if rng.random() < 0.3:
                    held.setdefault((card["id"], s["variant_id"]), True)
                    env.owned.printings.add(s["variant_id"])
                    env.owned.cards.add(card["id"])
        action = rng.choice(["source", "source", "edit", "rarity", "add", "delete", "undo", "rename", "restart"])
        cid = rng.choice(sorted(view))
        if action == "source":
            card = rng.choice(cards)
            _add(*rng.choice([("Epsilon", f"EPS-EN{rng.randint(1, 5):03d}", rng.choice(["Rare", "Common", "2"])),
                              ("Alpha", "ALP-EN001", "Rare"), ("Future", "FUT-EN001", "Common")]))(card)
            if rng.random() < 0.3 and len(card["card_sets"]) > 1:
                card["card_sets"].pop(0)
            card["desc"] = f"source {step}"
            if rng.random() < 0.3:
                cards.append(_card(100 + step, f"New {step}", [("Epsilon", f"EPS-EN{50 + step:03d}", "Common")]))
            done = env.go(copy.deepcopy(cards))["languages"]["en"].get("update_id")
            ids += [done] if done else []
        elif action == "edit":
            texts[cid] = f"mine {step}"
            run(env.service.update_card_fields(cid, {"desc": texts[cid]}))
        elif action == "rarity" and view[cid]["card_sets"]:
            s = rng.choice(view[cid]["card_sets"])
            try:
                run(env.service.update_card_variant(cid, s["variant_id"], s["set_code"], rng.choice(["Rare", "Common"]), cid))
            except ygo_api.VariantConflict:
                pass
        elif action == "add":
            run(env.service.add_card_variant(cid, "Epsilon", f"EPS-EN{rng.randint(1, 5):03d}", "Rare", image_id=cid))
        elif action == "delete":
            free = [s for s in view[cid]["card_sets"] if (cid, s["variant_id"]) not in held]
            if free and len(view[cid]["card_sets"]) > 1:
                run(env.service.delete_card_variant(cid, free[0]["variant_id"]))
        elif action == "undo" and ids:
            run(env.updates.undo(ids.pop()))
        elif action == "rename":
            run(env.service.bulk_update_set_prefix("GAM", f"G{step}"))
        elif action == "restart":
            env.service._cards_cache.clear()
        now = _view(env.service)
        assert _normal(now) == _normal(_reloaded(env.service)), action
        assert set(held) <= {(c["id"], s["variant_id"]) for c in now.values() for s in c["card_sets"]}, action
        assert all(now[c]["desc"] == t for c, t in texts.items()), action
        assert run(env.service.baked_edits())["total"] == 0, action


def test_a_code_and_a_name_that_disagree_are_not_guessed():
    index = CardIndex([_card(1, "Alpha", [("S", "AAA-EN001", "Common")]), _card(2, "Beta", []), _card(3, "Beta", [])])
    assert index.find("AAA-EN001", "Alpha (card)") == (1, None)
    assert index.find("AAA-EN001", "Beta")[0] is None and index.find("BBB-EN001", "Beta")[0] is None
    assert index.find("BBB-DE001", "ALPHA") == (1, None) and index.find("AAA-EN001", "Gamma")[0] is None
