import { randomUUID } from 'node:crypto'

export const PLUGIN_NAME = 'dsh-llm-wiki'
export const MCP_SERVER_NAME = 'llm-wiki'
export const INSTRUCTIONS_SECTION_NAME = 'plugin:dsh-llm-wiki:instructions'
export const PLUGIN_ROOT_PLACEHOLDER = '${PLUGIN_ROOT}'

function replacePluginRoot(value, normalizedRoot) {
  if (!value.includes(PLUGIN_ROOT_PLACEHOLDER)) {
    return value
  }
  if (!normalizedRoot) {
    throw new TypeError(`pluginRoot is required to resolve ${PLUGIN_ROOT_PLACEHOLDER} in mcp.json`)
  }
  return value.replaceAll(PLUGIN_ROOT_PLACEHOLDER, normalizedRoot)
}

export function normalizeMcpServer(config, { pluginRoot } = {}) {
  const server = config?.mcpServers?.[MCP_SERVER_NAME]
  if (
    !server ||
    typeof server.command !== 'string' ||
    server.command.length === 0 ||
    !Array.isArray(server.args) ||
    server.args.some(argument => typeof argument !== 'string')
  ) {
    throw new TypeError('mcp.json must define llm-wiki with a command and string args')
  }

  const normalizedRoot = typeof pluginRoot === 'string' && pluginRoot.length > 0
    ? pluginRoot.replace(/[\\/]+$/, '')
    : ''

  const normalized = {
    ...server,
    command: replacePluginRoot(server.command, normalizedRoot),
    args: server.args.map(argument => replacePluginRoot(argument, normalizedRoot)),
    transport: 'stdio',
  }

  if (typeof server.cwd === 'string') {
    normalized.cwd = replacePluginRoot(server.cwd, normalizedRoot)
  }

  if (server.env && typeof server.env === 'object' && !Array.isArray(server.env)) {
    const resolvedEnv = {}
    for (const [key, val] of Object.entries(server.env)) {
      resolvedEnv[key] = typeof val === 'string' ? replacePluginRoot(val, normalizedRoot) : val
    }
    normalized.env = resolvedEnv
  }

  return normalized
}

function operation({ name, arguments: raw }, policy) {
  if (typeof name !== 'string') return
  name = name.toLowerCase()
  if (name === 'str_replace_editor') {
    if (['create', 'str_replace', 'insert'].includes(JSON.parse(raw)?.command)) return 'edit'
    return
  }
  if (policy.edit.includes(name)) return 'edit'
  if (policy.wiki.includes(name.replace(/^mcp__llm[-_]wiki__/, ''))) return 'wiki'
}

function installReminders(ctx, policy) {
  if (typeof policy?.reminder !== 'string' || !policy.reminder.trim() ||
      ![policy.edit, policy.wiki].every(list => Array.isArray(list) && list.length &&
        list.every(value => typeof value === 'string' && value))) return

  const sessions = new WeakMap()
  ctx.on('session/event', (session, event) => {
    try {
      if (!session?.header || session.header.origin === 'subagent') return
      const { type, data } = event
      const { turn, step, message } = data
      if (!Number.isSafeInteger(turn) || turn < 0) return
      let turns = sessions.get(session)
      if (type === 'turn/start') {
        if (!turns) sessions.set(session, turns = new Map())
        if (!turns.has(turn)) turns.set(turn, { calls: new Map() })
        return
      }
      const state = turns?.get(turn)
      if (!state) return
      if (type === 'turn/end') {
        turns.delete(turn)
        return
      }
      if (!Number.isSafeInteger(step) || step < 0) return
      if (type === 'tool/call') {
        const kind = operation(data, policy)
        if (kind && typeof data.callId === 'string' && data.callId && !state.calls.has(data.callId)) {
          state.calls.set(data.callId, { step, kind })
        }
      } else if (type === 'tool/result') {
        const id = message?.source?.callId
        const call = state.calls.get(id)
        if (!call || call.step !== step) return
        state.calls.delete(id)
        if (data.error || message.isError || message.is_error || message.ok === false ||
            message.structuredContent?.ok === false || !Array.isArray(message.content) ||
            (message.toolCallId !== undefined && message.toolCallId !== id)) return
        state[call.kind] = true
      }
    } catch {
      // Ignore malformed host events without interrupting the agent loop.
    }
  })

  ctx.on('agent/turn-stopping', event => {
    try {
      const { agent, turn, signal } = event
      const session = agent?.session
      if (signal?.aborted || !session?.header || session.header.origin === 'subagent') return
      const state = sessions.get(session)?.get(turn)
      if (!state?.edit || state.wiki || state.reminded) return
      state.reminded = true
      agent.steer({
        id: randomUUID(),
        role: 'user',
        content: [{ type: 'text', text: policy.reminder }],
        source: { kind: PLUGIN_NAME },
      })
    } catch {
      // Older hosts may lack steer.
    }
  })
}

export function createAdapter({ policy, instructions, server, installSkillProvider }) {
  if (typeof instructions !== 'string' || instructions.trim().length === 0) {
    throw new TypeError('server instructions must be non-empty text')
  }

  const guidedAgents = new WeakSet()

  return {
    apply(ctx) {
      ctx.mcpManager.register(MCP_SERVER_NAME, server)
      installSkillProvider(ctx)

      ctx.on('agent/created', ({ agent, signal }) => {
        if (!agent || guidedAgents.has(agent) || signal?.aborted) return

        agent.ctx.systemPrompt.section({
          name: INSTRUCTIONS_SECTION_NAME,
          order: 150,
          interpolate: false,
          text: [
            'LLM Wiki MCP instructions:',
            instructions.trim(),
          ].join('\n\n'),
        })
        guidedAgents.add(agent)
      })
      installReminders(ctx, policy)
    },
  }
}
