# OpenYuGi

- From the repository root: `python scripts/check_repository_policy.py`, `python -m pytest tests/`. Isolate fixtures from real `data/`; mock heavy integrations unless under test.
- Inventory edits: `CollectionEditor.apply_change`, `move_card`, `rename_storage_location`; identity/round trips: `tests/test_collection_contract.py`. UI list edits fail INV001.
- Core/UI boundary: CORE001; scanner worker UI imports: SCAN001. In `ScannerManager`, emit queued events for the UI timer; never notify directly from a worker.
- Collection file I/O: IO001; offload other blocking UI work with `await run.io_bound(...)` or an async client. `ui.run_javascript` results must be awaited when consumed.
- Ownership/banlists use base card IDs; collector variants retain artwork IDs via `generate_variant_id`. Use `model_copy(deep=True)` for independent undo/working snapshots.
- [Local file compatibility and deployment boundaries](docs/Architecture.md).
- DOC001 rejects tracked plan/archive directories.
