---
status: accepted
date: 2026-12-09
---

# Flexible Wiki subdirectories and page reorganization

## Context

ADR-0019 kept ordinary page creation in two flat destinations. Topic-based Vaults need deeper organization, and moving or merging pages by hand can break persistent page and Fact IDs, provenance, and incoming links.

## Decision

- Keep the five public MCP tools. Add deterministic `move_page` and `merge_pages` operations to `wiki_upsert`; both are single-operation lifecycle plans and require `confirm_plan_id` after preview.
- Allow ordinary `.md` pages at `wiki/` paths with 3–8 path components. Reject the `wiki/` root, hidden components, sensitive locators, links, and `spec_path` mirrors at `wiki/entities/shared-specs/**` and `wiki/projects/*/specs/**`. Omitted paths keep their existing `wiki/global/` and `wiki/projects/<project>/` defaults.
- Move pages without changing their persistent `P-` and `M-` IDs or provenance. Rewrite resolvable incoming and moved-page links deterministically; report references inside `spec_path` without modifying those files.
- Merge caller-provided content while retaining sources, hashes, references, aliases, tags, relations, and Facts. Preserve non-conflicting Fact IDs, supersede equal duplicates, and reject incompatible values.
- Archive merged source pages in an immutable `superseded` bundle with a receipt. Publish the archive and updates before deleting active source pages so pending-commit recovery can safely resume.

## Consequences

Default placement and the public tool count stay stable. Existing nested pages remain readable and writable. High-impact moves and merges are previewed and bound to a short-lived plan; changes to shared and project specs remain owned by `wiki_spec`.

## Supersession

This ADR supersedes ADR-0019's flat destination rule for ordinary pages. All other compatible v2 contracts in ADR-0019 remain in force.
