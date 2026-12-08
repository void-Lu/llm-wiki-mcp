# Database Guidelines

## SQLite ownership

`engine.index.IndexStore` is the sole owner of the `active.sqlite3`, `raw.sqlite3`, and `archive.sqlite3` projections. Markdown pages, Raw snapshots and validated archive bundles remain authoritative. Each database can be rebuilt from its physical source scope.

All projections use `PRAGMA user_version=3`. Read snapshots require version 3 and the complete required column set, including `pages.distilled`; a snapshot rejects mismatched or incomplete databases without writing. An explicit index publish/update rebuilds known versions 0–5 and incomplete version-3 projections from their Markdown or archive sources. Unknown future versions are rejected.

Read/status operations do not create directories, databases, tables or sidecars. Rebuild and writes use the Vault lock and close connections before replacing a database, which is required on Windows. Active-scope retrieval uses strict content SHA256 freshness so edits with restored timestamps remain visible. Raw-scope retrieval uses a metadata fingerprint of eligible relative paths, sizes and modification times to avoid rereading large source trees; raw status, update and recovery retain strict content validation. Metadata-only raw freshness can miss content edits whose size and timestamp are both restored, so use strict status/update validation when that guarantee is required.

`bulk-import --mode index-first --no-copy` indexes Markdown already under the Vault's `raw/` tree in one SQLite transaction. External source trees must be copied into `raw/sources/projects/<project>/` or `raw/sources/references/`. The raw projection stores signed 64-bit SimHash values for four-band near-duplicate filtering and a derived `distilled` marker. Recall-only hit counts and `PROMOTE_HINT` values live in a bounded process-local LRU and do not write to the Vault.

`lint` reads active Markdown directly and never opens or repairs SQLite. Its five-band SimHash candidate index has no false negatives for Hamming distance at most four; an exact Hamming check filters candidates.

Page writes commit facts before projecting indexes. A projection failure is reported as pending and replayable; it must not be represented as a failed page write or repaired by deleting SQLite state. The operation log stores safe metadata and de-duplicates `(operation_id, stage)`.

Anchors: `src/engine/index.py`, `src/engine/store.py`, `src/engine/files.py`, `tests/engine/test_core.py`.
