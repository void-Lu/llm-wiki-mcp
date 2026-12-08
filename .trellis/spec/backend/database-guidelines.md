# Database Guidelines

## SQLite ownership

`engine.index.IndexStore` is the sole owner of the `active.sqlite3`, `raw.sqlite3`, and `archive.sqlite3` projections. Markdown pages, Raw snapshots and validated archive bundles remain authoritative. Each database can be rebuilt from its physical source scope.

Read/status operations do not create directories, databases, tables or sidecars. Rebuild and writes use the Vault lock and close connections before replacing a database, which is required on Windows. File freshness hashes every eligible file after checking its metadata and path. Rehashing unchanged-size/mtime files is required to detect content edits whose timestamps were restored, so metadata cannot safely skip those reads. A Windows local-temp run over 8,854 synthetic 1 KiB files took 0.714 seconds; this is an environment-specific reference, not a production Vault benchmark. Freshness cost is linear in eligible files and bytes read, and the full read is retained for the content-change guarantee.

Page writes commit facts before projecting indexes. A projection failure is reported as pending and replayable; it must not be represented as a failed page write or repaired by deleting SQLite state. The operation log stores safe metadata and de-duplicates `(operation_id, stage)`.

Anchors: `src/engine/index.py`, `src/engine/store.py`, `src/engine/files.py`, `tests/engine/test_core.py`.
