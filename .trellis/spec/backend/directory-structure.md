# v2 Backend Directory Structure

## Package layout

```text
src/
├── app/          # five-tool MCP server and CLI, including bulk-import and lint
├── archive/      # v1 archive manifest/model readers retained by the engine
├── common/       # public privacy projection and shared runtime helpers
├── engine/       # filesystem, Markdown, mutation, reorganization, indexing, search, bulk, lint and archive owners
├── eval/         # read-only stdio evaluation runner
├── retrieval/    # shared graph, lexical, filter, and evaluation-schema primitives
├── runtime/      # configuration, platform paths and build provenance
└── wiki/         # wikilink parsing shared by graph indexing
```

`wiki/` and `archive/` contain only format primitives still consumed by the v2 engine. The v1 page mutation, repair, migration, catalog and raw-replacement implementations are retired. New product behavior belongs under `engine/` or its public adapter, not in a legacy compatibility layer.

Every importable directory has an `__init__.py`. `pyproject.toml` discovers packages from `src/`; the plugin wheel whitelist is derived from these real packages.

## Ownership

- `app/server.py` owns the MCP schema, strict request validation, timeout boundary and public error projection.
- `app/cli.py` owns init, config, index administration, `bulk-import`, `lint`, eval, archive administration and pending-commit recovery.
- `engine/store.py` owns write preflight, locking, commit, recovery, operation receipts and projection scheduling.
- `engine/reorganize.py` owns deterministic page moves, merges and full-vault link rewriting.
- `engine/markdown.py` owns page and Fact parsing/rendering. `engine/files.py` owns safe paths, atomic staging and vault locking.
- `engine/index.py` owns the schema version 3 SQLite projections; `engine/search.py` owns recall and exact reads.
- `engine/bulk.py` owns raw Markdown index-first import and offline distillation; `engine/lint.py` owns read-only Vault health checks.
- `engine/archive.py` validates the existing `archives/bundles/YYYY/MM/<id>/manifest.yaml` format.
- `eval/bench.py` evaluates the v2 stdio surface. It reads prebuilt indexes and never mutates the measured Vault.

## Validation

The v2 public surface and behavior anchors are `src/app/server.py`, `src/app/cli.py`, `src/engine/store.py`, `src/engine/index.py`, `src/engine/search.py`, `src/engine/bulk.py`, `src/engine/lint.py`, `src/engine/archive.py`, `tests/app/test_v2_boundary.py`, `tests/engine/test_core.py`, `tests/engine/test_bulk.py`, and `tests/engine/test_lint.py`. Run pytest, Ruff, mypy, the spec linter and an isolated wheel import after package-boundary changes.
