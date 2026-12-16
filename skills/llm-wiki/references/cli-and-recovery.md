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

Use `raw sync` for a complete local Markdown export or a complete manifest-backed crawler export (`manifest_schema: 1`). Targets must be dedicated child directories under `raw/sources/file/`.

`raw/sources/file/<name>` is reserved for directory mirrors managed by `raw sync`. A registered mirror is updated in place after preview confirmation and rejects overlapping controlled writes; unregistered children keep read-only append-only snapshot semantics. Store ordinary reference originals and `bulk-import` input without `--project` under `raw/sources/references/`. Store project originals and `bulk-import` input with `--project` under `raw/sources/projects/<project>/`. Both snapshot locations remain immutable append-only sources.

```text
llm-wiki-mcp raw sync --root <vault> --source <directory> --target raw/sources/file/<name> [--profile markdown|manifest] [--adopt] --dry-run
llm-wiki-mcp raw sync --root <vault> --source <directory> --target raw/sources/file/<name> [--profile markdown|manifest] [--adopt] --apply <plan_hash>
llm-wiki-mcp raw sync --root <vault> --target raw/sources/file/<name> --restore <operation_id> --dry-run
llm-wiki-mcp raw sync --root <vault> --target raw/sources/file/<name> --restore <operation_id> --apply <plan_hash>
```

Review the full change list before applying. A nonempty unregistered target requires `--adopt`. A failed operation leaves the existing pending record for `recover`. Only the most recent successful operation can be undone. Protected Raw sources and archive references block the whole operation.

Run `python scripts/run_cli.py --version` to see the CLI version.
The launcher also accepts `doctor`, `verify`, and `spec`. Keep `lint --out`
and `spec export --out` outside the target Vault.
