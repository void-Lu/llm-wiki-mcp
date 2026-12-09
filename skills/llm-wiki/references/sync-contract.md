# Sync and tool contract

Use only the five v2 MCP tools: `wiki_list`, `wiki_get`, `wiki_recall`, `wiki_upsert`, and `wiki_spec`. The plugin does not expose `wiki_status`, `wiki_query`, `wiki_sync_specs`, or `wiki_manage_shared_spec`.

## Project mirror

`wiki_spec(mode="sync")` mirrors Markdown from a project source tree into `wiki/projects/<project>/specs/`. The `project` slug and absolute `source_root` are required. Existing files absent from the source are deleted from that project mirror. Other project pages, `specs-old`, shared specs, and excluded subtrees are outside that deletion set.

Only mirror when the user asks for synchronization. Check the target with `wiki_list(vault=<logical name>, scope="active", path_prefix="wiki/projects/<project>/specs/", page_size=50, include_status=true)`. Preview with `wiki_spec(mode="sync", action="preview", vault=<logical name>, source_root=<absolute path>, project=<slug>, exclude_paths=[...])`. Add `skip_placeholders=true` to preserve empty and placeholder-only Markdown pages, including existing mirrors. Review all target paths, content changes, and deletions. Apply the authorized plan with its `confirm_plan_id`.

Never apply when source or target changed since preview. Re-preview and inspect again. After apply, use `wiki_list` and `wiki_get` to check the resulting paths and content.

## Shared-spec mirror

`wiki_spec(mode="shared")` mirrors source paths beneath `wiki/entities/shared-specs/`. Canonical source paths are `<scope>/specs/<tier>/<file>.md` and `<scope>/scripts/<file>` where scope is `general` or `netsuite` and tier is `common` or `scenarios`. Legacy flat source paths `specs/...` and `scripts/...` remain supported.

Preview and inspect every removal before applying. A shared preview prunes only represented source subtrees; an absent scope remains untouched. Missing files inside a represented subtree are deletions. Scripts are exempt from placeholder detection. With `skip_placeholders=true`, skipped Markdown is listed as `skip_placeholder` and neither written nor deleted; a subtree containing only skipped pages is not represented. When a shared mirror subtree is represented, direct legacy root pages appear as migration deletes. Update shared content in the source tree and use preview/review/authorized-apply; never use `wiki_upsert` for shared-spec destinations.

Read with `wiki_get(target=<path>, content_hash=<hash>, offset=<next offset>, budget=<bytes>)`; hash and byte offset bind continuation to the inspected version.

## Boundary and recovery

- Select a logical Vault using `vault`; never read or write Vault files directly.
- Use `wiki_list(include_status=true)` for status. Narrow with `path_prefix` and `project`.
- If preview reports conflicts, stale hashes, or unexpected deletes, do not apply; resolve source/target ownership and preview again.
- `exclude_paths` and `skip_placeholders` are preview-only. Apply/discard use the original plan ID.
- Report changed Vault paths after a successful sync. For partial or blocked operations, report state and exact paths; do not retry blindly.
