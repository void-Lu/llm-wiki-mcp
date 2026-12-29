# LLM Wiki Plugin (v{{VERSION}})

Self-contained local plugin for the `llm-wiki` MCP server and the `llm-wiki`
router skill.

## Included components

- `server/{{WHEEL_NAME}}` — bundled `llm-wiki-mcp` Python package (lexical &
  wikilink retrieval; excludes optional `vector` / `sentence-transformers`
  dependencies)
- `server/constraints.txt` — pinned runtime dependencies exported from `uv.lock`
- `skills/llm-wiki/` — the single skill entry for MCP and CLI workflows, with seven on-demand references and the guarded `scripts/run_cli.py` launcher
- DSH receives the same compact MCP instructions as instructions.txt. No host uses a session-start hook.

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) available on `PATH`
- Network access on first run so `uvx` can download pinned dependencies (and
  Python 3.11+ if not already installed locally)

## Zero-config vault & optional setup

- **Fresh machine (no manual `init` required)**: when no default Vault is
  configured, the MCP server uses `%USERPROFILE%\Documents\llm-wiki-vault` (or
  `~/Documents/llm-wiki-vault` on macOS/Linux).
- **Existing vault respected**: if `config.yaml` has a `default_vault`, the
  server uses that configured Vault.
- **Runtime state stays inside your vault**: SQLite state, search indexes,
  caches, and archives are stored inside `<vault>/.llm-wiki/` and
  `<vault>/archives/`, never inside the plugin directory.

Optional one-click `init` (also pre-warms the `uv` cache to avoid first-launch
timeouts; missing target directories are created automatically):

```powershell
# Zero-arg default init (or add --vault <name> --root '<path>' --default)
uvx --python ">=3.11" --with-requirements "<plugin-dir>/server/constraints.txt" `
    --from "<plugin-dir>/server/{{WHEEL_NAME}}" `
    llm-wiki-mcp init

# Rename the local vault folder and config.yaml entry
uvx --python ">=3.11" --with-requirements "<plugin-dir>/server/constraints.txt" `
    --from "<plugin-dir>/server/{{WHEEL_NAME}}" `
    llm-wiki-mcp config rename-vault --to my-wiki
```

Pass `--keep-dir` to `rename-vault` if you only want to rename the logical name
in `config.yaml` without renaming the folder on disk.

## Using alongside `cc-switch`

Install this plugin natively in each host for MCP and the `llm-wiki` skill, and use `cc-switch` only for switching API/model providers.
Do **not** add a duplicate `llm-wiki` entry in `cc-switch`'s MCP panel.

## Verify

1. Open a new session in your host after installing or upgrading this plugin.
2. Confirm the MCP tools are exactly `wiki_recall`, `wiki_get`, `wiki_upsert`,
   `wiki_list`, and `wiki_spec`; call `wiki_list(include_status=true)` for status.
3. Ask a question covered by your wiki to confirm `wiki_recall(query=...)` runs;
   use the skill's shared-spec reference when maintaining shared specs.

## Upgrade & uninstall

- After upgrading to a newer plugin version, restart or open a new host session.
- Uninstalling the plugin removes only the host plugin files; your vault data
  and user-level `config.yaml` remain untouched.

## Session exit

All five hosts rely on MCP instructions and tool descriptions for read and
write guidance. No host interrupts a turn to prompt a write. Only Claude Code
(`SessionEnd`) and Copilot CLI (`sessionEnd`) ship `hooks.json` and
`scripts/write_hook.py`. They run `index update --scope active --if-stale`
on exit. Codex, Antigravity and DSH ship no hook files.
