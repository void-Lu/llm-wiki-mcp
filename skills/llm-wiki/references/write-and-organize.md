# Write and organize

Use `wiki_upsert(ops=[...])` for ordinary pages, facts, raw ingestion, archive, and restore. Existing-page changes use `expected_hash`; create-only writes use `expected_absent: true`. Add 2–4 aliases and a tier, keep one authoritative page per fact, refresh `updated`, and link repeated concepts with `[[wikilinks]]`.

Review every preview before applying with its `confirm_plan_id`. Apply only within the user's authorization. Stop and return exact paths and evidence for `removed_sources`, `locked_field_violations`, high-confidence duplicate warnings, `operation_conflict`, or substantive disagreement; the main agent arbitrates conflicts. Use `move_page` or `merge_pages` for reorganization and inspect affected paths and unresolved references.

Never edit `raw/` snapshots or write shared-spec destinations with `wiki_upsert`; use `wiki_spec` for shared mirrors. Keep brief reads and single-page writes in the main agent. Delegate heavy or paginated reads and mechanical work spanning more than three pages only when the subagent can access `llm-wiki`; subagents call MCP directly and never delegate recursively.

## Page layout

| Page | Default path when no explicit target is supplied |
| --- | --- |
| Project | `wiki/projects/<project>/<slug>.md` when `project` is set |
| Concept or knowledge | `wiki/concepts/<slug>.md` with optional `concept_domain` directory |
| Entity | `wiki/entities/<category>/<slug>.md` with `type="entity"` or `entity_category`. The default category is `systems`. |

Existing matching `wiki/global/` pages stay in place. Use `wiki_spec` for shared specs.

## Operation fields

Use one of `path` and `page_id` for existing targets. For supported writes, use one of
`expected_hash` and `expected_absent`. Run move, merge, archive, and restore alone and review their confirmation plans.

| op | Required fields | Optional fields |
| --- | --- | --- |
| upsert_page | content | target, title, slug, project, type, entity_category, concept_domain, expected_hash, expected_absent, frontmatter_patch, aliases, description, tier, status, superseded_by, supersedes, contradicts, extends |
| append_bullet | target, section, content | |
| replace_section | target, section, content | expected_hash |
| upsert_fact | entity, fact_key, value | target, title, slug, project, type, entity_category, concept_domain, evidence, valid_until, replaces_id, aliases |
| supersede_fact | short_id, value | target, evidence, valid_until |
| deprecate_fact | short_id | target |
| move_page | target, target_path | expected_hash, project, update_links |
| merge_pages | target, from_pages, content | expected_hash, expected_source_hashes, update_links, absorb_aliases, frontmatter_patch, aliases, description, tier, supersedes, superseded_by, contradicts, extends, related_objects |
| ingest_raw | path, content | |
| archive | paths | reason, attachments |
| restore | archive_id | |

```json
{"ops":[{"op":"upsert_page","title":"Retry policy","concept_domain":"reliability","aliases":["Retry rules","Retry limits"],"tier":"model","content":"Retry transient failures.","expected_absent":true}]}
{"ops":[{"op":"upsert_page","title":"Gateway","type":"entity","entity_category":"systems","content":"Routes client traffic."}]}
{"ops":[{"op":"upsert_page","page_id":"P-1","expected_hash":"0000000000000000000000000000000000000000000000000000000000000000","content":"Replacement body."}]}
{"ops":[{"op":"append_bullet","page_id":"P-1","section":"Checks","content":"Verify gateway status."}]}
{"ops":[{"op":"move_page","page_id":"P-1","target_path":"wiki/concepts/reliability/retry-policy.md","update_links":true}]}
```

Replace the example hash with the current content hash from the target page.
