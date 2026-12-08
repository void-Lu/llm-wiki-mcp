# Project adoption

Read this when checking a project against shared specifications or distributing a shared script.

## Find applicable entries

Use `wiki_list(vault=<logical name>, scope="active", path_prefix="wiki/entities/shared-specs/<scope>/specs/<tier>/", page_size=50, include_status=true)` and continue with the returned offset. Use `general/specs/common/` for general rules; add `general/specs/scenarios/` where relevant. For NetSuite projects also check `netsuite/specs/common/` and `netsuite/specs/scenarios/`. Use `wiki_recall(query=..., project=<slug>)` only for meaning-based discovery; use `wiki_list` for exact paths and project existence.

Read candidates with `wiki_get(target=<path>, budget=1500)`. If the response has more content, continue with its `content_hash` and `offset` using a sufficient `budget`. Stop if the hash no longer matches. Check language, platform, framework, versions, runtime, architecture, and conditions against actual project evidence; keep unsupported matches pending.

Do not import a rule when the project lacks the described capability or the rule belongs only in another project. A public rule is guidance, not authority to replace local policy. Preserve valid project constraints and explain any conflict before proposing changes.

## Apply an adopted rule

- If the user requests the shared text verbatim, keep its body and provenance while placing it in the project's existing structure.
- If the user requests adaptation, integrate applicable rules into existing sections. Preserve local rules, examples, and exceptions; do not promote a company or personal preference into a universal requirement.
- Classify each candidate as new, already present, conflicting, mergeable, superseded, or inapplicable. Show the concrete target and proposed diff. Ask about substantive conflicts before writing.
- Use `wiki_upsert(ops=[{"op":"upsert_page", ...}])` for authorized project Wiki page edits; inspect the returned plan before applying with `confirm_plan_id`. This edits the adopted project page, not the shared-spec source or destination. Use project `wiki_spec(mode="sync")` only when the user requests mirroring the resulting source tree.

## Distribute shared scripts

List paths under `wiki/entities/shared-specs/<scope>/scripts/` with `wiki_list`; read each candidate with `wiki_get(target=..., budget=...)`. Continue by `content_hash` and byte `offset` until complete. Verify the reported content hash against the complete UTF-8 bytes before distribution. Compare the exact destination bytes; show a diff and get authorization before replacing a project script that has drifted.

Update the authorized source file beneath `<scope>/scripts/`, then use `wiki_spec(mode="shared", action="preview", ...)` to distribute it. Review every planned create, update, and delete and apply only with authorization. Do not extract script bytes from a truncated response or bypass the tool with direct Vault filesystem access.

## Verify

Use `wiki_list` and `wiki_get` to confirm only intended pages and scripts changed. Preserve existing local files and excluded templates. Record the applied public paths, source revision, and any project-specific differences.
