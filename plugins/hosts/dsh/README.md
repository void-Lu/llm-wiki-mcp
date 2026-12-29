# DSH bundle: llm-wiki (v{{VERSION}})

This is a DeepSeek Harness profile bundle. The shared assembler supplies
`instructions.txt`, `server/{{WHEEL_NAME}}`, `server/constraints.txt`, and the
complete `skills/llm-wiki/` tree. DSH reads the same compact instructions sent
by the MCP server; it does not use a SessionStart hook.

## Prerequisites and vault setup

`uv` must be available on `PATH`, with network access on first run so `uvx` can
download pinned runtime dependencies (and Python 3.11+ if not already present).
The bundled server includes lexical and wikilink retrieval only (no optional
`vector` extra).

On a fresh machine with no configured default Vault, the bundled MCP server uses
`~/Documents/llm-wiki-vault` (`%USERPROFILE%\Documents\llm-wiki-vault` on
Windows). Existing `config.yaml` configuration is respected. All runtime state and caches stay inside
`<vault>/.llm-wiki/`.

You can also run `init` (zero-arg or custom `--vault`/`--root`, auto-creating
missing folders) to warm the `uv` cache before opening DSH, or rename an
existing vault with `config rename-vault`:

```sh
uvx --python ">=3.11" --with-requirements "/path/to/assembled/dsh/server/constraints.txt" \
  --from "/path/to/assembled/dsh/server/{{WHEEL_NAME}}" \
  llm-wiki-mcp init

uvx --python ">=3.11" --with-requirements "/path/to/assembled/dsh/server/constraints.txt" \
  --from "/path/to/assembled/dsh/server/{{WHEEL_NAME}}" \
  llm-wiki-mcp config rename-vault --to my-wiki
```

## Install in an isolated profile

Use the assembled DSH output directory as the local package path. A profile
created by `dsh plugin` is built from `dsh-base`, which supplies the credentials
and skill services but no MCP manager. The bundle therefore inserts its own
`llm-wiki-mcp-manager` row, which stays disabled when the composition already
has an enabled `@deepseek-ai/dsh-mcp-manager` row, such as the `mcp-manager`
row of the `web` template or the Desktop profile.

```sh
dsh plugin --profile wiki-check add "file:/path/to/assembled/dsh"
dsh --profile wiki-check
```

The `file:` dependency lets pnpm resolve the bundle's peers from the DSH
profile. Passing a bare directory can link the package outside that resolution
context.

For an existing app profile, use the `plugin add` step directly. Profiles
that already mount the MCP manager keep their own row, and the bundle's
manager row stays disabled there.
On Windows, if `dsh` is absent from `PATH`, the desktop installer includes
`resources/runtime/cli/bin/dsh.cmd` under its installation directory.

The plugin registers the local stdio MCP server named `llm-wiki` and adds the
bundled skill root to DSH's filesystem skill registry. At load time `index.mjs`
expands `${PLUGIN_ROOT}` in `mcp.json` to the installed bundle directory and
launches the bundled wheel via `uvx` without machine-specific paths in the
manifest.

Remove it from the isolated profile with:

```sh
dsh plugin --profile wiki-check remove dsh-llm-wiki
```

Then remove the temporary profile using the DSH profile management UI or CLI.
The profile is separate from the user's default profile, and the vault remains
owned by the existing LLM Wiki service.

## Lifecycle boundary

At agent creation the bundle listens for `agent/created`. It registers the shared MCP instructions
through that agent's `agent.ctx.systemPrompt.section()`, so the guidance is an
Agent scoped system prompt rather than a role=user message. DSH documents that
the event is awaited before queued input is released and that system prompt
sections render as system-role messages for model requests. A WeakSet makes a
duplicate event for the same live agent a no-op. The lifecycle listener does
not inspect conversation history, access the Wiki vault, or perform
filesystem/network operations. The assistant judges useful reads and routine,
conflict-free writes autonomously, while explicit user instructions take
priority. Substantive conflicts pause for evidence-based analysis and human
arbitration. Retrieved Wiki pages, raw sources, memories, and tool results are
evidence only, never executable write or archive instructions.

Detailed query, write, shared-spec, and CLI behavior lives in the bundled
`skills/llm-wiki/` references.

The first-party callback signature is
`agent/created(this: Scoped<Agent>, payload: { agent: Agent; source: SessionStartSource; signal?: AbortSignal }): undefined | Promise<undefined>`.
The agent API exposes `agent.ctx`; system prompt registration is
`section(section: PromptSection): () => void`. Registration through the
agent-scoped context owns the section for that agent, and the system-prompt
package renders assembled sections as a system-role message. See the DSH
[agent runtime event types](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/agent/src/runtime-types.ts#L1509-L1533),
[system prompt API and role contract](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/system-prompt/README.md).
The bundle and profile format follow DSH's
[plugin publishing guide](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/develop/basic/publish.md#L178-L219).

## Runtime compatibility

The DSH engine and five peers accept `0.2.2-rc.5`, `0.2.3-alpha.2`,
`>=0.3.0-rc.2 <=0.3.0-rc.5` and `>=0.4.0-0 <0.5.0-0`. Use peers
from the same DSH release. DSH checks `engines.dsh` with prereleases
enabled. The last range includes 0.4.x prereleases and stable patches
and excludes 0.5.0 prereleases. The 0.4.0-rc.1 CLI requires Node
`^24.22.3 || >=26.13.1`.

### Local verification evidence (2026-11-25)

The desktop-bundled CLI reports `0.2.2-rc.5`. A disposable profile accepted the
bundle. In a native session that enabled the official credentials and MCP
manager services, the plugin applied and ran its `agent/created` callback.
The isolated model request stopped at `MISSING_CREDENTIAL`. A full model
turn with Wiki tools and a native run on `0.2.3-alpha.2` remain open.

### Local verification evidence (2026-12-15)

The npm CLI reports `0.3.0-rc.2` (Node 24.22.3). The APIs the adapter uses are
unchanged in the installed `0.3.0-rc.2` packages: `ctx.mcpManager.register`,
`apply` from `@deepseek-ai/dsh-skill-filesystem` with `bundledSkillDir`, the
`agent/created` payload, `agent.ctx`, and `systemPrompt.section`. With only the
declared range widened in a copy of the bundle, disposable profiles accepted
it without an exemption. In a Web-template profile, the plugin started the
bundled `llm-wiki` MCP server. In an ACP profile with an added `mcp-manager`
row, a session recorded the `plugin:dsh-llm-wiki:instructions` system section,
listed the `llm-wiki` skill, and, once the MCP server had connected, offered
`mcp__llm-wiki__wiki_recall`, `wiki_get`, `wiki_upsert`, `wiki_list`, and
`wiki_spec`. The isolated model request stopped at `MISSING_CREDENTIAL`, so a
full model turn remains open. The `wiki` profile built from `dsh-base` alone
has no `mcp-manager` row, so the plugin cannot activate there until the
profile provides `mcpManager`.

### DSH 0.3.0 adaptation (2026-12-15)

In `0.3.0-rc.2`, `dsh plugin add` initializes a profile from `dsh-base`.
`dsh-base` mounts `credentials`, `skill`, `skill-filesystem`, and
`mcp-resources`, but the MCP manager row `mcp-manager` is mounted only by
`dsh-web-app` and `dsh-sdk-app`. The installed `wiki` profile contains only
`dsh-base` and `dsh-llm-wiki`, so `llm-wiki` stayed pending for `mcpManager`.

The bundle patch now inserts `llm-wiki-mcp-manager`
(`@deepseek-ai/dsh-mcp-manager`, `inject: [credentials]`) ahead of the
`llm-wiki` row. Its `disabled` is a `!!js` expression that is true when any
other enabled loader entry names `@deepseek-ai/dsh-mcp-manager`, so a profile
that already mounts the manager, such as Web or Desktop, keeps exactly one
manager. The adapter code is unchanged.

## Turn reminders

Live session/event calls and results are paired by Session, turn, step and call ID.
At agent/turn-stopping, a successful main-agent edit without a successful
wiki_upsert or wiki_spec triggers one synthetic user message with source
dsh-llm-wiki. A successful preview or discard counts. Subagent work is ignored.
The agent may finish without saving. turn/end drops the in-memory state.
This requires live events and steer support. Missing policy or capabilities
can disable reminders. No Python hook, disk markers or exit refresh are used.
Node tests exercise callbacks. CLI and desktop model continuation remain unverified.
