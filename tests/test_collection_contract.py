import unittest

from src.core.models import ApiCard, Collection
from src.core.utils import generate_variant_id
from src.services.collection_editor import CollectionEditor


class CollectionContractTests(unittest.TestCase):
    def setUp(self):
        self.col = Collection(name="test")
        self.card = ApiCard(id=123, name="Test Card", type="Effect Monster",
                            frameType="effect", desc="Reference metadata")
        self.args = dict(collection=self.col, api_card=self.card, set_code="LOB-EN001",
                         rarity="Ultra Rare", language="EN", condition="Near Mint",
                         first_edition=False, image_id=123)

    def add(self, quantity=1, **overrides):
        return CollectionEditor.apply_change(**(self.args | dict(quantity=quantity,
                                              mode="ADD") | overrides))

    def test_same_entry_merges_distinct_printings_and_locations_remain_distinct(self):
        self.add()
        self.add(2)
        self.add(image_id=124)
        self.add(storage_location="Binder")
        self.assertEqual(len(self.col.cards), 1)
        variants = self.col.cards[0].variants
        self.assertEqual(len(variants), 2)
        self.assertNotEqual(variants[0].variant_id, variants[1].variant_id)
        self.assertEqual(len(variants[0].entries), 2)
        self.assertEqual(variants[0].entries[0].quantity, 3)
        self.assertEqual(self.col.total_cards, 5)
        self.assertEqual(variants[0].variant_id, generate_variant_id(123, "LOB-EN001",
                                                                  "Ultra Rare", 123))

    def test_remove_cleans_empty_parents(self):
        self.add()
        self.add(-1)
        self.assertEqual(self.col.cards, [])

    def test_move_checks_availability_and_preserves_total(self):
        self.add(2)
        original = self.col.model_dump()
        move = self.args | dict(from_storage=None, to_storage="Binder")
        self.assertFalse(CollectionEditor.move_card(**move, quantity=3))
        self.assertEqual(self.col.model_dump(), original)
        self.assertTrue(CollectionEditor.move_card(**move, quantity=1))
        self.assertEqual(self.col.total_cards, 2)
        self.assertEqual({e.storage_location: e.quantity
                          for e in self.col.cards[0].variants[0].entries},
                         {None: 1, "Binder": 1})

    def test_collection_round_trip_excludes_reference_metadata(self):
        self.add()
        payload = self.col.model_dump_json()
        self.assertNotIn("Reference metadata", payload)
        self.assertNotIn("card_images", payload)
        self.assertEqual(Collection.model_validate_json(payload), self.col)


if __name__ == "__main__":
    unittest.main()
