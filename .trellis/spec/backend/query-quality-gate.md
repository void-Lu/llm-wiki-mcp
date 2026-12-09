# Online Query Quality Gate (Retired)

The v1 runtime `shadow` / `enforce` query-quality gate and its calibration commands were retired in v2.0.0 with the old query execution pipeline. Do not add a compatibility flag or treat its former report schema as a v2 contract.

The v2 release gate is offline and read-only: run `eval` against an isolated, prebuilt Vault using a current versioned dataset and manifest. Missing or identity-mismatched reviewed data means production quality is **unproven**. Synthetic CI cases verify the runner only.

For live metrics and provenance, use [Retrieval Evaluation](./retrieval-evaluation.md). The public MCP result remains governed by `wiki_recall`; no online rule gate is active.
