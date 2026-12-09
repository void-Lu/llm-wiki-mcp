# Knowledge Writes and Provenance

## Sources and pages

Raw files are immutable snapshots identified by vault-relative path and content hash. A changed source is ingested as a new snapshot; the retired `raw-replace` flow must not overwrite the old tree or silently redirect existing references. Formal pages are independent Markdown facts and may cite exact Raw versions.

When `path` is omitted, new ordinary pages use `wiki/global/<slug>.md` or `wiki/projects/<project>/<slug>.md`. Explicit ordinary paths allow 3–8 path components under `wiki/`; the wiki root, hidden segments, `wiki/entities/shared-specs/`, and `wiki/projects/<project>/specs/` remain excluded. Existing nested pages remain readable and update in place.

`move_page` and `merge_pages` are deterministic single-operation lifecycle plans on `wiki_upsert`. They preview rewritten references and require confirmation. Moves preserve page and Fact IDs; merges preserve provenance, scope and history while archiving retired source pages.

## Writes

`wiki_upsert` validates the complete operation batch, locks the Vault, checks expected hashes and hard conflicts, stages all target bytes, and commits through the pending manifest. Conflict-free work completes in one request. A required confirmation is bound to the exact operation; it cannot override a hard conflict.

Anchors: `src/engine/mutations.py`, `src/engine/markdown.py`, `src/engine/store.py`, `tests/engine/test_core.py`, `tests/app/test_v2_boundary.py`.
