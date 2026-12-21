import { t } from '../i18n'

/**
 * Compact number formatter — produces "1.2M" / "3.4K" style for large counts.
 * Used by mod/modpack download displays. Returns "0" for falsy input.
 */
export function formatNumber(num) {
  if (!num) return '0'
  if (num >= 1_000_000) return (num / 1_000_000).toFixed(1) + 'M'
  if (num >= 1_000) return (num / 1_000).toFixed(1) + 'K'
  return num.toString()
}

/**
 * Length-bounded text truncation with ellipsis. Defaults to 100 chars.
 * Returns '' for falsy input.
 */
export function truncate(text, length = 100) {
  if (!text) return ''
  return text.length > length ? `${text.slice(0, length)}...` : text
}

export function formatTimestamp(iso) {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '—'
  return date.toLocaleString()
}

/** "5m ago" for a Date; '' when it is missing or invalid. */
export function relativeTime(date) {
  if (!date || Number.isNaN(date.getTime())) return ''
  const m = Math.max(0, Math.floor((Date.now() - date.getTime()) / 60000))
  if (m < 1) return t('players.justNow')
  if (m < 60) return t('players.minutesAgo', { n: m })
  const h = Math.floor(m / 60)
  if (h < 24) return t('players.hoursAgo', { n: h })
  return t('players.daysAgo', { n: Math.floor(h / 24) })
}

export function formatFileSize(bytes) {
  if (!Number.isFinite(bytes)) {
    return '—'
  }
  if (bytes < 1024) {
    return `${bytes} B`
  }
  const units = ['KB', 'MB', 'GB', 'TB']
  let value = bytes / 1024
  let idx = 0
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024
    idx += 1
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${units[idx]}`
}
