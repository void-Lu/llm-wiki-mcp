# Database Guidelines

## SQLite ownership

`engine.index.IndexStore` is the sole owner of the `active.sqlite3`, `raw.sqlite3`, and `archive.sqlite3` projections. Markdown pages, Raw snapshots and validated archive bundles remain authoritative. Each database can be rebuilt from its physical source scope.

All projections use `PRAGMA user_version=3`. Read snapshots require version 3 and the complete required column set, including `pages.distilled`; a snapshot rejects mismatched or incomplete databases without writing. An explicit index publish/update rebuilds known versions 0–5 and incomplete version-3 projections from their Markdown or archive sources. Unknown future versions are rejected.

Read/status operations do not create directories, databases or tables. A non-immutable read-only WAL connection may materialize SQLite `-shm` and empty `-wal` runtime sidecars; a non-empty WAL can contain committed database state and must be preserved. Read snapshots release their transaction after each request, and `IndexStore.close()` releases handles before replacement or Windows cleanup. Rebuild and writes use the Vault lock and close their own connections before replacing a database. Direct `SearchEngine` construction defaults to `content_hash`; active-scope checks remain strict, while raw recall uses metadata fingerprints for query latency. `wiki_list(include_status=true)` uses `content_hash` for active/archive freshness and `metadata_fast` for raw freshness, so checking raw freshness avoids a full content scan. The stdio MCP server uses `data_version` when `retrieval.freshness_mode` is not explicitly configured; its hot cache is keyed by the persisted index fingerprint and write epoch. External Markdown edits made without an index write or rebuild do not invalidate that hot cache. `metadata_fast` has a five-second cache, can delay detection of ordinary external edits until the cache expires, and can miss same-size edits with restored timestamps even after rescanning; `data_version` can miss external Markdown edits until the index is written or rebuilt. Raw index update and recovery retain strict content validation.

`bulk-import --mode index-first --no-copy` indexes Markdown already under the Vault's `raw/` tree in one SQLite transaction. External source trees must be copied into `raw/sources/projects/<project>/` or `raw/sources/references/`. The raw projection stores signed 64-bit SimHash values for four-band near-duplicate filtering and a derived `distilled` marker. Recall-only hit counts and `PROMOTE_HINT` values live in a bounded process-local LRU and do not write to the Vault.

`lint` reads active Markdown directly and never opens or repairs SQLite. Its five-band SimHash candidate index has no false negatives for Hamming distance at most four; an exact Hamming check filters candidates.

Page writes commit facts before projecting indexes. A projection failure is reported as pending and replayable; it must not be represented as a failed page write or repaired by deleting SQLite state. The operation log stores safe metadata and de-duplicates `(operation_id, stage)`.

Anchors: `src/engine/index.py`, `src/engine/store.py`, `src/engine/files.py`, `tests/engine/test_core.py`.
