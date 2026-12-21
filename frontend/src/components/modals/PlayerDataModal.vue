<script setup>
/** Read-only view of a player's saved data file (#128). */
import { computed, ref, watch } from 'vue'
import BaseModal from './BaseModal.vue'
import ItemSlot from '../players/ItemSlot.vue'
import StatCard from '../ui/StatCard.vue'
import { getPlayerData } from '../../api/players'
import { relativeTime } from '../../utils/relativeTime'
import { describeId } from '../../utils/minecraftId'
import { t } from '../../i18n'

const props = defineProps({
  show: { type: Boolean, required: true },
  serverId: { type: String, default: '' },
  uuid: { type: String, default: '' },
  name: { type: String, default: '' },
})

const emit = defineEmits(['close'])

const EQUIPMENT_SLOTS = ['head', 'chest', 'legs', 'feet', 'offhand']

const data = ref(null)
const loading = ref(false)
const missing = ref(false)
const error = ref('')
let latestRequest = 0

async function load() {
  const request = ++latestRequest
  loading.value = true
  data.value = null
  missing.value = false
  error.value = ''
  try {
    const result = await getPlayerData(props.serverId, props.uuid)
    if (request === latestRequest) data.value = result
  } catch (e) {
    if (request !== latestRequest) return
    if (e.status === 404) missing.value = true
    else error.value = e.message || t('players.data.loadFailed')
  } finally {
    if (request === latestRequest) loading.value = false
  }
}

watch(() => [props.show, props.uuid], ([show]) => { if (show) load() }, { immediate: true })

const round = (value) => (value == null ? '—' : Number(value.toFixed(1)))

function place(position, dimension) {
  const coords = position ? [position.x, position.y, position.z].map(round).join(' / ') : '—'
  if (!dimension) return coords
  const { name, namespace } = describeId(dimension)
  return `${coords} · ${namespace ? `${name} (${namespace})` : name}`
}

/** `length` cells from slot `first` on, null where the slot is empty. */
function cells(items, first, length) {
  const bySlot = new Map(items.map((item) => [item.slot, item]))
  return Array.from({ length }, (_, i) => bySlot.get(first + i) ?? null)
}

const grids = computed(() => [
  { key: 'inventory', cells: cells(data.value.inventory, 9, 27) },
  { key: 'hotbar', cells: cells(data.value.inventory, 0, 9) },
  { key: 'enderChest', cells: cells(data.value.enderChest, 0, 27) },
])
</script>

<template>
  <BaseModal :show="show" :title="name" size="large" @close="emit('close')">
    <p v-if="loading" class="pd__state">{{ $t('players.data.loading') }}</p>
    <p v-else-if="missing" class="pd__state">{{ $t('players.data.none') }}</p>
    <p v-else-if="error" class="pd__state pd__state--error" role="alert">{{ error }}</p>

    <div v-else-if="data" class="pd">
      <p class="pd__state">
        {{ $t('players.data.saved', { when: relativeTime(new Date(data.savedAt)) }) }}
        <template v-if="data.online"><br />{{ $t('players.data.onlineNote') }}</template>
      </p>

      <div class="pd__vitals">
        <StatCard
          :label="$t('players.data.health')"
          :value="round(data.health)"
          :unit="data.maxHealth == null ? '' : `/ ${round(data.maxHealth)}`"
        />
        <StatCard :label="$t('players.data.food')" :value="round(data.foodLevel)" />
        <StatCard :label="$t('players.data.saturation')" :value="round(data.saturation)" />
        <StatCard :label="$t('players.data.xpLevel')" :value="round(data.xpLevel)" />
        <StatCard
          :label="$t('players.data.gameMode')"
          :value="data.gameMode ? $t(`players.data.gameModes.${data.gameMode}`) : '—'"
        />
      </div>

      <dl class="pd__places">
        <dt>{{ $t('players.data.position') }}</dt>
        <dd :title="data.dimension">{{ place(data.position, data.dimension) }}</dd>
        <dt>{{ $t('players.data.respawn') }}</dt>
        <dd v-if="data.respawn" :title="data.respawn.dimension">{{ place(data.respawn.position, data.respawn.dimension) }}</dd>
        <dd v-else>{{ $t('players.data.respawnNotSet') }}</dd>
      </dl>

      <section>
        <h3 class="pd__heading">{{ $t('players.data.equipment') }}</h3>
        <div class="pd__equipment">
          <div v-for="slot in EQUIPMENT_SLOTS" :key="slot">
            <span class="pd__slot-label">{{ $t(`players.data.slots.${slot}`) }}</span>
            <ItemSlot :item="data.equipment[slot]" />
          </div>
        </div>
      </section>

      <section v-for="grid in grids" :key="grid.key">
        <h3 class="pd__heading">{{ $t(`players.data.${grid.key}`) }}</h3>
        <div class="pd__scroll">
          <div class="pd__grid">
            <ItemSlot v-for="(item, i) in grid.cells" :key="i" :item="item" />
          </div>
        </div>
      </section>
    </div>
  </BaseModal>
</template>

<style scoped>
.pd {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.pd__state {
  margin: 0;
  color: var(--text-muted);
  font-size: var(--text-sm);
}
.pd__state--error { color: var(--danger); }

.pd__vitals,
.pd__equipment {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: var(--space-2);
}

.pd__places {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: var(--space-1) var(--space-4);
  margin: 0;
}
.pd__places dt { color: var(--text-muted); }
.pd__places dd {
  margin: 0;
  color: var(--text-primary);
  overflow-wrap: anywhere;
}

.pd__heading {
  margin: 0 0 var(--space-2);
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--text-primary);
}

.pd__slot-label {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

/* Nine columns can't shrink to a phone's width and stay readable, so they
   scroll sideways there. */
.pd__scroll { overflow-x: auto; }
.pd__grid {
  display: grid;
  grid-template-columns: repeat(9, minmax(64px, 1fr));
  gap: var(--space-1);
}

@media (max-width: 768px) {
  .pd__vitals { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
