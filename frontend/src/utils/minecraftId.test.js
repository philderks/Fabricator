// Run with `npm test` (node:test, no dependencies).
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { describeId } from './minecraftId.js'

test('turns vanilla ids into readable names without a namespace', () => {
  assert.deepEqual(describeId('minecraft:diamond_sword'), { name: 'Diamond Sword', namespace: '' })
  assert.deepEqual(describeId('minecraft:the_nether'), { name: 'The Nether', namespace: '' })
})

test('keeps the namespace of modded ids', () => {
  assert.deepEqual(describeId('create:brass_ingot'), { name: 'Brass Ingot', namespace: 'create' })
  assert.deepEqual(describeId('mod:parts/iron_rod'), { name: 'Parts Iron Rod', namespace: 'mod' })
})

test('accepts ids without a namespace', () => {
  assert.deepEqual(describeId('276'), { name: '276', namespace: '' })
  assert.deepEqual(describeId(''), { name: '', namespace: '' })
})
