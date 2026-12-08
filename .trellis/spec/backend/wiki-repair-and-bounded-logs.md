# Pending Commit Recovery and Operation Audit

## Commit boundary

Markdown and Raw bytes are authoritative. The engine preflights the complete operation batch under a Vault lock, stages files beside their targets, writes `.llm-wiki/pending-commit.json`, and atomically replaces each file. Only after the fact commit does it update the active/raw/archive projections and append operation audit records to `.llm-wiki/ops.jsonl`.

## Recovery

For every staged target, recovery compares the actual bytes with the recorded base and intended hashes. Base means the write did not land; intended means it landed; any third hash is an external edit and blocks automatic overwrite. Replaying recovery twice is safe. Readers and index rebuilds must stop while an unresolved pending commit exists.

The CLI `recover` command is the administrative entry point. MCP writes do not expose a repair tool or silently rebuild an index. A committed fact with an incomplete projection returns an error (`status=recovery_pending`, `projection_state=pending`, `code=projection_repair_required` or the underlying engine error code) rather than reporting `committed`; rerunning the same request replays that pending error until recovery finishes.

## Audit

`ops.jsonl` records safe operation IDs, stage names, hashes and state. `(operation_id, stage)` is exactly-once. The audit log is metadata, not a content backup and not the fact source.

## Invariants and tests

- Do not delete pending manifests, audit logs, WAL or SHM files to clear a failure.
- Pre-commit failure preserves old bytes; failure after a replace recovers to the intended bytes or blocks on a third hash.
- Preserve real v1 archive bundles and attachment hashes through index rebuild and restore.
- Tests cover interrupted multi-file commit, replay, third-hash protection, archive restore and unchanged source fixtures.

Anchors: `src/engine/store.py`, `src/engine/files.py`, `src/engine/archive.py`, `tests/engine/test_core.py`.
