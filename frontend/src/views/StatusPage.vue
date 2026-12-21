<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import MotdLines from '../components/ui/MotdLines.vue'
import StatusPill from '../components/ui/StatusPill.vue'
import { getPublicStatus } from '../api/statusPage'
import { copyToClipboard } from '../utils/clipboard'
import { formatUptime } from '../utils/format'
import { motdText, wrapMotd } from '../utils/motd'
import { t } from '../i18n'

// Public and unauthenticated: getPublicStatus is the only API call allowed here.

const POLL_MS = 20000

const title = ref('')
const servers = ref([])
const state = ref('loading') // 'loading' | 'ready' | 'disabled'
const failed = ref(false)

async function load() {
  try {
    const data = await getPublicStatus()
    title.value = data.title
    servers.value = data.servers.map((server) => {
      const motd = wrapMotd(server.motd).slice(0, 2)
      return { ...server, motd, motdLabel: motdText(motd) }
    })
    state.value = 'ready'
    failed.value = false
  } catch (err) {
    failed.value = err?.status !== 404
    if (!failed.value) state.value = 'disabled'
  }
}

let timer = null
function onVisibility() {
  clearInterval(timer)
  timer = null
  if (document.hidden) return
  load()
  timer = setInterval(load, POLL_MS)
}

const copiedIndex = ref(-1)
let copyTimer = null
async function copyAddress(index, address) {
  if (!await copyToClipboard(address)) return
  copiedIndex.value = index
  clearTimeout(copyTimer)
  copyTimer = setTimeout(() => { copiedIndex.value = -1 }, 2000)
}

function bars({ resources }) {
  return [
    { key: 'cpu', label: t('overview.cpu'), percent: resources?.cpuPercent },
    { key: 'ram', label: t('overview.ram'), percent: resources?.ramPercent }
  ].filter((bar) => typeof bar.percent === 'number')
}

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibility)
  // A background tab still needs its first load; onVisibility only loads when visible.
  if (document.hidden) load()
  onVisibility()
})

onUnmounted(() => {
  document.removeEventListener('visibilitychange', onVisibility)
  clearInterval(timer)
  clearTimeout(copyTimer)
})
</script>

<template>
  <main class="status-page">
    <p v-if="state === 'disabled'" class="status-page__message">{{ $t('statusPage.disabled') }}</p>
    <p v-else-if="state === 'loading'" class="status-page__message" role="status">
      {{ failed ? $t('statusPage.loadFailed') : $t('common.loading') }}
    </p>

    <template v-else>
      <h1 class="status-page__title">{{ title }}</h1>
      <p v-if="failed" class="status-page__stale" role="status">{{ $t('statusPage.stale') }}</p>
      <p v-if="!servers.length" class="status-page__message">{{ $t('statusPage.empty') }}</p>

      <article v-for="(server, index) in servers" :key="index" class="status-card">
        <header class="status-card__head">
          <img v-if="server.icon" class="status-card__icon" :src="server.icon" alt="" />
          <div class="status-card__identity">
            <h2 class="status-card__name">{{ server.name }}</h2>
            <p class="status-card__version">
              <span class="status-card__loader">{{ server.loader }}</span> {{ server.version }}
            </p>
          </div>
          <StatusPill
            :status="server.status"
            :label="server.status === 'stopping' ? $t('topbar.stopping') : ''"
          />
        </header>

        <div v-if="server.motdLabel" class="status-card__motd" role="img" :aria-label="server.motdLabel">
          <MotdLines class="status-card__motd-lines" :lines="server.motd" />
        </div>

        <dl class="status-card__stats">
          <div>
            <dt>{{ $t('overview.stats.players') }}</dt>
            <dd>{{ server.playersOnline }} / {{ server.playersMax }}</dd>
          </div>
          <div v-if="server.uptimeSeconds !== null">
            <dt>{{ $t('overview.stats.uptime') }}</dt>
            <dd>{{ formatUptime(server.uptimeSeconds) }}</dd>
          </div>
          <div v-if="typeof server.resources?.tps === 'number'">
            <dt>{{ $t('overview.stats.tps') }}</dt>
            <dd>{{ server.resources.tps.toFixed(1) }}</dd>
          </div>
        </dl>

        <ul v-if="server.playerNames?.length" class="status-card__players" :aria-label="$t('statusPage.onlinePlayers')">
          <li v-for="name in server.playerNames" :key="name">{{ name }}</li>
        </ul>

        <div v-for="bar in bars(server)" :key="bar.key" class="status-card__usage">
          <span>{{ bar.label }}</span>
          <div class="status-card__bar">
            <div class="status-card__bar-fill" :style="{ width: `${bar.percent}%` }"></div>
          </div>
          <span class="status-card__percent">{{ bar.percent }}%</span>
        </div>

        <div v-if="server.address" class="status-card__address">
          <code>{{ server.address }}</code>
          <button
            type="button"
            class="status-card__copy"
            :class="{ 'is-confirmed': copiedIndex === index }"
            :aria-label="copiedIndex === index ? $t('common.copied') : $t('overview.copyAddress')"
            @click="copyAddress(index, server.address)"
          >{{ copiedIndex === index ? $t('common.copied') : $t('common.copy') }}</button>
        </div>
      </article>
    </template>
  </main>
</template>

<style scoped>
.status-page {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  width: 100%;
  max-width: 640px;
  min-height: 100dvh;
  margin: 0 auto;
  padding: var(--space-8) var(--space-4);
  color: var(--text-secondary);
}

.status-page__title {
  margin: 0;
  font-size: var(--text-lg);
  font-weight: 600;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.status-page__message {
  margin: var(--space-8) 0;
  text-align: center;
  font-size: var(--text-sm);
  color: var(--text-muted);
}

.status-page__stale {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--warning);
}

.status-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4);
  background: var(--bg-secondary);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
}

.status-card__head {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.status-card__icon {
  width: 48px;
  height: 48px;
  flex-shrink: 0;
  border-radius: var(--radius-sm);
  image-rendering: pixelated;
}

.status-card__identity {
  flex: 1;
  min-width: 0;
}

.status-card__name {
  margin: 0;
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.status-card__version {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.status-card__loader {
  text-transform: capitalize;
}

/* The server list's own black, so every MOTD colour reads as it does in-game. */
.status-card__motd {
  overflow-x: auto;
  padding: var(--space-3);
  border-radius: var(--radius-sm);
  background: #000;
}

/* The MOTD is laid out at a fixed width; shrink it to fit a phone. */
@media (max-width: 640px) {
  .status-card__motd-lines {
    zoom: 0.5;
  }
}

.status-card__stats {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2) var(--space-6);
  margin: 0;
}

.status-card__stats dt {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.status-card__stats dd {
  margin: 0;
  font-size: var(--text-sm);
  font-weight: 500;
  color: var(--text-primary);
}

.status-card__players {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1);
  margin: 0;
  padding: 0;
  list-style: none;
}

.status-card__players li {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-tertiary);
  font-size: var(--text-xs);
}

.status-card__usage {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  font-size: var(--text-xs);
}

.status-card__usage > span {
  min-width: 2.5rem;
}

.status-card__bar {
  flex: 1;
  height: 4px;
  overflow: hidden;
  border-radius: var(--radius-pill);
  background: var(--bg-tertiary);
}

.status-card__bar-fill {
  height: 100%;
  border-radius: var(--radius-pill);
  background: var(--primary);
}

.status-card__percent {
  text-align: right;
  color: var(--text-muted);
}

.status-card__address {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
}

.status-card__address code {
  min-width: 0;
  font-family: var(--font-mono);
  font-size: var(--text-sm);
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.status-card__copy {
  flex-shrink: 0;
  padding: 2px 8px;
  background: var(--bg-tertiary);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  color: var(--text-muted);
  font-family: inherit;
  font-size: var(--text-xs);
  cursor: pointer;
}

.status-card__copy:hover {
  border-color: var(--primary);
  color: var(--primary);
}

.status-card__copy:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 2px;
}

.status-card__copy.is-confirmed {
  border-color: var(--success);
  color: var(--success);
}
</style>
