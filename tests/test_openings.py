"""Sealed products, opening them over weeks, matching scanned cards, corrections and their cost."""

import pytest

from src.services.ledger.model import Transaction
from src.services.ledger.service import ConflictError, LedgerService, NotFoundError
from src.services.price_history import PriceHistoryStore
from src.services.sealed import matching
from src.services.sealed.openings import (
    Assignment, IncompleteOpening, MissingValues, OpeningChange, OpeningService,
)
from src.services.sealed.prices import HistoryPrices
from src.services.sealed.products import FixedCard, ProductInput, ProductService
from src.services.sealed.yugioh import code_language, set_prefix
from tests.ledger_helpers import card, tx, world  # noqa: F401


def decide(world, one, preferred=None, ref=None):
    return world.openings.suggest([(one, ref)], preferred_id=preferred)[0]


def progress(world, opening_id):
    return world.view(opening_id).result.progress


# ------------------------------------------------------------------------------ products


def test_contents_are_never_guessed_and_remembered_once_entered(world):
    product_id = world.product(packs=None, cards=None)
    product = world.products.get(product_id)
    assert product.missing_values() == ["packs_per_box", "cards_per_pack"]
    assert product.origin == {"set_codes": "owner", "fixed_count": "product type"}
    world.stock(product_id, 2)
    with pytest.raises(MissingValues) as error:
        world.start(product_id)
    assert error.value.fields == ["packs_per_box", "cards_per_pack"]
    world.start(product_id, packs=24, cards_per_pack=9)
    product = world.products.get(product_id)
    assert (product.packs_per_box, product.cards_per_pack, product.origin["packs_per_box"]) == (24, 9, "owner")
    assert progress(world, world.start(product_id)).expected == 216  # not asked again


def test_catalog_values_are_used_and_marked_but_the_owner_wins(world):
    class Catalog:
        def details(self, data):
            return {"packs_per_box": 24, "cards_per_pack": 5}

    products = ProductService(world.ledger, Catalog())
    made = products.create(ProductInput(name="Known Box", type="booster_box", set_codes=["tde-en001"], cards_per_pack=9))
    product = products.get(made.result["id"])
    assert (product.set_codes, product.packs_per_box, product.cards_per_pack) == (["TDE"], 24, 9)
    assert (product.origin["packs_per_box"], product.origin["cards_per_pack"]) == ("catalog", "owner")
    with pytest.raises(ConflictError):
        products.create(ProductInput(name="known  box", type="booster_box"))


def test_stock_and_state_come_from_the_ledger(world):
    product_id = world.product()
    world.stock(product_id, 3, "30.00")
    world.stock(product_id, 1, None)
    world.ledger.record(tx("sell", {"item": world.products.get(product_id).item(), "quantity": 1, "amount": "15.00"},
                           date="2026-12-06"))
    first, second = world.start(product_id), world.start(product_id)
    world.openings.finish(first, accept_unrecorded=True)
    [row] = world.products.stock(day="2026-12-22")
    assert (row.sealed, row.opening, row.opened, row.sold) == (1, 1, 1, 1)
    assert (row.known_cost, row.unknown_cost_copies) == (0, 1)
    assert row.price.confidence == "none"
    with pytest.raises(ConflictError):
        world.products.delete(product_id)
    world.openings.cancel(second)
    assert world.products.stock(day="2026-12-22")[0].sealed == 2


def test_opening_needs_a_copy_that_was_already_bought(world):
    product_id = world.product()
    with pytest.raises(ConflictError, match="no sealed copy"):
        world.start(product_id)
    world.stock(product_id, date="2026-12-10")
    with pytest.raises(ConflictError, match="after the opening day"):
        world.start(product_id, date="2026-12-05")


def test_a_case_becomes_boxes_that_share_its_cost(world):
    box = world.product()
    case = world.products.create(ProductInput(name="Test Case", type="case", boxes_per_case=3,
                                              contains_product_id=box)).result["id"]
    world.stock(case, 1, "100.00")
    unpacked = world.openings.unpack_case(case, date="2026-12-02").result["id"]
    lots = [lot for lot in world.ledger.lots(key=box)]
    assert [lot.cost for lot in lots] == [3334, 3333, 3333]
    opening = world.start(box)
    assert world.view(opening).result.cost == 3334
    with pytest.raises(ConflictError):  # one of its boxes is open
        world.openings.cancel(unpacked)
    world.openings.cancel(opening)
    world.openings.cancel(unpacked)
    assert world.ledger.book().balance()["in_stock"] == 10000


# ------------------------------------------------------------------------------ the owner's example


def test_open_a_box_scan_three_packs_and_continue_after_a_restart(world):
    opening = world.running_box(name="Amazing Test Box", packs=24, cards=9)
    results = world.assign(*(card(n) for n in range(1, 28)))
    assert {r.status for r in results} == {"assigned"}
    assert [r.pack for r in results] == [1] * 9 + [2] * 9 + [3] * 9
    now = progress(world, opening)
    assert (now.units_done, now.units_unopened, now.cards_left, now.current_unit) == (3, 21, 189, 4)

    later = OpeningService(LedgerService(world.path))  # weeks later, after a restart
    found = later.suggest([(card(30), "later-1")])[0]
    assert (found.decision, found.opening_id, found.unit) == ("auto", opening, 4)
    assert any("Pack 4 of 24" in r for r in found.reasons)


# ------------------------------------------------------------------------------ matching


def test_no_fit_is_an_ordinary_card(world):
    opening = world.running_box(packs=1, cards=1)
    assert decide(world, card(1, "XYZ")).decision == "none"
    german = decide(world, card(1, region="DE"))
    assert german.decision == "none" and "the card is DE" in german.rejected[0].reason
    world.assign(card(1))
    full = decide(world, card(2))
    assert full.decision == "none" and "already recorded" in full.rejected[0].reason
    [result] = world.assign(card(2))
    assert result.status == "ordinary" and len(world.view(opening).pulls) == 1


def test_two_boxes_of_one_set_ask_and_suggest_the_one_used_last(world):
    product_id = world.product()
    world.stock(product_id, 2, "24.00")
    first, second = world.start(product_id), world.start(product_id)
    assert decide(world, card(1)).opening_id == second
    world.openings.assign([Assignment(card=card(1), source_ref="x", opening_id=first)])
    found = decide(world, card(2))
    assert (found.decision, found.opening_id) == ("choose", first)
    assert [c.opening_id for c in found.candidates] == [first, second]
    assert found.candidates[0].likelihood > found.candidates[1].likelihood
    [result] = world.assign(card(2))
    assert result.status == "needs_choice" and result.suggestion.opening_id == first
    assert len(world.view(first).pulls) == 1  # nothing recorded without the owner
    # Once the owner says which box they are scanning into, it goes there.
    assert decide(world, card(2), preferred=second).decision == "auto"
    assert world.assign(card(2), preferred=second)[0].opening_id == second


def test_language_tells_two_boxes_apart(world):
    product_id = world.product()
    world.stock(product_id, 1, "12.00", language="EN")
    world.stock(product_id, 1, "12.00", language="DE")
    english, german = world.start(product_id, language="EN"), world.start(product_id, language="DE")
    assert decide(world, card(1, region="DE")).opening_id == german
    assert (decide(world, card(1)).decision, decide(world, card(1)).opening_id) == ("auto", english)
    # A code without a language does not say; the scanner's language decides, otherwise the owner.
    old = card(1, region="")
    assert decide(world, old).decision == "choose"
    assert decide(world, card(1, region="", language="DE")).opening_id == german


def test_language_is_learned_when_the_box_does_not_say(world):
    opening = world.running_box(language=None)
    world.assign(card(1, region="DE"), card(2, region="DE"), card(3, region="DE"))
    odd = decide(world, card(4))
    assert odd.decision == "choose" and "recorded so far are DE" in " ".join(odd.reasons)
    assert decide(world, card(4, region="DE")).decision == "auto"
    world.openings.change(opening, OpeningChange(language="DE"))
    assert decide(world, card(4)).decision == "none"


@pytest.mark.parametrize("how", ["bought", "counted"])
def test_a_single_recorded_before_is_never_claimed(world, how):
    opening = world.running_box()
    single = {"item": card(1).item(), "quantity": 1}
    world.ledger.record(tx("buy", {**single, "amount": "3.00"}) if how == "bought"
                        else tx("adjust", {**single, "reason": "opening_balance"}))
    assert world.view(opening).pulls == []
    for preferred in (None, opening):
        found = decide(world, card(1), preferred)
        assert found.decision == "choose" and "separate copy" in " ".join(found.reasons)
        assert world.assign(card(1), preferred=preferred)[0].status == "needs_choice"
    assert world.assign(card(2))[0].status == "assigned"
    # The owner can still say that this copy did come from the box; the single keeps its own cost.
    assert world.assign(card(1), opening_id=opening)[0].status == "assigned"
    assert len([lot for lot in world.ledger.lots(key=card(1).item().key) if lot.remaining]) == 2


def test_a_scan_counts_once(world):
    opening = world.running_box()
    given = [Assignment(card=card(1), source_ref="s1")]
    world.openings.assign(given)
    assert world.openings.assign(given)[1][0].status == "already_assigned"
    assert decide(world, card(1), ref="s1").decision == "assigned"
    assert len(world.view(opening).pulls) == 1
    with pytest.raises(ValueError, match="source_ref"):
        world.openings.assign([Assignment(card=card(2))])


def test_preview_of_many_cards_fills_packs_in_order(world):
    world.running_box(packs=2, cards=2)
    found = world.openings.suggest([(card(n), None) for n in range(1, 6)])
    assert [(s.decision, s.unit) for s in found] == [("auto", 1), ("auto", 1), ("auto", 2), ("auto", 2), ("none", None)]
    assert not world.ledger.records("pull", Transaction)


def test_set_codes():
    assert [code_language(c) for c in ("TDE-EN001", "TDE-G001", "TDE-001", "TDE-AE001", "TDE-ENSE1")] == [
        "EN", "DE", None, "AE", "EN"]
    assert set_prefix("tde-en001") == "TDE"


# ------------------------------------------------------------------------------ packs that differ


def test_packs_with_more_or_fewer_cards(world):
    opening = world.running_box(packs=3, cards=3)
    world.assign(card(1), card(2))
    world.openings.set_pack(opening, 1, actual_cards=2)  # it really had two
    now = progress(world, opening)
    assert (now.expected, now.cards_left, now.current_unit) == (8, 6, 2)
    world.assign(card(3), card(4), card(5))
    [extra] = world.assign(card(6), opening_id=opening, pack=2)
    assert "4 cards instead of 3" in extra.warnings[0]
    assert (progress(world, opening).expected, progress(world, opening).cards_left) == (9, 3)
    world.assign(card(7))
    world.openings.set_pack(opening, 3)  # two cards were not scanned
    now = progress(world, opening)
    assert (now.complete, now.cards_not_recorded, now.cards_left) == (True, 2, 0)
    assert decide(world, card(8)).decision == "none"
    world.openings.set_pack(opening, 3, closed=False)
    assert decide(world, card(8)).unit == 3
    with pytest.raises(ConflictError):
        world.openings.set_pack(opening, 4)
    with pytest.raises(ConflictError, match="has only 3 packs"):
        world.assign(card(9), opening_id=opening, pack=4)


def test_unknown_pack_size_is_counted_pack_by_pack(world):
    product_id = world.product(packs=2, cards=None)
    world.stock(product_id)
    opening = world.start(product_id, allow_unknown=True)
    world.assign(card(1), card(2), card(3))
    now = progress(world, opening)
    assert (now.current_unit, now.cards_left, now.expected) == (1, None, None)
    assert world.view(opening).result.recorded_cost == 600  # one of two packs started
    world.openings.set_pack(opening, 1, actual_cards=3)
    world.assign(card(4))
    assert world.view(opening).pulls[-1].unit == 2
    with pytest.raises(IncompleteOpening, match="unknown number of cards"):
        world.openings.finish(opening)


def test_a_hole_in_an_earlier_pack_is_filled_last(world):
    opening = world.running_box(packs=2, cards=2)
    world.assign(card(1), card(2), card(3))
    world.openings.release(["scan-1"])
    assert decide(world, card(4)).unit == 2
    world.assign(card(4))
    assert decide(world, card(5)).unit == 1
    world.assign(card(5))
    assert progress(world, opening).complete


# ------------------------------------------------------------------------------ fixed contents


def structure_deck(world, **more):
    fixed = [FixedCard(item=card(1, "TSD").item(), quantity=1), FixedCard(item=card(2, "TSD").item(), quantity=3)]
    product_id = world.products.create(ProductInput(name="Test Structure Deck", type="structure_deck",
                                                    set_codes=["TSD"], fixed_cards=fixed, **more)).result["id"]
    world.stock(product_id, 1, "10.00")
    return world.start(product_id)


def test_structure_deck_is_ticked_off_or_scanned(world):
    opening = structure_deck(world)
    assert world.assign(card(2, "TSD"))[0].pack == 0
    assert decide(world, card(3, "TSD")).decision == "none"  # not on the list
    world.openings.tick_fixed(opening, {"1": 1})
    with pytest.raises(ConflictError, match="only 1 left"):
        world.openings.tick_fixed(opening, {"1": 2})
    world.openings.tick_fixed(opening)
    assert progress(world, opening).complete and len(world.view(opening).pulls) == 4
    assert decide(world, card(2, "TSD")).decision == "none"
    world.openings.finish(opening)
    assert [p.assigned_by for p in world.view(opening).pulls].count("checklist") == 3
    assert sum(world.view(opening).costs.values()) == 1000


def test_a_german_deck_matches_the_same_list(world):
    opening = structure_deck(world)
    world.openings.change(opening, OpeningChange(language="DE"))
    assert decide(world, card(2, "TSD", "DE")).slot == "1"


def test_bonus_packs_and_promos(world):
    promo = [FixedCard(item=card(1, "TPR").item())]
    opening = world.running_box(name="Test Tin", type="tin", sets=("TDE", "TDF"), packs=2, cards=2, fixed_cards=promo)
    assert [r.pack for r in world.assign(card(1, "TPR"), card(5), card(6, "TDF"))] == [0, 1, 1]
    assert decide(world, card(1, "TPR")).decision == "none"
    assert progress(world, opening).expected == 5
    [odd] = world.assign(card(9, "TPR"), opening_id=opening, pack=0)  # another promo than listed
    assert "extra card" in " ".join(odd.warnings) and progress(world, opening).expected == 6


def test_deck_without_a_list_matches_by_set(world):
    opening = world.running_box(name="Deck", type="starter_deck", sets=("TSS",), packs=None, cards=None, fixed_count=2)
    world.assign(card(1, "TSS"), card(2, "TSS"))
    assert decide(world, card(3, "TSS")).decision == "none" and progress(world, opening).complete


# ------------------------------------------------------------------------------ corrections


def test_move_release_and_undo_take_count_and_cost_along(world):
    product_id = world.product(packs=1, cards=4)
    world.stock(product_id, 1, "4.00")
    world.stock(product_id, 1, "8.00", date="2026-12-02")
    cheap, dear = world.start(product_id), world.start(product_id)
    world.assign(card(1), card(2), opening_id=cheap)
    assert (world.view(cheap).result.recorded_cost, world.view(dear).result.recorded_cost) == (200, 0)
    world.openings.move(["scan-1", "scan-2"], dear)
    assert (world.view(cheap).result.recorded_cost, world.view(dear).result.recorded_cost) == (0, 400)
    assert {p.assigned_by for p in world.view(dear).pulls} == {"owner"}
    world.ledger.undo()
    assert len(world.view(cheap).pulls) == 2
    world.openings.release(["scan-1", "scan-2"])
    assert world.view(cheap).result.unopened_cost == 400
    with pytest.raises(NotFoundError):
        world.openings.release(["scan-1"])
    assert world.assign(card(1), opening_id=dear)[0].status == "assigned"


def test_a_wrongly_read_card_can_be_corrected(world):
    world.prices.cents = {"1001": 100, "1002": 900}
    opening = world.running_box()
    world.assign(card(1))
    pull = world.view(opening).pulls[0].id
    world.openings.correct_card(pull, card=card(2))
    [fixed] = world.view(opening).pulls
    assert fixed.id == pull and fixed.item.info["set_code"] == "TDE-EN002" and fixed.valuation.amount == 900
    assert "does not look like" in world.openings.correct_card(pull, card=card(1, "XYZ")).warnings[0]
    world.openings.correct_card(pull, value="1.23")
    world.openings.correct_card(pull, card=card(1))  # the owner's value stays
    assert world.view(opening).pulls[0].valuation.amount == 123


def test_releasing_a_sold_card_makes_the_cost_of_that_sale_unknown(world):
    opening = world.running_box(packs=1, cards=2)
    world.assign(card(1), card(2))
    world.openings.finish(opening)
    sale = world.ledger.record(tx("sell", {"item": card(1).item(), "quantity": 1, "amount": "9.00"},
                                  date="2026-12-20")).result["id"]
    assert world.ledger.book().movements[0].cost == 600
    result = world.openings.release(["scan-1"])
    assert "cost of that sale is now unknown" in result.warnings[0]
    assert world.ledger.get(sale).lines[0].unknown_quantity == 1
    assert world.ledger.book().movements[0].cost is None
    world.ledger.undo()
    assert world.ledger.book().movements[0].cost == 600


# ------------------------------------------------------------------------------ cost, calculated by hand


def test_cost_while_running_and_after_finishing_early(world):
    # Box 12.00 with 3 packs of 4. Opening-day values 5.00, 1.00 and 0.30.
    world.prices.cents = {"1001": 500, "1002": 100, "1003": 30}
    opening = world.running_box()
    world.assign(card(1), card(2), card(3))

    # Running: 3 of 12 cards carry 3.00, spread 500 : 100 : 30; 9.00 stays with the rest.
    view = world.view(opening)
    assert list(view.costs.values()) == [238, 48, 14]
    assert (view.result.unopened_cost, view.result.provisional) == (900, True)

    with pytest.raises(IncompleteOpening) as error:
        world.openings.finish(opening)
    assert (error.value.packs, error.value.cards) == (2, 1)
    world.openings.finish(opening, accept_unrecorded=True, date="2026-12-20")

    # Finished: two of three packs were never recorded and keep 8.00. The missing card of pack 1
    # counts with the median value 1.00, so 4.00 is spread 500 : 100 : 30 : 100.
    view = world.view(opening)
    assert list(view.costs.values()) == [274, 55, 16]
    assert (view.result.unopened_cost, view.result.unrecorded_cost, view.result.unrecorded_cards) == (800, 55, 1)
    assert not view.result.provisional

    # A correction afterwards settles again: one card less recorded, one more not recorded.
    world.openings.release(["scan-3"])
    view = world.view(opening)
    # Median of 5.00 and 1.00 is the lower one: 500 : 100 : 2 x 100 over 4.00.
    assert list(view.costs.values()) == [250, 50] and view.result.unrecorded_cost == 100


def test_cards_without_a_price_count_with_the_median(world):
    world.prices.cents = {"1001": 700, "1002": 200, "1003": 100}
    opening = world.running_box(packs=1, cards=4)
    world.assign(card(1), card(2), card(3), card(4))
    world.openings.finish(opening)
    # 700 : 200 : 100 : 200 of 12.00
    assert list(world.view(opening).costs.values()) == [700, 200, 100, 200]
    assert world.view(opening).result.unpriced_cards == 1
    world.openings.change(opening, OpeningChange(method="equal"))
    assert list(world.view(opening).costs.values()) == [300] * 4


def test_unknown_box_cost_stays_unknown_until_entered(world):
    product_id = world.product(packs=1, cards=1)
    bought = world.stock(product_id, 1, None)
    opening = world.start(product_id)
    world.assign(card(1))
    assert list(world.view(opening).costs.values()) == [None]
    old = world.ledger.get(bought).lines[0]
    world.ledger.update(bought, tx("adjust", {"id": "1", "item": old.item, "quantity": 1, "amount": "7.00",
                                              "reason": "opening_balance"}))
    assert list(world.view(opening).costs.values()) == [700]


def test_opening_day_values_are_frozen(world):
    world.prices.cents = {"1001": 500}
    opening = world.running_box()
    world.assign(card(1))
    assert world.prices.asked == [(card(1).item().key, "2026-12-05")]  # the opening day, not today
    world.prices.cents = {"1001": 9999}
    world.assign(card(2))
    kept = world.view(opening).pulls[0].valuation
    assert (kept.amount, kept.rule, kept.sources[0]["source"]) == (500, "test-1", "fictional")


# ------------------------------------------------------------------------------ prices


def test_price_combines_sources_and_says_how_sure_it_is(tmp_path):
    store = PriceHistoryStore(path=str(tmp_path / "p.json"), legacy_daily_path=str(tmp_path / "a"),
                              legacy_offers_path=str(tmp_path / "b"))
    item = card(1).item()
    subject = {"kind": "variant", "card_id": "1001", "variant_id": item.info["variant_id"]}

    def add(source, price, day, **more):
        store.add_points([{"subject": subject, "source": source, "currency": "EUR", "price_type": "trend",
                           "observed_at": day, "price": price, **more}])

    prices = HistoryPrices(lambda: store)
    assert (prices.quote(item, "2026-12-10").amount, prices.quote(item, "2026-12-10").confidence) == (None, "none")
    store.add_points([{"subject": {"kind": "card", "card_id": "1001"}, "source": "manual", "currency": "EUR",
                       "price_type": "trend", "observed_at": "2026-12-10", "price": 1.5}])
    general = prices.quote(item, "2026-12-10")
    assert (general.amount, general.confidence) == (150, "low") and "in general" in general.notes[0]
    add("cardmarket-priceguide", 2.0, "2026-12-08")
    assert prices.quote(item, "2026-12-10").confidence == "medium"
    add("manual", 2.4, "2026-12-09")
    add("cardmarket-purchase", 99, "2026-12-09", price_type="purchase")
    both = prices.quote(item, "2026-12-10")
    assert (both.amount, both.low, both.high, both.confidence, both.rule) == (200, 200, 240, "high", "history-1")
    assert [s["source"] for s in both.sources] == ["cardmarket-priceguide", "manual"]
    assert prices.quote(item, "2026-12-07").amount is None or prices.quote(item, "2026-12-07").confidence == "low"
    old = prices.quote(item, "2026-12-25")
    assert old.confidence == "low" and "Oldest price" in old.notes[0]
    assert prices.quote(item, "2027-03-01").amount is None


def test_suggest_never_writes(world):
    world.running_box()
    size = len(world.ledger.journal.operations)
    decide(world, card(1))
    assert len(world.ledger.journal.operations) == size


def test_place_reports_the_reason_for_an_unfit_card(world):
    opening = world.running_box()
    state = matching.OpeningState.build(world.ledger.get(opening), [])
    assert matching.place(state, card(1, "XYZ")) == (None, None, "It does not contain cards of XYZ.")
