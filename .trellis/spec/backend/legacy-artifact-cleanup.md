# Legacy CodeGraph Artifact Cleanup (Retired)

The `repair codegraph-removal plan|apply` command and its implementation are retired. Do not use this historical contract to add or invoke that command. Its former dedicated test has also been removed. The removal decision is recorded in [ADR 0011](../../../docs/adr/0011-remove-codegraph-ingestion-tool.md). Any future artifact cleanup needs a new contract grounded in live implementation and tests.
