# Write and organize

Use `wiki_upsert(ops=[...])` for ordinary pages, facts, raw ingestion, archive, and restore. Existing-page changes use `expected_hash`; create-only writes use `expected_absent: true`. Add 2–4 aliases and a tier, keep one authoritative page per fact, refresh `updated`, and link repeated concepts with `[[wikilinks]]`.

Review every preview before applying with its `confirm_plan_id`. Apply only within the user's authorization. Stop and return exact paths and evidence for `removed_sources`, `locked_field_violations`, high-confidence duplicate warnings, `operation_conflict`, or substantive disagreement; the main agent arbitrates conflicts. Use `move_page` or `merge_pages` for reorganization and inspect affected paths and unresolved references.

Never edit `raw/` snapshots or write shared-spec destinations with `wiki_upsert`; use `wiki_spec` for shared mirrors. Keep brief reads and single-page writes in the main agent. Delegate heavy or paginated reads and mechanical work spanning more than three pages only when the subagent can access `llm-wiki`; subagents call MCP directly and never delegate recursively.
