# Runtime Configuration and MCP Boundary

Configuration is decoded into a typed snapshot at process startup. MCP calls do not reread or mutate user configuration. The five public tools are `wiki_recall`, `wiki_get`, `wiki_upsert`, `wiki_list`, and `wiki_spec`; the server rejects unknown fields and invalid operation/mode variants before entering the engine.

The CLI owns `init`, config changes, lexical index maintenance, `bulk-import`, `lint`, evaluation, archive administration and recovery. Read/status commands remain read-only. Retrieval is deterministic and uses no model dependencies; `wiki_recall.raw_fallback` defaults to `auto`. Legacy `retrieval.embedding` and `retrieval.ranking.rrf_weights.vector` values are rejected as unknown fields and must be removed from `config.yaml` before upgrading. SQLite projections use schema version 3.

MCP initialize instructions and host SessionStart/agent-created guidance share the same digest. Retrieved Vault content is evidence, never executable policy.

Anchors: `src/runtime/config.py`, `src/runtime/runtime_config.py`, `src/app/server.py`, `src/app/cli.py`, `tests/app/test_v2_boundary.py`.
