import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { apply as applyFilesystemSkillProvider } from '@deepseek-ai/dsh-skill-filesystem'
import {
  createAdapter,
  normalizeMcpServer,
  PLUGIN_NAME,
} from './adapter.mjs'

const pluginRoot = fileURLToPath(new URL('.', import.meta.url))
const instructions = readFileSync(new URL('./instructions.txt', import.meta.url), 'utf8')
const mcpConfig = JSON.parse(readFileSync(new URL('./mcp.json', import.meta.url), 'utf8'))
const server = normalizeMcpServer(mcpConfig, { pluginRoot })
const skillRoot = fileURLToPath(new URL('./skills', import.meta.url))

let policy
try {
  policy = JSON.parse(readFileSync(new URL('./skills/llm-wiki/scripts/write_policy.json', import.meta.url), 'utf8'))
} catch {
  // Reminders are optional. Keep the server, instructions and Skill available.
}

const adapter = createAdapter({
  policy,
  instructions,
  server,
  installSkillProvider: ctx => applyFilesystemSkillProvider(ctx, {
    providerName: 'llm-wiki-bundled-skills',
    includeDefaultRoots: false,
    bundledSkillDir: skillRoot,
  }),
})

export const name = PLUGIN_NAME
export const inject = ['mcpManager', 'skills', 'systemPrompt']
export const apply = adapter.apply
