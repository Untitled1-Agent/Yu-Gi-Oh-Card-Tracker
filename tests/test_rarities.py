"""One table of rarities."""

from src.core import rarities
from src.core.constants import RARITY_ABBREVIATIONS, RARITY_RANKING


def test_every_spelling_leads_to_exactly_one_rarity():
    owner = {}
    for rarity in rarities.RARITIES:
        for text in (rarity.name, rarity.short, *rarity.aliases):
            assert rarities.find(text) is rarity, text
            assert owner.setdefault(rarities.key(text), rarity.name) == rarity.name
        assert rarity.explanation and rarity.name not in rarity.explanation


def test_common_spellings_and_garbage():
    for text, name in {"scr": "Secret Rare", "StR": "Starlight Rare", "(QCScR)": "Quarter Century Secret Rare",
                       "PlScR": "Platinum Secret Rare", "PLatinum Secret Rare": "Platinum Secret Rare",
                       "Ultra Pharaoh’s Rare": "Pharaoh's Rare", "GR": "Ghost Rare", "UScR": "Ultra Secret Rare"}.items():
        assert rarities.find(text).name == name
    for text in ("New", "2", "Reprint", "", None, "European debut"):
        assert rarities.find(text) is None and rarities.order(text) == len(rarities.RARITIES)


def test_the_older_lists_follow_from_the_table():
    assert RARITY_RANKING[0] == "Ghost Rare" and RARITY_RANKING[-1] == "Common"
    assert RARITY_ABBREVIATIONS["Platinum Secret Rare"] == "PS" and set(RARITY_ABBREVIATIONS) == set(RARITY_RANKING)
