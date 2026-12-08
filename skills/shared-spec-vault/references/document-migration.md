# Document migration

Read this when shared or project specifications are merged, split, renamed, moved, deleted, or downgraded.

## Plan

- Map each old file or rule section to its destination, or state why it is removed. List creates, updates, deletes, affected indexes, active links, anchors, and provenance references.
- Preserve immutable audit and raw-source records. Update active links only when a rule moved to a confirmed destination. Do not redirect a deleted entry to an unrelated replacement.
- For a shared rule, check every project's ownership and adaptation. Do not overwrite project-specific content with the shared page.

## Apply with the five-tool contract

- Update a project source tree first. If the user asks to mirror it, use `wiki_spec(mode="sync", action="preview", ...)`, inspect the complete deletion set, and apply only the authorized plan. Sync removes only missing pages from `wiki/projects/<project>/specs/`; use preview-only `exclude_paths` to preserve intentionally excluded source subtrees.
- Update shared Markdown in its authorized source tree and use `wiki_spec(mode="shared", action="preview", ...)`. Review the complete plan, including deletes of legacy root-level shared pages, before applying the authorized plan. Never use `wiki_upsert` to write shared-spec destinations.
- For an individual Wiki Markdown edit outside the shared-spec tree, use `wiki_upsert` with an `upsert_page` operation and the current `expected_hash`. Inspect the plan and apply with its `confirm_plan_id` only after authorization.
- Use `wiki_list` to locate and confirm paths, and `wiki_get(target=...)` to verify full content. Pass the same content hash and next byte offset when continuing a long read.

## Complete

Confirm the new document covers the approved rules, old documents are removed only as planned, active links and indexes resolve to the final paths, and no project-only content was lost. Preserve historical logs. Report changed paths and unresolved references. Do not read or write the Vault through the filesystem.
