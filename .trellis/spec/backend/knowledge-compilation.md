# Knowledge Writes and Provenance

## Sources and pages

Raw files are immutable snapshots identified by vault-relative path and content hash. A changed source is ingested as a new snapshot; the retired `raw-replace` flow must not overwrite the old tree or silently redirect existing references. Formal pages are independent Markdown facts and may cite exact Raw versions.

### Registered directory mirrors

The local `raw sync` CLI provides a narrow exception for one registered directory at `raw/sources/file/<directory-name>`. It accepts a complete Markdown tree or a manifest-backed crawler export whose manifests and TOC prove completeness. The source and Vault cannot contain one another. A preview binds the Vault, source identity, target baseline, complete source hashes, references, and exact changes; apply rechecks them under the Vault lock. Conflicts and incomplete snapshots do not receive an apply plan.

The mirror is the only writer allowed to update its registered subtree. Ordinary Raw writes, archive, and restore operations are blocked when they overlap that subtree. Changes preserve source bytes and paths, reject unmanaged target edits, and protect referenced or restorable archived versions. Manifest adoption removes only metadata files and retired pages proven by the crawler metadata. Crawlers remain read-only inputs.

Publication uses the existing pending/recovery path and forces one Raw projection rebuild when files change. Recovery receipts identify the failed stage and state that files may already be on disk. The private current baseline contains hashes and one generation of undo metadata; prior bytes live in a separate hash-verified ZIP under `.llm-wiki/raw-sync/`. Repeated no-op syncs do not rewrite target files or advance the index. A missing, stale, or damaged Raw index is reported as requiring `index build --scope raw`.

When `path` is omitted, new ordinary pages use `wiki/concepts/[<concept_domain>/]<slug>.md`, `wiki/entities/<category>/<slug>.md`, or `wiki/projects/<project>/<slug>.md`. An existing matching `wiki/global/<slug>.md` stays in place when no project is supplied. Explicit ordinary paths allow 3–8 path components under `wiki/`; the wiki root, hidden segments, `wiki/entities/shared-specs/`, and `wiki/projects/<project>/specs/` remain excluded. Existing nested pages remain readable and update in place.

`move_page` and `merge_pages` are deterministic single-operation lifecycle plans on `wiki_upsert`. They preview rewritten references and require confirmation. Moves preserve page and Fact IDs; merges preserve provenance, scope and history while archiving retired source pages.

## Writes

`wiki_upsert` validates the complete operation batch, locks the Vault, checks expected hashes and hard conflicts, stages all target bytes, and commits through the pending manifest. Conflict-free work completes in one request. A required confirmation is bound to the exact operation; it cannot override a hard conflict.

Anchors: `src/engine/mutations.py`, `src/engine/markdown.py`, `src/engine/store.py`, `src/engine/raw_sync.py`, `src/engine/crawler_manifest.py`, `src/engine/index.py`, `tests/engine/test_core.py`, `tests/engine/test_raw_sync.py`, `tests/app/test_cli.py`, `tests/app/test_v2_boundary.py`.
