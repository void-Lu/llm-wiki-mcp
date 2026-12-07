# Backend Development Guidelines

Read the relevant contract before changing its implementation. The backend specs record current behavior and live implementation or test anchors.

| Guide | Coverage |
|---|---|
| [Directory Structure](./directory-structure.md) | Module organization and file layout |
| [Database Guidelines](./database-guidelines.md) | SQLite ownership, queries, and migrations |
| [Error Handling](./error-handling.md) | Stable errors and failure boundaries |
| [Quality Guidelines](./quality-guidelines.md) | Cross-layer quality rules, review gate, and scenario index |
| [Legacy Artifact Cleanup](./legacy-artifact-cleanup.md) | Retired CodeGraph cleanup contract and removal record |
| [Related Pages and Raw Provenance](./related-page-and-provenance.md) | Wiki links and source validation |
| [Page H1 Injection](./page-h1-injection.md) | Canonical page title rendering |
| [Wiki Repair and Bounded Log Contracts](./wiki-repair-and-bounded-logs.md) | Auditable repairs, log volumes, and read projections |
| [Logging Guidelines](./logging-guidelines.md) | Structured logs and rotation |
| [Runtime Provenance](./runtime-provenance.md) | MCP handshake, build revision, and process identity |
| [Runtime Configuration](./runtime-configuration.md) | Vault snapshots, tool profiles, and redacted status |
| [Wiki Host Plugins](./wiki-host-plugins.md) | Plugin packages and host verification |
| [Retrieval Evaluation](./retrieval-evaluation.md) | Datasets, reports, and evaluation gates |
| [Optional Local Vector Retrieval](./local-vector-retrieval.md) | Offline embeddings and hybrid retrieval |
| [Knowledge Compilation](./knowledge-compilation.md) | Freshness and controlled updates |
| [Archive Lifecycle](./archive-lifecycle.md) | Archive, restore, purge, and migration |
| [Architecture Remediation Contracts](./architecture-remediation-contracts.md) | Cross-layer remediation contracts |
| [Query Quality Gate](./query-quality-gate.md) | Query rollout and calibration |

## Validation

Run `python .trellis/scripts/spec_lint.py` to check every local Markdown spec, its source anchors, and the frozen core MCP tool registry. Run the same command with `--delivery` to check the tracked specs and verify the index links against Git. Provide intentionally ignored specs as local review material. Keep links in this shipped index pointed at tracked files.
