// Run with `npm test` (node:test, no dependencies).
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { confirmMove, confirmQuantity, selectCell, slotFor } from './inventoryEdit.js'

const ITEM = { id: 'minecraft:stone', count: 1 }
const cell = (section, index, item = ITEM) => ({ section, index, item })

test('rendered cells map to NBT container slots', () => {
  assert.deepEqual(slotFor('inventory', 0), { container: 'Inventory', slot: 9 })
  assert.deepEqual(slotFor('inventory', 26), { container: 'Inventory', slot: 35 })
  assert.deepEqual(slotFor('hotbar', 0), { container: 'Inventory', slot: 0 })
  assert.deepEqual(slotFor('hotbar', 8), { container: 'Inventory', slot: 8 })
  assert.deepEqual(slotFor('enderChest', 0), { container: 'EnderItems', slot: 0 })
  assert.deepEqual(slotFor('enderChest', 26), { container: 'EnderItems', slot: 26 })
})

test('invalid sections and indices map to null', () => {
  for (const [section, index] of [
    ['inventory', 27], ['hotbar', 9], ['enderChest', 27], ['inventory', -1],
    ['hotbar', 1.5], ['hotbar', '3'], ['hotbar', null], ['equipment', 0], [undefined, 0],
  ]) {
    assert.equal(slotFor(section, index), null, `${section}[${index}]`)
  }
})

test('selection picks a non-empty source, then a target, without saving', () => {
  assert.equal(selectCell(null, cell('hotbar', 0, null)), null)
  const first = selectCell(null, cell('hotbar', 0))
  assert.deepEqual(first, { source: cell('hotbar', 0), target: null })
  assert.equal(confirmMove(first, 'rev-1'), null)
  const second = selectCell(first, cell('inventory', 4, null))
  assert.deepEqual(second, { source: cell('hotbar', 0), target: cell('inventory', 4, null) })
})

test('confirming builds the PATCH payload for a move or a swap', () => {
  assert.deepEqual(
    confirmMove({ source: cell('hotbar', 2), target: cell('inventory', 0, null) }, 'rev-1'),
    { revision: 'rev-1', container: 'Inventory', source: 2, target: 9 },
  )
  assert.deepEqual(
    confirmMove({ source: cell('enderChest', 3), target: cell('enderChest', 26) }, 'rev-2'),
    { revision: 'rev-2', container: 'EnderItems', source: 3, target: 26 },
  )
})

test('confirming refuses unsafe moves', () => {
  const ok = { source: cell('hotbar', 0), target: cell('hotbar', 1) }
  const refused = {
    'empty source': [{ source: cell('hotbar', 0, null), target: cell('hotbar', 1) }, 'rev-1'],
    'same slot': [{ source: cell('hotbar', 0), target: cell('hotbar', 0) }, 'rev-1'],
    'cross container': [{ source: cell('hotbar', 0), target: cell('enderChest', 0) }, 'rev-1'],
    'invalid source': [{ source: cell('hotbar', 9), target: cell('hotbar', 1) }, 'rev-1'],
    'invalid target': [{ source: cell('hotbar', 0), target: cell('inventory', 27) }, 'rev-1'],
    'no target': [{ source: cell('hotbar', 0), target: null }, 'rev-1'],
    'no selection': [null, 'rev-1'],
    'null revision': [ok, null],
    'missing revision': [ok, undefined],
  }
  for (const [name, args] of Object.entries(refused)) {
    assert.equal(confirmMove(...args), null, name)
  }
})

const STACK = { id: 'minecraft:stone', count: 10, maxStackSize: 64 }
const picked = (section, index, item = STACK) => ({ source: cell(section, index, item), target: null })

test('confirming a quantity builds the PATCH payload for the picked stack', () => {
  assert.deepEqual(
    confirmQuantity(picked('hotbar', 2), 'rev-1', '5'),
    { revision: 'rev-1', container: 'Inventory', source: 2, count: 5 },
  )
  assert.deepEqual(
    confirmQuantity(picked('hotbar', 8), 'rev-1', '64'),
    { revision: 'rev-1', container: 'Inventory', source: 8, count: 64 },
  )
  // Without maxStackSize the current count is the limit.
  assert.deepEqual(
    confirmQuantity(picked('enderChest', 26, { id: 'minecraft:dirt', count: 16 }), 'rev-2', '1'),
    { revision: 'rev-2', container: 'EnderItems', source: 26, count: 1 },
  )
  // The limit is capped at 99.
  assert.deepEqual(
    confirmQuantity(picked('enderChest', 0, { ...STACK, maxStackSize: 128 }), 'rev-2', '99'),
    { revision: 'rev-2', container: 'EnderItems', source: 0, count: 99 },
  )
})

test('confirming a quantity refuses invalid input and selections', () => {
  const ok = picked('hotbar', 0)
  const refused = {
    'blank': [ok, 'rev-1', ''],
    'whitespace': [ok, 'rev-1', '  '],
    'fractional': [ok, 'rev-1', '2.5'],
    'exponent': [ok, 'rev-1', '1e1'],
    'zero': [ok, 'rev-1', '0'],
    'negative': [ok, 'rev-1', '-1'],
    'over max stack': [ok, 'rev-1', '65'],
    'over 99': [picked('hotbar', 0, { ...STACK, maxStackSize: 128 }), 'rev-1', '100'],
    'over count without max': [picked('enderChest', 0, { id: 'minecraft:dirt', count: 16 }), 'rev-1', '17'],
    'unchanged': [ok, 'rev-1', '10'],
    'unchanged without max': [picked('enderChest', 0, { id: 'minecraft:dirt', count: 16 }), 'rev-1', '16'],
    'mixed with move': [{ source: cell('hotbar', 0, STACK), target: cell('hotbar', 1) }, 'rev-1', '5'],
    'empty source': [picked('hotbar', 0, null), 'rev-1', '5'],
    'invalid source': [picked('hotbar', 9), 'rev-1', '5'],
    'no selection': [null, 'rev-1', '5'],
    'null revision': [ok, null, '5'],
  }
  for (const [name, args] of Object.entries(refused)) {
    assert.equal(confirmQuantity(...args), null, name)
  }
})
