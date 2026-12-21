import test from 'node:test'
import assert from 'node:assert/strict'
import { formatUptime } from './format.js'
import { motdText, wrapMotd } from './motd.js'

test('uptime reads like the panel writes it', () => {
  assert.equal(formatUptime(0), '0s')
  assert.equal(formatUptime(59), '59s')
  assert.equal(formatUptime(60), '1m')
  assert.equal(formatUptime(3600), '1h 0m')
  assert.equal(formatUptime(90061), '1d 1h')
})

test('a MOTD reads as plain text without its codes', () => {
  assert.equal(motdText(wrapMotd('  §aHello §lworld\n§r  second line ')), 'Hello world second line')
  assert.equal(motdText(wrapMotd('')), '')
})
