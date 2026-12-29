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

## Turn reminders

| Host | Trigger | Exit refresh |
| --- | --- | --- |
| Claude Code | hooks/hooks.json, transcript Stop | SessionEnd |
| Copilot CLI | com.github.copilot/hooks/hooks.json, transcript agentStop | sessionEnd |
| Codex CLI | hooks/hooks.json, synchronous PostToolUse and Stop (block) | None |
| Antigravity CLI | hooks.json, synchronous PostToolUse and Stop (continue) | None |
| DSH | Live session/event and agent/turn-stopping (steer) | None |

Only the first two run `index update --scope active --if-stale` at exit.
Trust the installed plugin and enable its hooks. Codex uses PLUGIN_ROOT
(PowerShell on Windows), Antigravity the plugin working directory. Both
require uv and an offline Python >=3.11. Empty SHA-256 keyed edit, wiki and
reminded markers in the per-user temporary llm-wiki-write-v1 directory
expire after seven days. DSH keeps live state in memory.

The three new adapters count only main-agent successes in the current user
turn. A recognized edit triggers at most one reminder unless wiki_upsert or
wiki_spec succeeded in either order. Preview and discard count as calls.
The reminder itself never writes. The model can finish without saving.
Shell edits, external changes and subagent activity are outside this check.
Missing policy, identity, results or turn evidence can suppress reminders.
Antigravity requires a visible USER_INPUT / USER_EXPLICIT transcript step
with step_index and created_at or ID at both events. PostToolUse requires
a contiguous transcript through the tool step. Later steps in the same turn
are allowed. Unflushed steps are skipped. Live flush timing,
host trust, real model continuation and cross-platform launch are unverified.
Automated packaging and MCP stdio checks do not exercise host dispatch.
