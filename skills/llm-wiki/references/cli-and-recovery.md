# CLI and recovery

Run commands through `python <skill-dir>/scripts/run_cli.py <subcommand> ...`. The launcher finds the bundled wheel and `constraints.txt`; it falls back to an installed `llm-wiki-mcp` executable outside a plugin bundle.

- `status` and `config validate` inspect the selected Vault and config.
- `index status`, `index update`, and `index build` inspect or rebuild projections. For `index_stale`, run `index update`.
- `lint --emit-repair-plan [--out <path>]` is read-only. Keep `--out` outside the Vault.
- `bulk-import <directory> --mode index-first` is for more than 10 Markdown files.
- `recover` resumes pending operations; inspect status and exact operation paths before retrying.
- `archive verify` checks bundles. `archive purge` requires `--confirm-destructive` through the launcher.

Use `init` only when the user requests Vault initialization. Never use the launcher to start the long-running `server` process.

## Raw directory mirrors (v2.5.1)

`raw sync` skips archive dependency scanning by default and reports `archive_references_skipped: true`; active Wiki references still block changes without reviewed rebind decisions. Use `--check-archive-references` for strict archive checks. `--ignore-archive-references` remains a compatibility alias. A restore cannot combine with rebind or archive-check flags. If a restored page depends on a missing old Raw path, restore marks it `review_required: true` and returns `missing_raw_dependencies`.

Use `raw sync` for a complete local Markdown export or a complete manifest-backed crawler export (`manifest_schema: 1`). Targets must be dedicated child directories under `raw/sources/file/`.

`raw/sources/file/<name>` is reserved for directory mirrors managed by `raw sync`. A registered mirror is updated in place after preview confirmation and rejects overlapping controlled writes; unregistered children keep read-only append-only snapshot semantics. Store ordinary reference originals and `bulk-import` input without `--project` under `raw/sources/references/`. Store project originals and `bulk-import` input with `--project` under `raw/sources/projects/<project>/`. Both snapshot locations remain immutable append-only sources.

```text
llm-wiki-mcp raw sync --root <vault> --source <directory> --target raw/sources/file/<name> [--profile markdown|manifest] [--adopt] [--rebind <review.json>] [--emit-rebind-suggestions <path>] [--emit-review-list <path>] [--check-archive-references] --dry-run
llm-wiki-mcp raw sync --root <vault> --source <directory> --target raw/sources/file/<name> [--profile markdown|manifest] [--adopt] [--rebind <review.json>] [--check-archive-references] --apply <plan_hash>
llm-wiki-mcp raw sync --root <vault> --target raw/sources/file/<name> --restore <operation_id> --dry-run
llm-wiki-mcp raw sync --root <vault> --target raw/sources/file/<name> --restore <operation_id> --apply <plan_hash>
llm-wiki-mcp raw verify --root <vault> [--target raw/sources/file/<name>]
llm-wiki-mcp verify --root <vault>
llm-wiki-mcp doctor [--root <vault>]
llm-wiki-mcp spec export --root <vault> [--mode shared|sync] [--project <slug>] [--scope <scope>] [--target-path <path>] --out <Vault外绝对目录>
```

Review the full change list before applying. Use `--emit-rebind-suggestions` and `--emit-review-list` only with a preview; both write UTF-8 JSON outside the Vault. A nonempty unregistered target requires `--adopt`. A failed operation leaves the existing pending record for `recover`. Only the most recent successful operation can be undone. Protected Raw sources and active Wiki references always block changes unless the page is covered by reviewed `--rebind` decisions.

`doctor` reports runtime provenance, capabilities, and a source-versus-installed version warning. `verify` and `raw verify` are read-only checks. Long CLI operations send progress to stderr; stdout remains one JSON document. `--no-progress` disables progress lines.
