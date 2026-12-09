# Page References and Source Provenance

Pages can preserve explicit `## References` entries and declare source paths in frontmatter. The engine normalizes each source path within the Vault and records the source content hash. Existing references and sources are retained by an update unless the caller explicitly requests a change; removing a source or reference is a hard conflict requiring human review.

Raw citations use vault-relative paths. A new source version is an additive snapshot; the retired tree-replacement command never rewrites old paths or rebinds an existing page. Archive/restore preserves page bytes and validates Raw references before detaching source files.

Anchors: `src/engine/mutations.py`, `src/engine/archive.py`, `src/common/privacy_policy.py`, `tests/engine/test_core.py`.
