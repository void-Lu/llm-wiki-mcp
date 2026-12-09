# Project adoption

Read this when checking a project against shared specifications or distributing a shared script.

## Find applicable entries

Use `wiki_list(vault=<logical name>, scope="active", path_prefix="wiki/entities/shared-specs/<scope>/specs/<tier>/", page_size=50, include_status=true)` and continue with the returned offset. Use `general/specs/common/` for general rules; add `general/specs/scenarios/` where relevant. For NetSuite projects also check `netsuite/specs/common/` and `netsuite/specs/scenarios/`. Use `wiki_recall(query=..., project=<slug>)` for meaning-based discovery and `wiki_list` for exact paths and project existence.

Read candidates with `wiki_get(target=..., budget=1500)`. Continue with `content_hash` and `offset` when needed; stop if the hash no longer matches. Check language, platform, framework, versions, runtime, architecture, and conditions against project evidence. Keep unsupported matches pending.

Do not import a rule when the project lacks the described capability or the rule belongs only in another project. Public rules are guidance, not authority to replace local policy. Preserve valid project constraints and explain conflicts.

## Apply an adopted rule

For verbatim adoption, keep body and provenance in the existing project structure. For adaptation, integrate applicable rules into existing sections while preserving local rules, examples, and exceptions. Classify each candidate as new, already present, conflicting, mergeable, superseded, or inapplicable. Show the concrete target and proposed diff; ask about substantive conflicts before writing.

Use `wiki_upsert(ops=[{"op":"upsert_page", ...}])` for authorized project Wiki edits; inspect the plan before applying with `confirm_plan_id`. Use `wiki_spec(mode="sync")` only when the user requests mirroring the resulting source tree.

## Distribute shared scripts

List paths under `wiki/entities/shared-specs/<scope>/scripts/` with `wiki_list`; read each with `wiki_get`. Continue by hash and byte offset until complete. Verify the reported content hash against complete UTF-8 bytes. Compare exact destination bytes and get authorization before replacing drifted project scripts.

Update the authorized source under `<scope>/scripts/`, then preview with `wiki_spec(mode="shared", action="preview", ...)`. Review every create, update, and delete; apply only with authorization. Never extract script bytes from a truncated response or bypass the tools with direct Vault filesystem access.

## Verify

Use `wiki_list` and `wiki_get` to confirm only intended pages and scripts changed. Preserve local files and excluded templates. Record applied public paths, source revision, and project-specific differences.
