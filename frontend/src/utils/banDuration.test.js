// Run with `npm test` (node:test, no dependencies).
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { banExpiresAt } from './banDuration.js'

const NOW = Date.UTC(2026, 11, 22, 12, 0, 0)

test('permanent has no expiry', () => {
  assert.equal(banExpiresAt('permanent', '', NOW), null)
})

test('preset durations count from now, in UTC', () => {
  assert.equal(banExpiresAt('1h', '', NOW), '2026-12-22T13:00:00.000Z')
  assert.equal(banExpiresAt('1d', '', NOW), '2026-12-23T12:00:00.000Z')
  assert.equal(banExpiresAt('7d', '', NOW), '2026-12-29T12:00:00.000Z')
  assert.equal(banExpiresAt('30d', '', NOW), '2027-01-21T12:00:00.000Z')
})

test('custom reads a datetime-local value as local time', () => {
  const local = '2026-12-25T10:00'
  assert.equal(banExpiresAt('custom', local, NOW), new Date(2026, 11, 25, 10, 0).toISOString())
})

test('custom without a usable value is undefined, not permanent', () => {
  assert.equal(banExpiresAt('custom', '', NOW), undefined)
  assert.equal(banExpiresAt('custom', 'nonsense', NOW), undefined)
})
