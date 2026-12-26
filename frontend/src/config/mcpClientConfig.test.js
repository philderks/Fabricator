// Run with `npm test` (node:test, no dependencies).
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { buildMcpClientConfig } from './mcpClientConfig.js'

const url = 'http://127.0.0.1:5000'

test('launches the published package, unpinned', () => {
  const { command, args } = buildMcpClientConfig({ url }).mcpServers.fabricator
  assert.equal(command, 'uvx')
  assert.deepEqual(args, ['fabricator-panel-mcp'])
})

test('passes the url and token through env', () => {
  const { env } = buildMcpClientConfig({ url, token: 'secret' }).mcpServers.fabricator
  assert.deepEqual(env, { FABRICATOR_URL: url, FABRICATOR_TOKEN: 'secret' })
})

test('falls back to the token placeholder', () => {
  const { env } = buildMcpClientConfig({ url }).mcpServers.fabricator
  assert.deepEqual(env, { FABRICATOR_URL: url, FABRICATOR_TOKEN: 'YOUR_TOKEN_HERE' })
})

test('API_DOCS.md shows the same launch command as the generator', () => {
  const docs = readFileSync(new URL('../../../API_DOCS.md', import.meta.url), 'utf8')
  const block = [...docs.matchAll(/```json\s([\s\S]*?)```/g)].find(([, json]) => json.includes('"mcpServers"'))
  assert.ok(block, 'API_DOCS.md has no mcpServers JSON block')

  const documented = JSON.parse(block[1]).mcpServers.fabricator
  const generated = buildMcpClientConfig().mcpServers.fabricator
  assert.equal(documented.command, generated.command)
  assert.deepEqual(documented.args, generated.args)
})
