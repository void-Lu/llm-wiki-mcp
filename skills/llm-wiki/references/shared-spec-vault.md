# Shared spec vault

Shared-spec admission, scope changes, deprecation, and project synchronization are deliberate decisions. Keep project-specific guidance in the project.

## Admission

Keep rules in the project unless multiple projects need the same verified rule. A second import, similar title, or possible future reuse is not enough to promote it. Check applicability and entries with `wiki_list(scope="active", path_prefix="wiki/entities/shared-specs/<scope>/specs/<tier>/", page_size=50, include_status=true)`, search meaning with `wiki_recall(query=...)`, and read selected pages with `wiki_get(target="wiki/entities/shared-specs/...", budget=...)`.

Use `general` or `netsuite` scope and `common` or `scenarios` tier. Preserve project context, exceptions, evidence, and source paths. Ask before changing public scope or resolving a substantive conflict.

## Add or update shared content

Update Markdown and scripts in the authorized source tree, then preview with `wiki_spec(mode="shared", action="preview", vault=<logical name>, source_root=<absolute path>)`. Preview may opt into `skip_placeholders=true` to list empty and placeholder-only Markdown as `skip_placeholder`; those paths are neither written nor used to delete existing mirrors. Shared mode always treats `scripts/` as assets, and a `<scope>/specs/` subtree containing only skipped files remains unmanaged. The canonical layout is `<source_root>/<scope>/specs/<tier>/<file>.md` and `<source_root>/<scope>/scripts/<file>`; legacy flat `specs/...` and `scripts/...` layouts remain supported.

For a single page, use `wiki_spec(mode="shared", action="preview", target_path=<Vault-relative path>, content=<complete Markdown>)` without `source_root`; the transaction changes only that page, preserves unspecified frontmatter fields, and leaves sibling pages, sidecars, and scripts untouched. Pass `remove_frontmatter_keys` to explicitly remove metadata. Export a complete tree with `wiki_spec(mode="shared", action="export", output_root=<absolute Vault-external path>)` or request one page with `target_path`; `spec export --out` is the CLI equivalent. Exported files retain their Vault-relative paths and bytes.

Review every create, update, and delete, including legacy flat-page removals. Only source subtrees represented in the preview are managed; include complete intended contents for each managed subtree. Apply only an authorized, conflict-free plan with `wiki_spec(mode="shared", action="apply", vault=<logical name>, confirm_plan_id=<plan id>)`.

Do not write shared-spec destinations with `wiki_upsert`. Use it for ordinary Wiki pages outside the shared-spec tree. Do not include secrets or project-only rules. Keep frontmatter and source provenance intact. Do not silently merge duplicates, remove sources, or overwrite disputed content.

## Sync project specifications

Read [sync-contract.md](sync-contract.md) before mirroring. `wiki_spec(mode="sync")` copies Markdown from the authorized project source root to `wiki/projects/<project>/specs/`; a missing source page deletes its mirror. Preview first and inspect every deletion. Use `skip_placeholders=true` to preserve existing mirrors for empty or placeholder-only sources, and `exclude_paths` for intentionally out-of-scope subtrees. Apply with the returned `confirm_plan_id` only after authorization.

For adoption or script distribution, read [project-adoption.md](project-adoption.md). For moves, deletions, or downgrades, also read [document-migration.md](document-migration.md).

## Safety

Use a logical `vault` name and absolute `source_root`; never access production Vault files directly. `wiki_list(include_status=true)` is the status surface. If the target Vault cannot be identified or is not ready, stop before preview or apply. Never apply a stale plan; preview again if sources or targets changed.
