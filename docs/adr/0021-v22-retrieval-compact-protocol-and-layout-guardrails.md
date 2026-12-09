---
status: accepted
date: 2026-12-09
---

# Entity layout guardrails and read-only lint repair plans

## Context

The Vault contains established pages under `wiki/global/`, nested `wiki/concepts/<domain>/`, and nested project directories. New pages also need predictable entity categories, while lint findings need actionable drafts that never mutate a Vault implicitly.

## Decision

- Configure permitted entity folders with optional `vaults.<name>.layout.entity_categories`. The default is `shared-specs`, `systems`, `tools`, `vendors`, and `people`; `shared-specs` is always retained and remains exclusively managed by `wiki_spec`.
- New pages without a project or explicit path go to `wiki/entities/systems/` by default. A configured or already existing entity category can be used directly. Creating a new, unregistered category requires a confirmation plan that reports the known categories.
- Detect a normalized title, alias, or Fact entity already present in a different entity category and return a high-confidence duplicate conflict plan. No category or duplicate warning silently creates a second entity.
- Keep established `wiki/global/`, `wiki/concepts/<domain>/`, and nested `wiki/projects/<project>/` pages readable and writable in place. `init` creates the standard entity and legacy skeleton directories but never creates `wiki/_index.md`.
- `lint --emit-repair-plan` remains read-only and adds layout warnings plus reviewable `wiki_upsert` drafts for deterministic findings. Fact conflicts and contradiction edges require human arbitration. An optional `--out` report path must resolve outside the Vault.
- Keep package version, lockfile, and all five host plugin manifests synchronized at `2.2.0`. The MCP initialize instructions and host digest remain byte-identical and within their size limits.
- Provide `wiki_recall` in `compact` and `json` formats. Compact is the default, uses a bounded response budget, and returns concise hit rows; JSON keeps structured hit fields. Both formats pass through the public privacy projector and retain the vault-relative path scope.
- Normalize only the documented, safe parameter aliases. Conflicting values fail with a generic error that names only the parameters in the conflicting group; unknown parameters remain rejected by the strict schema.
- Expose the approved `--profile core|full` server boundary. The core profile keeps recall, get, and the bounded upsert operations; full retains the complete tool set.
- Reuse SQLite read connections only in WAL mode with `mode=ro`; do not use `immutable=1`. Each snapshot owns a short `BEGIN`/`ROLLBACK` transaction. Recycle connections when the database inode or journal mode changes or recovery is pending, and close idle handles before replacement.
- Default active-scope freshness to `content_hash`; `metadata_fast` is an explicit performance tradeoff that can miss same-size edits with restored timestamps. Raw recall uses a metadata fingerprint, while raw status, update, and recovery retain strict content validation.

## Consequences

New notes have a stable entity destination, while existing Vault organization remains usable. Operators can review repair drafts and explicitly apply them through the existing confirmation boundary. The Vault remains the source of truth; lint does not change Markdown or rebuild indexes.

## Supersession

This ADR supersedes ADR-0020's default destination for newly created ordinary pages. ADR-0020's nested-page compatibility and deterministic move/merge rules remain in force.
