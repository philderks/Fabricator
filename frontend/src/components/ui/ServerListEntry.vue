<script setup>
import { computed, ref, watch } from 'vue'
import MotdLines from './MotdLines.vue'
import { motdText, wrapMotd } from '../../utils/motd'
import { t } from '../../i18n'

// A server as the Minecraft multiplayer list draws it, at GUI scale 2: icon,
// name, player count, ping and the MOTD's first two wrapped lines.
const props = defineProps({
  name: { type: String, default: '' },
  motd: { type: String, default: '' },
  iconUrl: { type: String, default: '' },
  players: { type: [Number, String], default: 0 },
  // A String while the Max Players input is cleared (v-model.number gives '').
  maxPlayers: { type: [Number, String], default: 20 }
})

const displayName = computed(() => props.name || t('servers.defaultName'))

// Laid out with the game's own glyph widths rather than the preview font's,
// so the wrap matches the client.
const lines = computed(() => wrapMotd(props.motd).slice(0, 2))

// The picture is decorative to a screen reader; this says what it shows.
const label = computed(() => {
  const state = t('serverEntry.players', { online: props.players, max: props.maxPlayers })
  return [displayName.value, motdText(lines.value), state].filter(Boolean).join('. ')
})

const hasIcon = ref(false)
watch(() => props.iconUrl, () => { hasIcon.value = false })
</script>

<template>
  <!-- Scrolls rather than shrinks on narrow screens, so the layout stays true. -->
  <div class="server-entry" role="img" :aria-label="label">
    <div class="server-entry__row">
      <span class="server-entry__icon">
        <img v-if="iconUrl" v-show="hasIcon" :src="iconUrl" alt="" @load="hasIcon = true" @error="hasIcon = false" />
        <span v-if="!hasIcon" aria-hidden="true">?</span>
      </span>
      <div class="server-entry__text">
        <div class="server-entry__head">
          <span class="server-entry__name">{{ displayName }}</span>
          <span class="server-entry__status">
            <span><span class="server-entry__gray">{{ players }}</span><span class="server-entry__dark">/</span><span class="server-entry__gray">{{ maxPlayers }}</span></span>
            <svg class="server-entry__ping" width="20" height="16" viewBox="0 0 10 8" aria-hidden="true">
              <rect v-for="bar in 5" :key="bar" :x="(bar - 1) * 2" :y="8 - bar - 3" width="1" :height="bar + 3" />
            </svg>
          </span>
        </div>
        <MotdLines :lines="lines" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.server-entry {
  overflow-x: auto;
  padding: var(--space-3);
  border-radius: var(--radius-sm);
  background: #0b0b0b;
}

.server-entry__row {
  display: flex;
  gap: 6px;
  width: max-content;
  padding: 2px;
  border: 2px solid #808080;
  background: #000;
  /* The face is declared in MotdLines. */
  font-family: 'Minecraft', var(--font-mono);
  /* One font pixel = 2px, the game's pixel at GUI scale 2. */
  font-size: 19.2px;
  line-height: 18px;
  white-space: pre;
  user-select: none;
}

.server-entry__icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 64px;
  height: 64px;
  flex-shrink: 0;
  background: #1f1f1f;
  color: #555;
  font-size: 32px;
}

.server-entry__icon img {
  width: 100%;
  height: 100%;
  image-rendering: pixelated;
}

/* MOTD_WIDTH (267 GUI px) at GUI scale 2. */
.server-entry__text {
  width: 534px;
  padding-top: 2px;
}

.server-entry__head {
  display: flex;
  justify-content: space-between;
  gap: var(--space-2);
  margin-bottom: 4px;
}

.server-entry__name {
  overflow: hidden;
  color: #fff;
  text-shadow: 2px 2px 0 #3f3f3f;
}

.server-entry__status {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  flex-shrink: 0;
}

.server-entry__gray {
  color: #aaa;
  text-shadow: 2px 2px 0 #2a2a2a;
}

.server-entry__dark {
  color: #555;
  text-shadow: 2px 2px 0 #151515;
}

.server-entry__ping {
  image-rendering: pixelated;
  shape-rendering: crispEdges;
  fill: #00ff21;
}
</style>
