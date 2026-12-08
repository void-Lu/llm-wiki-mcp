---
name: shared-spec-vault
description: Govern shared Wiki specifications and scripts, and their project mirrors.
---

# Shared spec vault

Use the five MCP tools `wiki_recall`, `wiki_get`, `wiki_upsert`, `wiki_list`, and `wiki_spec`. Shared-spec admission, scope changes, deprecation, and project synchronization are deliberate decisions; keep project-specific guidance in the project. The external `bot:Manager` skill `dev-project-doc-steward` is outside this repository and is not changed here; Manager handles its migration when upgrading the installed plugin.

## Admission

Keep rules in the project unless multiple projects need the same verified rule. A second import, similar title, or possible future reuse is not enough to promote it. Check applicability and existing entries with `wiki_list(scope="active", path_prefix="wiki/entities/shared-specs/<scope>/specs/<tier>/", page_size=50, include_status=true)`; search meaning with `wiki_recall(query=...)`; read selected pages with `wiki_get(target="wiki/entities/shared-specs/...", budget=...)`.

Use `general` or `netsuite` scope and `common` or `scenarios` tier. Preserve project context, exceptions, evidence, and source paths. Ask before changing public scope or resolving a substantive conflict.

## Add or update shared content

Update shared Markdown and scripts in the authorized source tree, then use `wiki_spec(mode="shared", action="preview", vault=<logical name>, source_root=<absolute path>)`. Preview may opt into `skip_placeholders=true` (default `false`) to list empty and placeholder-only Markdown as `skip_placeholder`; those paths are neither written nor used to delete existing mirrors. Shared mode always treats `scripts/` as assets, and a `<scope>/specs/` subtree containing only skipped files remains unmanaged. The canonical layout is `<source_root>/<scope>/specs/<tier>/<file>.md` and `<source_root>/<scope>/scripts/<file>`; the legacy flat `specs/...` and `scripts/...` source layout remains supported. Review every create, update, and delete, including legacy flat-page removals. Only source subtrees represented in the preview are managed; include the complete intended contents for each managed subtree. Apply only an authorized, conflict-free plan with `wiki_spec(mode="shared", action="apply", vault=<logical name>, confirm_plan_id=<plan id>)`.

Do not write shared-spec destinations with `wiki_upsert`. Use `wiki_upsert` for ordinary Wiki pages outside the shared-spec tree.

Do not include secrets or project-only rules. Keep frontmatter and source provenance intact. Do not silently merge duplicates, remove sources, or overwrite disputed content.

## Sync project specifications

Read [sync-contract](references/sync-contract.md) before mirroring. `wiki_spec(mode="sync")` copies Markdown from the authorized project source root to `wiki/projects/<project>/specs/`; a missing source page deletes its mirror. Preview first and inspect each deletion. Pass `skip_placeholders=true` on preview to skip empty or placeholder-only files while preserving existing mirrors; the option defaults to `false` and is unavailable on apply/discard. Pass `exclude_paths` only on preview to preserve intentionally out-of-scope subtrees.

For adoption or script distribution, read [project-adoption](references/project-adoption.md). For moves, deletions, or downgrades, also read [document-migration](references/document-migration.md).

## Safety

Use a logical `vault` name and an absolute `source_root`; never access production Vault files directly. `wiki_list(include_status=true)` is the status surface. If the target Vault cannot be identified or its status is not ready, stop before preview or apply. Never apply a stale plan; preview again if sources or targets changed.
