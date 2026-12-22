"""Values of printings, sealed products and collections. All sets, products and prices are invented."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import common, routes
from src.api.auth import get_principal
from src.core.models import ApiCard, Collection, CollectionCard, CollectionEntry, CollectionVariant
from src.core.persistence import PersistenceManager
from src.services import market_values, updates
from src.services.collection_values import CollectionTotals
from src.services.market_values import CardRef, PriceBook
from src.services.price_collection import PriceArchive
from src.services.price_history import PriceHistoryStore
from src.services.sources import SourceStore, write_json
from src.services.value_job import ValueJob
from tests.test_price_series import cardmarket, tcgplayer

DAY = "2026-12-30"
CARDS = 8


def even(price):
    """A quiet market: all numbers agree."""
    return {"trend": price, "avg": price, "low": price * 0.9, "avg7": price, "avg30": price}


def catalog():
    """Eight cards. In "Plain Set" every card has one version; in "Mixed Set" two that the prices cannot tell apart."""
    return [ApiCard(id=n, name=f"Test Card {chr(65 + n)}", type="Normal Monster", frameType="normal", desc="", race="Dragon", card_sets=[
        {"variant_id": f"plain{n}", "set_name": "Plain Set", "set_code": f"PLN-EN{n:03}", "set_rarity": "Ultra Rare"},
        {"variant_id": f"super{n}", "set_name": "Mixed Set", "set_code": f"MIX-EN{n:03}", "set_rarity": "Super Rare"},
        {"variant_id": f"secret{n}", "set_name": "Mixed Set", "set_code": f"MIX-EN{n:03}", "set_rarity": "Secret Rare"},
    ]) for n in range(1, CARDS + 1)]


def prices(factor=1.0):
    found = {1000 + n: even(10.0 * n * factor) for n in range(1, CARDS + 1)}
    for n in range(1, CARDS + 1):
        found |= {2000 + n: even(2.0 * factor), 3000 + n: even(50.0 * factor)}
    return found | {9001: even(60.0 * factor), 9002: {"low": 700.0}, 9003: {"low": 5.0}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    archive, store = PriceArchive(str(tmp_path / "prices")), SourceStore(str(tmp_path / "sources"))
    singles = [{"idProduct": base + n, "idExpansion": e, "name": f"Test Card {chr(65 + n)}"}
               for base, e in ((1000, 1), (2000, 2), (3000, 2)) for n in range(1, CARDS + 1)]
    sealed = [{"idProduct": 9001, "idExpansion": 1, "name": "Plain Set Booster Box", "categoryName": "Display"},
              {"idProduct": 9002, "idExpansion": 1, "name": "Plain Set Case (12 Booster Boxes)", "categoryName": "Display"},
              {"idProduct": 9003, "idExpansion": 2, "name": "Mixed Set Booster", "categoryName": "Booster"}]
    store.write("cardmarket_singles", json.dumps({"products": singles}).encode())
    store.write("cardmarket_sealed", json.dumps({"products": sealed}).encode())
    store.write("tcgplayer_products", json.dumps({"sets": {"7": "Plain Set"}, "products": [
        [500 + n, 7, f"Test Card {chr(65 + n)}", f"PLN-EN{n:03}", "Ultra Rare"] for n in range(1, CARDS + 1)]}).encode())
    archive.store(cardmarket(DAY, prices()))
    archive.store(tcgplayer(DAY, [(500 + n, "Unlimited", 12.0 * n) for n in range(1, CARDS + 1)]))
    write_json(archive.rates_path, {"usd_per_eur": {DAY: 1.2}})
    history = PriceHistoryStore(str(tmp_path / "h.json"), str(tmp_path / "a.json"), str(tmp_path / "b.json"))
    today = SimpleNamespace(day=date.fromisoformat(DAY))
    book = PriceBook(archive, store, lambda: history, lambda: today.day)
    files = PersistenceManager(str(tmp_path / "collections"), str(tmp_path / "decks"))
    totals = CollectionTotals(book, lambda: files, lambda: today.day)
    files.rename_listeners.append(totals.rename)
    db = tmp_path / "card_db.json"
    db.write_text("[]")
    cards = catalog()

    async def load(language="en"):
        return cards

    service = SimpleNamespace(load_card_database=load, get_card=lambda number, language="en": next((c for c in cards if c.id == number), None),
                              database_languages=lambda: ["en"], _get_db_file=lambda language: str(db),
                              overlay=SimpleNamespace(path=str(tmp_path / "overlay.json")))
    job = ValueJob(book, totals, lambda: service)
    monkeypatch.setattr(updates, "price_book", book)
    monkeypatch.setattr(updates, "collection_totals", totals)
    monkeypatch.setattr(common, "ygo_service", service)
    monkeypatch.setattr(common, "persistence", files)
    app = FastAPI()
    app.dependency_overrides[get_principal] = lambda: SimpleNamespace(scope="admin")
    app.include_router(routes.router)
    return SimpleNamespace(archive=archive, store=store, book=book, history=history, files=files, totals=totals, job=job, today=today,
                           db=db, api=TestClient(app), tmp=tmp_path)


def collection(*rows):
    return Collection(name="Mine", cards=[CollectionCard(card_id=n, name="x", variants=[CollectionVariant(
        variant_id=f"own{n}", set_code=code, rarity=rarity, entries=[CollectionEntry(quantity=quantity)])]) for n, code, rarity, quantity in rows])


def run(world):
    return asyncio.run(world.job.run())


PLAIN, OPEN = CardRef(3, "PLN-EN003", "Ultra Rare", None, "plain3"), CardRef(3, "MIX-EN003", "Secret Rare", None, "secret3")


def test_a_proven_link_gives_the_price_and_an_open_one_only_the_range(world):
    run(world)
    plain, open_ = world.book.values([PLAIN, OPEN])
    assert (plain.price.value, plain.price.state, plain.confirmed, plain.price_date) == (30.0, "normal", True, DAY)
    # Never the 50 of the expensive version, although this may be it.
    assert (open_.price.value, open_.price.low, open_.price.high) == (2.0, 2.0, 50.0)
    assert open_.price.state == "low" and not open_.confirmed


def test_other_languages_use_the_same_number_and_unknown_cards_have_no_price(world):
    run(world)
    german, other, wrong = world.book.values([
        CardRef(3, "PLN-DE003", "Ultra Rare"), CardRef(3, "XXX-EN003", "Ultra Rare"), CardRef(3, "PLN-EN003", "Common")])
    assert german.price.value == 30.0
    assert other.price.value is None and other.price.state == "none" and wrong.price.value is None


def test_a_case_is_worth_its_boxes_and_an_offer_is_not_a_value(world):
    run(world)
    box, case, booster = world.book.values(["cm-9001", "cm-9002", "cm-9003"])
    assert box.price.value == 60.0
    assert case.price.value == pytest.approx(60 * 12 * 0.96) and case.price.basis == "derived from contents"
    assert booster.price.value is None and booster.price.state == "offer_only" and booster.price.lowest_offer == 5.0


def test_a_missing_european_price_is_filled_by_the_us_price(world):
    world.archive.store({**cardmarket(DAY, {k: v for k, v in prices().items() if k != 1003}), "published_at": "2026-12-30T09"})
    run(world)
    value = world.book.values([PLAIN])[0]
    assert value.price.state == "converted" and value.price.value == pytest.approx(36 / 1.2 * 0.97) and value.us_date == DAY


def test_old_prices_are_not_used_for_long(world):
    run(world)
    for days, expected in ((7, 30.0), (8, None)):
        later = (date.fromisoformat(DAY) + timedelta(days=days)).isoformat()
        assert world.book.values([PLAIN], later)[0].price.value == expected
    assert world.book.values([PLAIN], "2026-12-29")[0].price.value is None  # nothing was known yet


def test_a_stated_link_wins_is_audited_and_can_be_taken_back(world):
    run(world)
    item = "card:3/secret3"
    link = world.api.get("/api/v1/prices/links", params={"item": item}).json()
    assert link["method"] == "unconfirmed" and [(c["cardmarket_product"], c["amount"]) for c in link["candidates"]] == [(2003, "2.00"), (3003, "50.00")]
    body = {"item": item, "cardmarket_product": 3003, "source": "agent:tester", "source_url": "https://shop.example/x"}
    for bad, code in (({"source_url": "javascript:alert(1)"}, 400), ({"cardmarket_product": 77}, 404), ({"cardmarket_product": None}, 400),
                      ({"item": "card:3/nothing"}, 404), ({"item": "../x"}, 400), ({"source": ""}, 422)):
        assert world.api.put("/api/v1/prices/links", json={**body, **bad}).status_code == code, bad
    entries = []
    original, market_values.audit.record = market_values.audit.record, lambda *a, **k: entries.append((a, k))
    try:
        assert world.api.put("/api/v1/prices/links", json=body).json()["method"] == "recorded"
        assert world.api.get("/api/v1/prices/value", params={"item": item}).json()["amount"] == "50.00"
        assert world.book.values([CardRef(3, "MIX-EN003", "Super Rare")])[0].price.value == 2.0  # the other version stays open
        assert world.api.delete("/api/v1/prices/links", params={"item": item}).json()["method"] == "unconfirmed"
        assert world.api.delete("/api/v1/prices/links", params={"item": item}).status_code == 404
    finally:
        market_values.audit.record = original
    assert [a[2] for a, _ in entries] == ["create", "delete"] and entries[1][1]["before"]["cardmarket"] == 3003


def point(price, day="2026-12-20", source="manual", price_type="market", currency="EUR"):
    return {"subject": {"kind": "variant", "card_id": "3", "variant_id": "secret3"}, "source": source, "currency": currency,
            "price": price, "observed_at": day, "price_type": price_type}


def test_a_recorded_price_fills_what_the_market_does_not_say(world):
    run(world)
    result = world.history.add_points([point(44.0), point(7.0, source="cardmarket-purchase", price_type="purchase"), point(99.0, currency="USD")])
    assert result["accepted"] == 3
    shown = world.api.get("/api/v1/prices/value", params={"item": "card:3/secret3"}).json()
    assert (shown["amount"], shown["set_by"], shown["state"]) == ("44.00", "owner", "medium")
    ids = [s["id"] for s in world.api.get("/api/v1/prices/history", params={"item": "card:3/secret3"}).json()["series"]]
    assert ids[0] == "combined" and not any("purchase" in i for i in ids) and any(i.startswith("recorded:manual") for i in ids)


def test_the_chart_keeps_gaps_and_currencies_apart(world):
    world.archive.store(cardmarket("2026-11-30", prices(2)))
    world.archive.store(tcgplayer("2026-11-30", [(503, "Unlimited", 40.0), (503, "1st Edition", 80.0)]))
    run(world)
    answer = world.api.get("/api/v1/prices/history", params={"item": "card:3/plain3"}).json()
    series = {s["id"]: s for s in answer["series"]}
    assert [(p["date"], p["value"]) for p in series["combined"]["points"]] == [("2026-11-30", 60.0), (DAY, 30.0)]
    assert series["tcgplayer:1st Edition"]["currency"] == "USD" and series["combined"]["currency"] == "EUR"
    assert [p["date"] for p in series["converted:Unlimited"]["points"]] == [DAY]  # no rate for November, so nothing is converted
    assert [p["from_date"] for p in series["average"]["points"]] == ["2026-10-31", "2026-11-23"]
    assert answer["rule_version"] == "combined-2" and answer["events"] == []
    part = world.api.get("/api/v1/prices/history", params={"item": "card:3/plain3", "from": "2026-12-01"}).json()
    assert [len(s["points"]) for s in part["series"] if s["id"] == "combined"] == [1]
    assert world.api.get("/api/v1/prices/history", params={"item": "card:3/plain3", "from": "yesterday"}).status_code == 400
    ranged = world.api.get("/api/v1/prices/history", params={"item": "card:3/secret3"}).json()["series"]
    assert not ranged[0]["link_confirmed"] and all(p["value"] is None and p["low"] < p["high"] for p in ranged[0]["points"])
    assert [s["kind"] for s in ranged] == ["combined"]


def test_the_chart_and_the_value_agree_on_every_day(world):
    for n in range(1, 25):
        world.archive.store(cardmarket((date.fromisoformat(DAY) - timedelta(days=n)).isoformat(), prices(1 + (n * 7 % 5) / 3)))
    run(world)
    for item in (PLAIN, "cm-9001", "cm-9002"):
        line = world.book.chart(item, "x")[0]["points"]
        assert len(line) == 25
        assert [p["value"] for p in line] == [round(world.book.values([item], p["date"])[0].price.value, 2) for p in line]


def test_thinning_keeps_ends_and_peaks():
    points = [{"date": f"{n:04}", "value": 1.0 + (n == 777) * 50, "low": None, "high": None} for n in range(2000)]
    thinned = market_values.thin(points, 400)
    assert len(thinned) <= 400 and thinned[0] is points[0] and thinned[-1] is points[-1] and points[777] in thinned
    assert [p["date"] for p in thinned] == sorted(p["date"] for p in thinned)
    assert len(market_values.thin(points, 2)) == 2


def test_the_bulk_file_has_every_printing_and_a_version_that_changes_with_the_prices(world):
    world.files.save_collection(collection((3, "PLN-DE003", "Ultra Rare", 2)), "Main.json")
    assert world.api.get("/api/v1/app/prices").json()["version"] is None
    run(world)
    version = world.api.get("/api/v1/app/prices").json()["version"]
    answer = world.api.get(f"/api/v1/app/prices/{version}")
    assert "immutable" in answer.headers["cache-control"] and "private" in answer.headers["cache-control"]
    rows = answer.json()["printings"]
    assert {len(column) for column in rows.values()} == {3 * CARDS + 1}  # and the German one from the collection
    assert rows["value"][rows["set_code"].index("PLN-DE003")] == 3000
    old = world.api.get("/api/v1/app/prices/other")
    assert old.status_code == 404 and old.headers["cache-control"] == "no-store"
    world.archive.store(cardmarket("2026-12-31", prices(1.5)))
    world.today.day = date(2026, 12, 31)
    run(world)
    assert world.api.get("/api/v1/app/prices").json()["version"] != version


def test_collection_totals_count_unknown_and_uncertain_copies_and_past_days_stay(world):
    world.files.save_collection(collection((3, "PLN-EN003", "Ultra Rare", 2), (4, "MIX-EN004", "Secret Rare", 3), (5, "XXX-1", "Rare", 4)), "Main.json")
    run(world)
    world.archive.store(cardmarket("2026-12-31", prices(2)))
    world.today.day = date(2026, 12, 31)
    run(world)
    points = world.api.get("/api/v1/collections/Main.json/value-history").json()["points"]
    assert [(p["date"], p["value"], p["copies"], p["unpriced_copies"], p["uncertain_copies"], p["uncertain_value"]) for p in points] == [
        (DAY, "66.00", 9, 4, 3, "6.00"), ("2026-12-31", "132.00", 9, 4, 3, "12.00")]
    world.files.rename_collection("Main.json", "Renamed.json")
    assert len(world.api.get("/api/v1/collections/Renamed.json/value-history").json()["points"]) == 2
    assert world.api.get("/api/v1/collections/Main.json/value-history").status_code == 404


def test_an_unreadable_collection_does_not_cost_the_others_their_day(world):
    world.files.save_collection(collection((3, "PLN-EN003", "Ultra Rare", 1)), "Main.json")
    (world.tmp / "collections" / "Broken.json").write_text("{")
    assert run(world)["totals"]["failed"] == ["Broken.json"]
    assert world.totals.history("Main.json")[DAY]["value"] == 3000


def test_the_job_runs_when_something_changed_and_not_all_the_time(world):
    world.files.save_collection(collection((3, "PLN-EN003", "Ultra Rare", 1)), "Main.json")
    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    later = now + timedelta(hours=2)
    assert world.job.due(now, None)
    before = {p: p.read_bytes() for p in (world.tmp / "collections").iterdir()}
    run(world)
    assert not world.job.due(later, now)
    world.db.write_text("[ ]")  # the catalog changed
    assert world.job.due(later, now) and not world.job.due(now + timedelta(minutes=5), now)
    run(world)
    world.today.day = date(2026, 12, 31)
    assert world.job.due(later, now)  # a new day needs a total
    assert before == {p: p.read_bytes() for p in (world.tmp / "collections").iterdir()}  # collections are only read


def test_damaged_files_are_built_again(world):
    run(world)
    for name in ("current.json.gz", "links.json.gz"):
        (world.tmp / "prices" / name).write_bytes(b"\x1f\x8bnothing")
    assert world.book.values([PLAIN])[0].price.value is None and world.book.current() is None
    assert world.job.due(datetime(2027, 1, 1, tzinfo=timezone.utc), None)
    run(world)
    assert world.book.values([PLAIN])[0].price.value == 30.0
