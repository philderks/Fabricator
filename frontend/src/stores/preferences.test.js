import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'
import { nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { usePreferencesStore } from './preferences.js'

const KEY = 'fabricator.preferences'
let data

function stubStorage() {
  data = new Map()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    writable: true,
    value: {
      getItem: (k) => (data.has(k) ? data.get(k) : null),
      setItem: (k, v) => data.set(k, String(v)),
      removeItem: (k) => data.delete(k),
      clear: () => data.clear(),
    },
  })
}

// A fresh Pinia re-runs the store setup, which re-reads localStorage: a "reload".
function load() {
  setActivePinia(createPinia())
  return usePreferencesStore()
}

const saved = () => JSON.parse(data.get(KEY))

beforeEach(stubStorage)

test('fresh browser defaults uiDesign to classic', () => {
  assert.equal(load().uiDesign, 'classic')
})

for (const [label, raw] of [
  ['missing uiDesign', JSON.stringify({ memoryUnit: 'MB' })],
  ['invalid uiDesign', JSON.stringify({ uiDesign: 'neon' })],
  ['non-string uiDesign', JSON.stringify({ uiDesign: 42 })],
  ['corrupt JSON', '{not json'],
]) {
  test(`${label} defaults to classic`, () => {
    data.set(KEY, raw)
    assert.equal(load().uiDesign, 'classic')
  })
}

for (const design of ['modern', 'classic']) {
  test(`explicit ${design} is retained`, () => {
    data.set(KEY, JSON.stringify({ uiDesign: design }))
    assert.equal(load().uiDesign, design)
  })
}

test('switching to modern persists across reload and keeps other prefs', async () => {
  data.set(KEY, JSON.stringify({ memoryUnit: 'MB', cpuDisplayMode: 'total', showHeapStats: true }))
  const store = load()
  store.uiDesign = 'modern'
  await nextTick()

  assert.equal(saved().uiDesign, 'modern')
  const reloaded = load()
  assert.equal(reloaded.uiDesign, 'modern')
  assert.equal(reloaded.memoryUnit, 'MB')
  assert.equal(reloaded.cpuDisplayMode, 'total')
  assert.equal(reloaded.showHeapStats, true)
})
