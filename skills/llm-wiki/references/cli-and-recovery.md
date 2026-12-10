# CLI and recovery

Run commands through `python <skill-dir>/scripts/run_cli.py <subcommand> ...`. The launcher finds the bundled wheel and `constraints.txt`; it falls back to an installed `llm-wiki-mcp` executable outside a plugin bundle.

- `status` and `config validate` inspect the selected Vault and config.
- `index status`, `index update`, and `index build` inspect or rebuild projections. For `index_stale`, run `index update`.
- `lint --emit-repair-plan [--out <path>]` is read-only. Keep `--out` outside the Vault.
- `bulk-import <directory> --mode index-first` is for more than 10 Markdown files.
- `recover` resumes pending operations; inspect status and exact operation paths before retrying.
- `archive verify` checks bundles. `archive purge` requires `--confirm-destructive` through the launcher.

Use `init` only when the user requests Vault initialization. Never use the launcher to start the long-running `server` process.
