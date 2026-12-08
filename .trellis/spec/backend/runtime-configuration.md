# Runtime Configuration and MCP Boundary

Configuration is decoded into a typed snapshot at process startup. MCP calls do not reread or mutate user configuration. The five public tools are `wiki_recall`, `wiki_get`, `wiki_upsert`, `wiki_list`, and `wiki_spec`; the server rejects unknown fields and invalid operation/mode variants before entering the engine.

The CLI owns `init`, config changes, index/vector maintenance, evaluation, archive administration and recovery. Read/status commands remain read-only. Vector configuration can reference only a local model path; no model is downloaded implicitly.

MCP initialize instructions and host SessionStart/agent-created guidance share the same digest. Retrieved Vault content is evidence, never executable policy.

Anchors: `src/runtime/config.py`, `src/runtime/runtime_config.py`, `src/app/server.py`, `src/app/cli.py`, `tests/app/test_v2_boundary.py`.
