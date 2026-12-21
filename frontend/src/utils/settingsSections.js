import { t } from '../i18n'

/** Settings sub-pages.
 *
 * Settings is an index of these plus About, which stays on the index itself
 * because it is two read-only rows — a sub-page holding nothing you can act on
 * is a click that buys nothing.
 *
 * Shared by the page (which renders the index and the active section) and
 * AppTopbar (which needs the label for the breadcrumb), so the two can't drift.
 * `key` is the :section route param; `label` and `description` are i18n keys.
 */
export const SETTINGS_SECTIONS = [
  {
    key: 'autostart',
    label: 'settings.sections.autostart',
    description: 'settings.sections.autostartDescription',
    // Per-server: there is nothing to auto-start on the server-less route.
    serverOnly: true,
    hiddenWhenManaged: true
  },
  {
    key: 'display',
    label: 'settings.sections.display',
    description: 'settings.sections.displayDescription'
  },
  {
    key: 'java',
    label: 'settings.sections.java',
    description: 'settings.sections.javaDescription',
    hiddenWhenManaged: true
  },
  {
    key: 'status-page',
    label: 'settings.sections.statusPage',
    description: 'settings.sections.statusPageDescription',
    hiddenWhenManaged: true
  },
  {
    key: 'mcp',
    label: 'settings.sections.mcp',
    description: 'settings.sections.mcpDescription',
    hiddenWhenManaged: true
  },
  {
    key: 'security',
    label: 'settings.sections.security',
    description: 'settings.sections.securityDescription',
    // Deliberately NOT gated on auth being enabled: this section is the only
    // way back once the password is turned off, so hiding it in that state
    // would make disabling a one-way door.
    hiddenWhenManaged: true
  }
]

/** Sections available in a given context, in index order. */
export function availableSettingsSections({ hasServer = false, managed = false, authEnabled = false } = {}) {
  return SETTINGS_SECTIONS.filter((section) => {
    if (section.serverOnly && !hasServer) return false
    if (section.hiddenWhenManaged && managed) return false
    if (section.requiresAuth && !authEnabled) return false
    return true
  })
}

/** Display name for a section key; '' when the key is unknown. */
export function settingsSectionLabel(key) {
  const label = SETTINGS_SECTIONS.find((section) => section.key === key)?.label
  return label ? t(label) : ''
}
