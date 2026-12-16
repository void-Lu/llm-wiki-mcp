# ADR 0023 — Concept and entity layout boundaries

New non-project pages default to `wiki/concepts/`, optionally under a
`concept_domain`. Entity pages use `wiki/entities/<category>/`, defaulting
to `systems`. Existing matching global pages stay in place.

This supersedes ADR 0021's ordinary-page default and nested-concept
lint warning. Entity category registration and retrieval rules still apply.

Upsert diagnostics report field names and omit input values. The skill CLI
launcher tracks public CLI commands except `server`, with Vault-external
output checks for lint and spec export. Compact listing emits one text row
per item. JSON remains the default.
