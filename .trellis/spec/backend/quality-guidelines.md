# Quality Guidelines

## Contracts

- Preserve the one-way boundary: MCP/CLI validation → engine operation → Markdown/Raw/archive facts → rebuildable index projection.
- Validate paths, operation variants, batch limits and CAS at the trust boundary. Public results pass through the privacy projector and never expose host paths, secrets, tracebacks or raw exceptions.
- Keep source bytes authoritative. Indexing is explicit; ordinary reads and status calls do not create or migrate stores. A failed projection is reported separately from a committed fact.
- Use the existing atomic staging, lock, pending-commit recovery and hash classification in the engine. Never remove pending state or SQLite sidecars as a cleanup shortcut.
- Keep all v1 archive members and attachments hash-checked before restore. Shared specs, project specs and ordinary pages remain path-isolated.
- Keep production retrieval quality marked `unproven` when a current reviewed corpus and matching manifest are unavailable. Synthetic fixture scores are not release evidence.

## Required validation

For source changes run `uv run pytest`, `uv run ruff check src tests`, `uv run --with mypy --with types-PyYAML python -m mypy src`, and `python .trellis/scripts/spec_lint.py`. For writes and SQLite changes, compare fixture bytes before and after, include fault recovery and unknown external-edit protection, and exercise a v1 archive bundle with an attachment. Plugin changes additionally build and isolated-import all five host wheels.

`llm-wiki-mcp lint` is a read-only Markdown scan and must not depend on a rebuildable index. Its five SimHash bands must return every pair at Hamming distance at most four before exact distance filtering. Run `uv run python .trellis/scripts/spec_lint.py --delivery` for delivery.

## Live anchors

- `src/app/server.py`
- `src/app/public_contracts.py`
- `src/engine/store.py`
- `src/engine/files.py`
- `src/engine/index.py`
- `src/engine/archive.py`
- `tests/app/test_v2_boundary.py`
- `tests/engine/test_core.py`
