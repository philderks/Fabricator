/**
 * Guard against raw translation keys leaking into the UI.
 *
 * A renamed/moved locale block previously made the connection-check page show
 * `server.diagnostics.title`. Static `$t('...')` / `t('...')` keys are cheap to
 * verify here, so a regression fails the frontend test run instead of the GPU
 * of a user staring at an untranslated string.
 */
import assert from 'node:assert/strict'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('.', import.meta.url))
const locale = JSON.parse(readFileSync(join(root, 'locales', 'en.json'), 'utf8'))

function lookup(key) {
  return key.split('.').reduce((node, part) => {
    if (node == null || typeof node !== 'object') return undefined
    return node[part]
  }, locale)
}

function* sourceFiles(dir) {
  for (const entry of readdirSync(dir)) {
    const path = join(dir, entry)
    if (statSync(path).isDirectory()) {
      yield* sourceFiles(path)
    } else if (/\.(vue|js)$/.test(entry) && !entry.endsWith('.test.js')) {
      yield path
    }
  }
}

test('every static translation key resolves in en.json', () => {
  const pattern = /(?<![\w$])(?:\$t|t)\(\s*['`]([^'`$]+)['`]/g
  const missing = []

  for (const file of sourceFiles(root)) {
    const text = readFileSync(file, 'utf8')
    for (const match of text.matchAll(pattern)) {
      if (lookup(match[1]) === undefined) {
        missing.push(`${relative(root, file)}: ${match[1]}`)
      }
    }
  }

  assert.deepEqual(missing, [])
})
