# Document migration

Read this when shared or project specifications are merged, split, renamed, moved, deleted, or downgraded.

## Plan

Map each old file or rule section to its destination, or state why it is removed. List creates, updates, deletes, affected indexes, active links, anchors, and provenance references. Preserve immutable audit and raw-source records. Update active links only when a rule moved to a confirmed destination. Do not redirect a deleted entry to an unrelated replacement. For shared rules, check project ownership and adaptation; do not overwrite project-specific content.

## Apply with the five-tool contract

Update a project source tree first. If mirroring is requested, preview `wiki_spec(mode="sync", action="preview", source_root=<absolute path>, project=<slug>, exclude_paths=[...])`, inspect the full deletion set, and apply only the authorized plan. Sync removes missing pages only from `wiki/projects/<project>/specs/`.

Update shared Markdown in its authorized source tree and preview with `wiki_spec(mode="shared", action="preview", ...)`. Review the full plan, including legacy root-page deletes, before applying the authorized plan. Never use `wiki_upsert` for shared-spec destinations. For an individual Wiki edit outside that tree, use `wiki_upsert` with the current `expected_hash`; inspect the plan and apply only after authorization.

Use `wiki_list` to locate and confirm paths and `wiki_get(target=...)` to verify full content. Pass the same content hash and next byte offset when continuing a long read.

## Complete

Confirm the new document covers approved rules, old documents are removed only as planned, active links and indexes resolve to final paths, and no project-only content was lost. Preserve historical logs. Report changed paths and unresolved references. Never read or write the Vault through the filesystem.
