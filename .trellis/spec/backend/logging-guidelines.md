# Operation Audit and Privacy

The v2 engine does not generate `wiki/log.md`, rotate Markdown logs, or create a separate telemetry store. It records operation metadata in `.llm-wiki/ops.jsonl`, keyed by stable operation ID and stage. This file supports reconciliation; it is not a content backup or a transaction substitute.

Audit entries may include safe operation IDs, stable state codes and content hashes. They must not include source bodies, query text, credentials, absolute paths, host environment details or raw exception text. Public errors use stable codes and correlation IDs.

Page facts and archive members remain in their source files. Recover a pending operation through the pending-commit manifest and `recover`; do not rewrite or truncate the audit file to make state appear complete.

Anchors: `src/engine/store.py`, `src/app/public_contracts.py`, `tests/engine/test_core.py`.
