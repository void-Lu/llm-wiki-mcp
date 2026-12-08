# Error Handling

## Public boundary

`app.server` validates tool arguments before engine work. Stable engine and archive error codes are mapped through `app.public_contracts`; callers receive safe messages, retryability and a correlation ID. Do not expose exception text, tracebacks, host paths or sensitive source values.

## Mutation outcomes

Distinguish pre-commit rejection, hard conflict, committed fact with pending projection, and recovery blocked by an outside edit. Errors before commit leave source bytes unchanged. After commit, return the stable operation receipt and recovery state rather than inviting callers to repeat the whole write.

Unknown exceptions become a generic public failure and remain available only to local diagnostics. Validation and errors at filesystem, path, hash, SQLite, archive and MCP boundaries remain explicit.

Anchors: `src/app/public_contracts.py`, `src/app/server.py`, `src/engine/store.py`, `tests/app/test_v2_boundary.py`, `tests/engine/test_core.py`.
