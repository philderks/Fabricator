// Temp-ban durations for the ban prompt. No i18n import: unit-tested with node --test.

const HOUR = 60 * 60 * 1000

export const BAN_DURATIONS = {
  permanent: 0,
  '1h': HOUR,
  '1d': 24 * HOUR,
  '7d': 7 * 24 * HOUR,
  '30d': 30 * 24 * HOUR,
  custom: null,
}

/**
 * UTC ISO string a ban with this duration ends at, or null for permanent.
 * `customLocal` is a datetime-local value ("2026-12-25T10:00", local time);
 * an empty or invalid one gives undefined so the caller can refuse it.
 */
export function banExpiresAt(choice, customLocal, now = Date.now()) {
  if (choice === 'custom') {
    const date = customLocal ? new Date(customLocal) : null
    return date && !Number.isNaN(date.getTime()) ? date.toISOString() : undefined
  }
  const ms = BAN_DURATIONS[choice]
  return ms ? new Date(now + ms).toISOString() : null
}
