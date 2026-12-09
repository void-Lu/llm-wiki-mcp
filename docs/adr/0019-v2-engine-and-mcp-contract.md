---
status: accepted
date: 2026-12-08
---

# v2 unified engine, five MCP tools, and flat destinations for new pages

## Revision (2026-12-09)

The ordinary-page destination rule below is superseded by [ADR-0020](./0020-flexible-wiki-subdirectories-and-page-reorganization.md). The five-tool MCP surface, Vault ownership, confirmation, recovery, archive, and provenance contracts remain active.

## Context

The v1 server exposed eleven tools backed by overlapping page mutation, repair, archive, and retrieval owners. Their state and projection rules were duplicated across SQLite stores and filesystem helpers. New pages also accumulated under nested legacy directories, which made routing and enumeration harder to reason about. The v2 migration builds one engine over the existing Markdown and archive formats.

## Decision

- Expose exactly `wiki_recall`, `wiki_get`, `wiki_upsert`, `wiki_list`, and `wiki_spec`. The mapping from each retired v1 tool is maintained in the README migration table.
- Run conflict-free operations through one `wiki_upsert` request. The Store performs locked preflight, CAS, commit, projections, and replay receipt as one operation. It refuses protected-field changes, source removal, incompatible fact values, destructive shrinkage, and high-confidence duplicates before any facts are written. Operations that require human confirmation return a plan bound to the exact change; confirmation does not bypass a hard conflict.
- Keep Markdown, Raw bytes, and validated archive bundles as the sources of truth. One `IndexStore` projects them into `active.sqlite3`, `raw.sqlite3`, and `archive.sqlite3`. Indexes can be rebuilt and are never a substitute for content backups.
- Put new ordinary pages in `wiki/global/<slug>.md` or `wiki/projects/<project>/<slug>.md`. Read and update existing nested pages in place. Keep shared specs and project specs in their explicit isolated locations.
- Preserve readable v1 archive bundles and page IDs during index rebuild and restore. Do not rewrite legacy content as part of `init` or `index build`.
- Retire `raw-replace`. Add a new Raw snapshot for changed source material; keep previous source paths and their page references intact. Do not silently rebind provenance.
- Release the package and host bundles as version 2.0.0. Treat the tool registry and removed internal CLI commands as breaking changes.

## Consequences

The public surface and internal source layout are smaller. A normal conflict-free write completes in one request; explicit plans are reserved for operations requiring confirmation. Deployments must stop v1 writers before switching. Rollback must stop v2 writers, preserve and reconcile newly created pages, Facts, and `ops.jsonl`, then restore the v1 runtime. Restoring an old snapshot alone is not a safe rollback.

Production switching remains a separate operator action. The reviewed real-corpus retrieval gate remains **unproven** until a current, identity-matched reviewed dataset passes evaluation.

## Supersession

This decision supersedes conflicting implementation details in ADR-0004 (page commit and projection repair), ADR-0005 (layered page-update gates), ADR-0007 (separate list/get tools), ADR-0008 (query cancellation ownership), ADR-0009 (legacy write owner), ADR-0010 (chat source mutation coordinator), ADR-0013 (v1 MCP wrapper validation), and ADR-0014 (single-consumer status assembly). Their safety rationale remains historical context where it agrees with this contract. ADR-0017's autonomy and human-arbitration policy and ADR-0018's delegation policy remain active.
