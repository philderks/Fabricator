/**
 * Bedrock crossplay API (Geyser + Floodgate + Warden NetherNet, playit RakNet).
 *
 * `enable`/`disable` answer with the same snapshot `getBedrockStatus` returns,
 * so the toggle handler can paint immediately and then let the poller follow
 * the worker thread through its phases.
 */

import { get, post } from './client'

export function getBedrockStatus(serverId) {
  return get(`/api/servers/${serverId}/bedrock`)
}

/** Worker progress only — the status snapshot already carries phase/error. */
export function getBedrockProgress(serverId) {
  return get(`/api/servers/${serverId}/bedrock/progress`)
}

/** Health checks with plain-language explanations and safe fix ids. */
export function getBedrockDiagnostics(serverId) {
  return get(`/api/servers/${serverId}/bedrock/diagnostics`)
}

export function fixBedrockIssue(serverId, fixId) {
  return post(`/api/servers/${serverId}/bedrock/diagnostics/fix`, { fix_id: fixId })
}

export function enableBedrock(serverId) {
  return post(`/api/servers/${serverId}/bedrock/enable`)
}

export function disableBedrock(serverId) {
  return post(`/api/servers/${serverId}/bedrock/disable`)
}
