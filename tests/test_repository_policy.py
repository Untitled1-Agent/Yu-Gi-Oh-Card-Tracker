import unittest
import tempfile
from pathlib import Path

from scripts.check_repository_policy import check_source, forbidden_paths, tracked_paths


class RepositoryPolicyTests(unittest.TestCase):
    def assert_rule(self, path, source, rule):
        self.assertTrue(any(rule in item for item in check_source(path, source)),
                        (source, rule))

    def test_core_boundary(self):
        for source in ("from nicegui import ui", "import nicegui as ng",
                       "from src import ui", "from .. import ui",
                       "from ..ui import theme"):
            with self.subTest(source=source):
                self.assert_rule("src/core/models.py", source, "CORE001")
        self.assertEqual(check_source("src/core/models.py", "from pydantic import BaseModel"), [])

    def test_scanner_boundary(self):
        for source in ("from nicegui import ui", "import nicegui.ui as ui",
                       "from src.ui import scan", "from ... import ui"):
            self.assert_rule("src/services/scanner/manager.py", source, "SCAN001")
        self.assertEqual(check_source("src/services/scanner/manager.py",
                                      "from nicegui import run"), [])

    def test_inventory_mutations(self):
        for source in ("col.cards.append(card)", "col.cards = []", "col.cards[0] = card",
                       "del col.cards[:]", "col.cards += [card]", "col.cards.clear()",
                       "(col.cards, other) = pair", "col.cards[0:1].extend(cards)"):
            with self.subTest(source=source):
                self.assert_rule("src/ui/collection.py", source, "INV001")
        for source in ("cards = col.cards", "for card in col.cards: pass",
                       "CollectionEditor.apply_change(col, card)",
                       "x = col.cards[0]", "cards.append(card)"):
            self.assertEqual(check_source("src/ui/collection.py", source), [])
        self.assertEqual(check_source("src/services/collection_editor.py",
                                      "col.cards.append(card)"), [])

    def test_collection_io(self):
        self.assert_rule("src/ui/storage.py", "persistence.load_collection(name)", "IO001")
        self.assert_rule("src/ui/storage.py",
                         "from src.core.persistence import persistence as p\np.save_collection(col, name)",
                         "IO001")
        self.assertEqual(check_source("src/ui/storage.py",
                                      "async def f():\n    await run.io_bound(persistence.save_collection, col, name)"), [])

    def test_history_free_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for path in ("src/ui/page.py", "docs/plans/draft.md", "data/plans/user.json",
                         ".venv/lib/archives/module.py", "src/ui/__pycache__/page.pyc"):
                file = root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("test", encoding="utf-8")
            self.assertEqual(tracked_paths(root), ["docs/plans/draft.md", "src/ui/page.py"])
            self.assertEqual(forbidden_paths(tracked_paths(root)), ["docs/plans/draft.md"])

    def test_plan_archive_paths(self):
        banned = ["plans/a.md", "docs/archive/a.txt", ".plans/one", "nested/ARCHIVES/x"]
        self.assertEqual(forbidden_paths(banned + ["docs/Architecture.md", "src/planner.py",
                                                 "docs/archive.md", "tests/test_plan.py"]), banned)


if __name__ == "__main__":
    unittest.main()
