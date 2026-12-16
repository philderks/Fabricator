import test from 'node:test'
import assert from 'node:assert/strict'
import { getDisplayStatus, getEffectiveStatus } from './getEffectiveStatus.js'

test('a running server reads as starting until it is ready', () => {
  const server = (ready) => ({ status: 'running', runtime: { status: 'running', ready } })
  assert.equal(getDisplayStatus(server(false)), 'starting')
  assert.equal(getDisplayStatus(server(true)), 'running')
  assert.equal(getDisplayStatus(server(undefined)), 'running')
  assert.equal(getEffectiveStatus(server(false)), 'running')
  assert.equal(getDisplayStatus({ status: 'stopped', runtime: { status: 'stopped' } }), 'stopped')
})
