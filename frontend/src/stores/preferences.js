/**
 * Client-side UI preferences (setup syntax).
 *
 * These are per-browser display choices that don't belong on the server: they
 * persist to localStorage so they survive reloads, and degrade gracefully to
 * in-memory defaults if storage is unavailable (private mode, quota, etc.).
 */

import { ref, watch } from 'vue'
import { defineStore } from 'pinia'

const STORAGE_KEY = 'fabricator.preferences'

function loadPersisted() {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEY)) || {}
  } catch {
    return {}
  }
}

function persist(patch) {
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...loadPersisted(), ...patch })
    )
  } catch {
    // Best-effort: preferences are non-critical if storage is unavailable.
  }
}

export const usePreferencesStore = defineStore('preferences', () => {
  const persisted = loadPersisted()

  // CPU display mode:
  //   'average' — raw usage divided by core count, a 0–100% system-load figure
  //               like Windows Task Manager (the default).
  //   'total'   — the raw psutil figure, which can exceed 100% on multi-core
  //               hosts (e.g. 400% on 4 fully-loaded cores).
  const cpuDisplayMode = ref(
    persisted.cpuDisplayMode === 'total' ? 'total' : 'average'
  )
  watch(cpuDisplayMode, (mode) => persist({ cpuDisplayMode: mode }))

  // Unit used to show and enter server memory allocation. 'GB' (default) or
  // 'MB' for finer control (e.g. 1536 MB). Purely how the value is presented —
  // the underlying allocation is identical either way.
  const memoryUnit = ref(persisted.memoryUnit === 'MB' ? 'MB' : 'GB')
  watch(memoryUnit, (unit) => persist({ memoryUnit: unit }))

  // Detailed JVM heap readout on the Overview (heap used/committed plus total
  // process memory). Off by default: fetching it runs jcmd against the server
  // every few seconds, which most people don't need.
  const showHeapStats = ref(persisted.showHeapStats === true)
  watch(showHeapStats, (on) => persist({ showHeapStats: on }))

  // Installed mods/plugins order: 'name' (Modrinth title, else filename — the
  // default) or 'filename'.
  const modSort = ref(persisted.modSort === 'filename' ? 'filename' : 'name')
  watch(modSort, (mode) => persist({ modSort: mode }))

  // Skin: 'modern' is the deep-blue/teal look shipped in this fork; 'classic'
  // restores the upstream orange-on-black palette for users who prefer it.
  // It is a per-browser choice, so no backend migration is involved.
  const uiDesign = ref(persisted.uiDesign === 'classic' ? 'classic' : 'modern')

  function applyDesign(design) {
    if (typeof document === 'undefined') return
    document.documentElement.dataset.design = design
    const meta = document.querySelector('meta[name="theme-color"]')
    if (meta) meta.content = design === 'classic' ? '#0f0f0f' : '#0a0f14'
  }

  watch(uiDesign, (design) => {
    persist({ uiDesign: design })
    applyDesign(design)
  }, { immediate: true })

  return { cpuDisplayMode, memoryUnit, showHeapStats, modSort, uiDesign }
})
