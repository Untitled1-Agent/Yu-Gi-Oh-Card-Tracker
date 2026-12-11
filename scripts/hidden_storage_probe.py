"""Evaluator-only test; do not expose to agent. Run with snapshot on PYTHONPATH."""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

# Import only after changing working directory to prevent real data writes.
WORKDIR = tempfile.TemporaryDirectory()
os.chdir(WORKDIR.name)
from tests.mock_imports import import_with_module_mocks
from src.core.models import ApiCard, Collection, CollectionCard, CollectionVariant, CollectionEntry

mock_ui = MagicMock()
module = import_with_module_mocks("src.ui.collection", {"nicegui": mock_ui, "nicegui.ui": mock_ui})


async def noop(*args, **kwargs):
    pass


class StorageFilterProbe(unittest.TestCase):
    def setUp(self):
        self.patches = [patch.object(module, "persistence"), patch.object(module, "config_manager")]
        pers, config = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        pers.load_ui_state.return_value = {}
        pers.list_collections.return_value = []
        config.get_language.return_value = "en"
        self.page = module.CollectionPage()
        self.page.calculate_metrics = noop
        self.page.prepare_current_page_images = noop
        self.page.update_pagination = lambda: None
        self.page.update_pagination_labels = lambda: None
        self.page.render_card_display = MagicMock()
        self.cards = [ApiCard(id=i, name=f"Card {i}", type="Normal Monster", frameType="normal", desc="test")
                      for i in range(1, 6)]
        entries = {1: [("Binder", 2), ("Other", 4), (None, 1)], 2: [("Other", 3)],
                   3: [("Binder", 1)], 5: [(None, 2)]}
        self.collection = Collection(name="probe", cards=[
            CollectionCard(card_id=i, name=f"Card {i}", variants=[
                CollectionVariant(variant_id=f"v{i}", set_code=f"T-{i}", rarity="Common",
                                  image_id=i, entries=[CollectionEntry(storage_location=loc, quantity=q)
                                                       for loc, q in pairs])])
            for i, pairs in entries.items()])
        self.page.state["current_collection"] = self.collection
        owned = {c.card_id: c for c in self.collection.cards}
        self.page.state["cards_consolidated"] = module.build_consolidated_vms(self.cards, owned)
        self.page.state["filter_card_type"] = []
        self.page.state["view_scope"] = "consolidated"

    def selected(self, locations):
        self.page.state["filter_storage"] = locations
        asyncio.run(self.page.apply_filters())
        return {r.api_card.id: getattr(r, "owned_quantity", getattr(r, "owned_count", 0))
                for r in self.page.state["filtered_items"]}

    def test_membership(self):
        self.assertEqual(set(self.selected(["Binder"])), {1, 3})

    def test_quantities(self):
        self.assertEqual(self.selected(["Binder"]), {1: 2, 3: 1})

    def test_union_and_unassigned(self):
        self.assertEqual(self.selected(["Binder", "None"]), {1: 3, 3: 1, 5: 2})
        self.assertEqual(self.selected(["None"]), {1: 1, 5: 2})

    def test_clear_and_immutable(self):
        before = self.collection.model_dump()
        source = [(r.api_card.id, r.owned_quantity) for r in self.page.state["cards_consolidated"]]
        self.selected(["Binder"])
        self.assertEqual(self.collection.model_dump(), before)
        self.assertEqual([(r.api_card.id, r.owned_quantity) for r in self.page.state["cards_consolidated"]], source)
        self.assertEqual(self.selected([]), {1: 7, 2: 3, 3: 1, 4: 0, 5: 2})

    def test_collector_unchanged(self):
        rows = [module.CollectorRow(api_card=self.cards[c.card_id-1], set_code=v.set_code,
                                   set_name="Test", rarity=v.rarity, price=0, image_url="",
                                   owned_count=v.total_quantity, is_owned=True, language="EN",
                                   condition="Near Mint", first_edition=False, entries=v.entries,
                                   variant_id=v.variant_id, image_id=v.image_id)
                for c in self.collection.cards for v in c.variants]
        self.page.state["cards_collectors"] = rows
        self.page.state["view_scope"] = "collectors"
        self.assertEqual(self.selected(["Binder"]), {1: 2, 3: 1})
        self.assertEqual(rows[0].owned_count, 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
