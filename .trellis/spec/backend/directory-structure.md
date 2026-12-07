# Directory Structure

> How backend code is organized in this project.

## Overview

The project uses a `src` layout with functional Python packages. `src/` is the
source root; modules are grouped by capability rather than kept in one large
package or a flat collection of unrelated files.

## Directory Layout

```text
src/
├── app/          # CLI and MCP server entry points
├── archive/      # archive planning, manifests, and lifecycle service
├── common/       # shared redaction, Git, and fallback utilities
├── retrieval/    # lexical, vector, index, and query pipeline modules
├── runtime/      # configuration, provenance, and platform paths
└── wiki/         # Wiki storage, writing, indexing, and domain modules
scripts/         # repository-level maintenance utilities; retired one-off tools are removed
tests/
├── app/          # CLI and MCP server tests
├── archive/      # archive lifecycle and source tests
├── common/       # shared utility tests
├── fixtures/     # shared test fixtures
├── retrieval/    # retrieval and vector tests
├── runtime/      # configuration and provenance tests
├── wiki/         # Wiki domain and storage tests
├── conftest.py
├── test_build_backend.py
└── test_readme_global_mcp_docs.py
```

Every functional directory is a Python package with an `__init__.py` file.
Test directories mirror the corresponding source packages; the build and
documentation tests remain at the `tests/` root. Test subdirectories do not
need `__init__.py` files because pytest discovers them recursively.

## Module Organization

- Keep modules with the same functional seam together:
  `archive`, `retrieval`, `runtime`, and `wiki` should not be mixed solely
  because they share a technical primitive.
- `app/cli.py` and `app/server.py` are the executable entry modules. The
  project scripts in `pyproject.toml` point to `app.cli:main` and
  `app.server:main`.
- Cross-package imports use explicit package-qualified paths, for example
  `from wiki.wiki_io import split_frontmatter`.
- One-off maintenance utilities remain under the repository-level `scripts/`
  directory and import the functional packages from the `src` root.
- Vault-relative Wiki page validation, confirmed prefixes, Windows-safe path
  segments and generated navigation-index ownership live in
  `wiki.wiki_paths.validate_wiki_page_path`; `wiki_io` and `wiki_update` only
  project its stable errors. Ordinary page writers must not write navigation
  `index.md` files.
- Tests import the packages through `pythonpath = ["src", "."]` and mirror
  the source package names under `tests/`.

## Packaging Contract

`pyproject.toml` must discover packages from the `src` root:

```toml
[tool.setuptools.packages.find]
where = ["src"]

[project.scripts]
llm-wiki-mcp = "app.cli:main"
llm-wiki-mcp-server = "app.server:main"
```

The custom build backend writes `_build_info.py` at the wheel root. Runtime
provenance loads it as a top-level module, while application code lives in the
functional packages.

## Naming Conventions

- Use one snake_case `.py` file per cohesive module.
- Keep package names short and capability-oriented: `archive`, `retrieval`,
  `runtime`, and `wiki`.
- Do not reintroduce a monolithic `src/llm_wiki_mcp/` package or revert to
  unqualified imports such as `from wiki_io import ...`.
- When adding a module, place it in the owning functional package and update
  tests, entry points, maintenance scripts, and documentation in the same
  change.

## Validation

Before completing a source-layout change:

1. Confirm every functional directory contains `__init__.py`.
2. Search for stale flat imports and old package paths.
3. Run Ruff, the full test suite, and the build-backend tests.

## Common Mistake

Moving a module into a directory without updating its package-qualified
imports leaves the source tree looking correct but fails at wheel runtime.
Move the module, update all callers and monkeypatch paths, and verify an
isolated wheel import in the build-backend test.
