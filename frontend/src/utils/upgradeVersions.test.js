// Run with `npm test` (node:test, no dependencies).
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { isNewerLoaderBuild, isNewerMinecraftRelease } from './upgradeVersions.js'

test('orders Minecraft releases across both naming schemes', () => {
  assert.equal(isNewerMinecraftRelease('1.21', '1.20.1'), true)
  assert.equal(isNewerMinecraftRelease('26.3', '1.21.4'), true)
  assert.equal(isNewerMinecraftRelease('1.21.4', '26.3'), false)
  assert.equal(isNewerMinecraftRelease('1.21', '1.21.0'), false)
  assert.equal(isNewerMinecraftRelease('26.3-rc1', '26.2'), false)
})

test('orders loader builds by number and ignores pre-release suffixes', () => {
  assert.equal(isNewerLoaderBuild('0.16.10', '0.16.9'), true)
  assert.equal(isNewerLoaderBuild('47.3.0', '47.2.20'), true)
  assert.equal(isNewerLoaderBuild('21.1.200', '21.1.77-beta'), true)
  assert.equal(isNewerLoaderBuild('0.16.9', '0.16.10'), false)
  assert.equal(isNewerLoaderBuild('0.27.1-beta.3', '0.27.1'), false)
  assert.equal(isNewerLoaderBuild('0.16.10', '0.16.10'), false)
})

test('offers every build when the current one was never recorded', () => {
  assert.equal(isNewerLoaderBuild('0.16.10', undefined), true)
})
