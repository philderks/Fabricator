import { get, put } from './client'

/** The only call the public /status page makes; 404 while the page is off. */
export function getPublicStatus() {
  return get('/api/public/status')
}

export function getStatusPageSettings() {
  return get('/api/status-page')
}

/** Partial update; answers with all the settings. */
export function updateStatusPageSettings(changes) {
  return put('/api/status-page', changes)
}

/** Partial update of one server's options; answers with all of them. */
export function updateServerStatusPage(serverId, changes) {
  return put(`/api/servers/${serverId}/status-page`, changes)
}
