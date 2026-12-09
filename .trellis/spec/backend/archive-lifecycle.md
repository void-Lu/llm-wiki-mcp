# Archive Lifecycle

## Data contract

Archive bundles remain the source of truth at `archives/bundles/YYYY/MM/<archive_id>/manifest.yaml`. A bundle contains a schema-v1 manifest, every archived page and any binary attachments. Rebuild, read and restore validate the manifest and every member hash before projecting or writing files.

The v2 engine preserves readable v1 bundles and page IDs. Archive and restore are `wiki_upsert` lifecycle operations with CAS and explicit confirmation when required. Purge remains a separately authorized CLI/admin action. Index state is rebuildable and never determines whether an archive is recoverable.

Interrupted multi-file work follows the pending-commit contract in [Wiki Recovery](./wiki-repair-and-bounded-logs.md); a third hash means an outside edit and blocks automatic replacement.

Anchors: `src/engine/archive.py`, `src/engine/store.py`, `src/archive/archive_manifest.py`, `src/archive/archive_models.py`, `tests/engine/test_core.py`.
