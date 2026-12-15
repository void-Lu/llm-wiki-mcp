---
status: accepted
date: 2026-12-14
---

# Registered Raw directory mirrors

## Context

Raw sources normally preserve immutable versions because pages and Facts can cite exact paths and hashes. A complete crawler export also needs a controlled way to keep one dedicated Raw subtree current while retaining review gates for active pages and archives.

## Decision

- Add a local `raw sync` CLI for complete Markdown trees and complete manifest-backed crawler exports. The MCP tool set remains unchanged, and crawler output is read-only input.
- Register only `raw/sources/file/<directory-name>`. Preview binds source identity, the full target baseline, source hashes, references, and exact file operations. Apply recomputes these facts under the Vault lock.
- Require explicit adoption for a non-empty target. Cleanup is limited to manifest and retired paths proven by the crawler metadata. A validated old crawler snapshot may supply the adoption baseline when the crawler has already advanced; unknown files remain a hard conflict.
- Keep Raw snapshots immutable outside the registered subtree. Store rejects other writes, archive, and restore operations that overlap a managed mirror. Active Wiki references protect old bytes unless a reviewed `--rebind` is supplied. Archive dependency scanning is skipped by default and reported as `archive_references_skipped: true`; `--check-archive-references` restores strict checks, while `--ignore-archive-references` remains a compatibility alias.
- Restore remains available if an archived page references a missing old Raw path. The plan reports `missing_raw_dependencies`, adds `review_required: true` to affected restored pages, and returns the flagged page paths.
- Manifest profile accepts `_url_paths.json` as an optional `manifest_schema: 1` path and body-hash map, plus optional `moved_from` and `body_sha256` fields in crawler manifests. Older snapshots remain valid.
- Publish through the existing pending and recovery state machine. Rebuild and verify the Raw index once after file changes. Keep one generation of undo metadata in `current.json` and the prior bytes in a separate hash-verified archive under `.llm-wiki/raw-sync/`.
- Return the standard public error envelope. A recovery-pending result names the failed stage and says disk files may already have changed.

## Consequences

The dedicated mirror path can follow a complete source export while ordinary Raw ingestion retains append-only behavior. Operators review every planned change, and external source references remain protected. A damaged or stale Raw index requires an explicit `index build --scope raw`.

## Anchors

`src/engine/raw_sync.py`, `src/engine/crawler_manifest.py`, `src/engine/store.py`, `src/engine/index.py`, `tests/engine/test_raw_sync.py`, `tests/app/test_cli.py`.
