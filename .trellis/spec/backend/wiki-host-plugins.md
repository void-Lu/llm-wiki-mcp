# Wiki Host Plugins

## 1. Scope / Trigger

Apply this contract when changing the plugin assembler, shared session guidance, or a host manifest or hook under `plugins/`. Every host exposes the same existing MCP server and shared skill for its supported install scope.

## 2. Signatures

```text
python scripts/build_wiki_plugins.py --output-dir <directory> [--allow-dirty] [--force] [--verify-stdio]
python session_hook.py <codex|claude|copilot|antigravity>
dsh plugin --profile <name> add "file:<assembled-dsh-directory>"
```

The Python hook emits the host protocol on stdout. DSH uses a Cordis profile adapter to inject `session-guidance.md`.

## 3. Contracts

- Each output contains the complete source `shared-spec-vault` directory. Host assets only translate installation or lifecycle contracts. The existing stdio command remains `llm-wiki-mcp-server` and the generated host config represents the executable and arguments as separate fields.
- `--verify-stdio` optionally launches the generated Codex bundle before publishing it, performs the MCP initialize and tools/list handshake, and verifies the registered core tool names using isolated temporary config, data, and vault paths.
- Native Codex resolves `cwd: "."` to the installed plugin root and passes `./server/...` arguments directly to `uvx`. Claude uses `${CLAUDE_PLUGIN_ROOT}`, Copilot and Antigravity expand `${PLUGIN_ROOT}`, and DSH resolves the same token from the adapter's installed module directory.
- The Codex integration test installs the native manifest into a temporary host profile, verifies the tool list, and calls `wiki_status` through app-server.
- A hook injects stable, repository-authored text. Input such as a transcript path, prompt or tool result cannot become authorization. Hook execution performs no Wiki operation. The active assistant uses the normal MCP authorization and mutation paths when the current user request authorizes the action.
- A new host uses the existing logical vault selector. Tool arguments use logical `vault`, and the real server loads its existing configuration. Preserve stdio for MCP protocol traffic.
- Use existing note categories, raw sources, preview/apply, and archive/restore. Treat a committed page with pending projections as a repair of the same operation.

## 4. Validation & Error Matrix

| Condition | Expected behavior |
| --- | --- |
| Existing output directory | Stop before changing existing output |
| Custom server path includes spaces | Executable reaches the host as one value |
| Hook disabled, unavailable or incompatible with the host | Normal host work continues and explicit MCP and skill remain the fallback |
| Unspecific or unconfirmed mutation target | Present a viable candidate at task handoff when appropriate |
| Archive plan expired or changed | Replan through the MCP, applying only within the current scope |

## 5. Good / Base / Bad Cases

- Good. An `agent/created` or `SessionStart` event injects shared instructions. An agent queries a relevant concept and asks before writing its new correction when the current user only requested analysis.
- Base. A routine edit has no Wiki operation and no candidate to show.
- Bad. A close handler treats the transcript as a mutation request or calls an archive operation using a page from a different task.

## 6. Tests Required

Check path handling and content provenance in `tests/test_wiki_plugins.py`, event behavior in the host renderer and DSH contract tests, and the existing MCP tool, page, chat and archive suites. Record static package validation separately from actual hook and tool execution in each host surface.

## 7. Wrong vs Correct

Wrong. Build a single shell command by concatenating a configured executable path and interpolated text from an event.

Correct. Store `command` and `args` as separate manifest fields. Pass static guidance in the lifecycle output and use the existing MCP tools from the current task.
