import { t } from '../i18n'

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
