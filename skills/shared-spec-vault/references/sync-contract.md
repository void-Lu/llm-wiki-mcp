# Sync and tool contract

Use only the v2 MCP tools: `wiki_list`, `wiki_get`, `wiki_recall`, `wiki_upsert`, and `wiki_spec`. The plugin does not expose `wiki_status`, `wiki_query`, `wiki_sync_specs`, or `wiki_manage_shared_spec`.

## Project mirror

`wiki_spec(mode="sync")` mirrors Markdown from a project source tree into `wiki/projects/<project>/specs/`. The `project` slug and absolute `source_root` are required. Existing files absent from the source are deleted from that project mirror. Other project pages, `specs-old`, shared specs, and excluded subtrees are outside that deletion set.

Only mirror when the user asks for synchronization. Check the target with `wiki_list(vault=<logical name>, scope="active", path_prefix="wiki/projects/<project>/specs/", page_size=50, include_status=true)`. Preview with `wiki_spec(mode="sync", action="preview", vault=<logical name>, source_root=<absolute path>, project=<slug>, exclude_paths=[...])`. Add `skip_placeholders=true` to preview to mark empty and placeholder-only Markdown as `skip_placeholder`; it is opt-in, defaults to `false`, and is rejected on apply/discard. Skipped paths are neither written nor deleted, including when an older mirror exists. Review all target paths, full content changes, and deletions. If an out-of-scope template must remain, include its source-relative directory in `exclude_paths`; exclusions apply on both sides and only for that preview. Apply the authorized plan with `wiki_spec(mode="sync", action="apply", vault=<logical name>, confirm_plan_id=<plan id>)`.

Never apply when the source or target has changed since preview. Re-preview and inspect again. After apply, use `wiki_list` and `wiki_get` to check the resulting path set and content.

## Shared-spec mirror

`wiki_spec(mode="shared")` mirrors source paths beneath `wiki/entities/shared-specs/`. The canonical source paths are `<scope>/specs/<tier>/<file>.md` and `<scope>/scripts/<file>` where scope is `general` or `netsuite` and tier is `common` or `scenarios`. The legacy flat source paths `specs/...` and `scripts/...` remain supported and map to the matching flat destination paths.

Preview and inspect every removal before applying. A shared preview prunes only the source subtrees represented in that preview; an absent scope remains untouched. Missing files inside a represented subtree are deletions. `scripts/` assets are exempt from placeholder detection. With `skip_placeholders=true`, skipped Markdown is listed as `skip_placeholder` and neither written nor deleted; a `<scope>/specs/` subtree containing only skipped pages is not represented, preserving its mirrors and root legacy pages. When a shared mirror subtree is represented, direct legacy pages at `wiki/entities/shared-specs/<file>.md` appear as migration deletes in the plan. Update shared content in the source tree and use the preview/review/authorized-apply flow; never use `wiki_upsert` to write shared-spec destinations. Use `wiki_upsert` for ordinary Wiki pages outside that tree.

Read pages by `wiki_get(target=<path>, content_hash=<hash>, offset=<next offset>, budget=<bytes>)`; the hash and byte offset keep continued reads bound to the inspected version.

## Boundary and recovery

- Always select a logical Vault using the configured `vault` selector. Never read or write Vault files directly.
- `wiki_list(include_status=true)` exposes index/status metadata. Use narrow `path_prefix` and `project` selectors; do not dump the Vault.
- Keep the full source tree content and metadata under review. Do not infer authority or freshness from a title or status label alone.
- If a preview reports conflicts, stale hashes, or unexpected deletes, do not apply it. Resolve source/target ownership, update the authorized source or exclusions, and preview again.
- `exclude_paths` and `skip_placeholders` are accepted only on preview. Apply and discard use only the original plan ID; apply may include a request ID for idempotency.
- Report actual changed Vault paths after a successful routine sync. If an operation is partial or blocked, report its state and exact paths; do not retry blindly.
