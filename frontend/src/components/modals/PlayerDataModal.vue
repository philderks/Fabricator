<script setup>
/** View of a player's saved data file, with one-move inventory edits or health/hunger edits while the server is stopped (#128). */
import { computed, nextTick, ref, watch } from 'vue'
import BaseModal from './BaseModal.vue'
import ItemSlot from '../players/ItemSlot.vue'
import StatCard from '../ui/StatCard.vue'
import AppButton from '../ui/AppButton.vue'
import { editPlayerStats, getPlayerData, movePlayerInventoryItem } from '../../api/players'
import { relativeTime } from '../../utils/relativeTime'
import { describeId } from '../../utils/minecraftId'
import { confirmMove, confirmQuantity, quantityMax, selectCell, slotFor } from '../../utils/inventoryEdit'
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
  savedNotice.value = ''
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

const editing = ref(false)
const selection = ref(null)
const saving = ref(false)
const saveError = ref('')
const savedNotice = ref('')
const editButton = ref(null)
const removing = ref(false)
const removeButton = ref(null)
const cancelRemoveButton = ref(null)

const editingStats = ref(false)
const statsButton = ref(null)
const health = ref('')
const hunger = ref('')
const respawn = ref({ x: '', y: '', z: '' })

function stopEditing() {
  editing.value = false
  editingStats.value = false
  selection.value = null
  removing.value = false
}

// Any open, close or player/server switch drops edit state and invalidates in-flight responses.
watch(() => [props.show, props.serverId, props.uuid], ([show]) => {
  stopEditing()
  saving.value = false
  saveError.value = ''
  if (show) load()
  else latestRequest++
}, { immediate: true })

const canEdit = computed(() => typeof data.value?.inventoryRevision === 'string' && !data.value.online)

// Raw input string (not v-model.number) so confirmQuantity can refuse blanks, decimals and exponents.
const quantity = ref('')
watch(() => selection.value?.source, (source) => { quantity.value = source?.item ? String(source.item.count) : '' })

/** The picked stack while its count can be changed: no target yet and some other valid count exists. */
const quantityItem = computed(() => {
  const { source, target } = selection.value ?? {}
  return source?.item && !target && quantityMax(source.item) > 1 ? source.item : null
})
const quantityDirty = computed(() => !!quantityItem.value && quantity.value !== String(quantityItem.value.count))
const quantityPayload = computed(() => confirmQuantity(selection.value, data.value?.inventoryRevision, quantity.value))
const quantityHint = computed(() => {
  const item = quantityItem.value
  if (!item) return ''
  return item.maxStackSize == null
    ? t('players.data.edit.quantityHintReduce', { count: item.count })
    : t('players.data.edit.quantityHint', { count: item.count, max: quantityMax(item) })
})

// confirmQuantity needs no target and confirmMove needs one, so at most one applies.
const payload = computed(() => confirmMove(selection.value, data.value?.inventoryRevision) ?? quantityPayload.value)

function startEditing() {
  saveError.value = ''
  savedNotice.value = ''
  selection.value = null
  editing.value = true
}

// The server lists what it can safely write; a missing list means nothing is editable.
const editable = (name) => Array.isArray(data.value?.editableStats) && data.value.editableStats.includes(name)
// Health is only editable against a known max of at least 1, since the server rejects it otherwise.
const canEditHealth = computed(() => editable('health') && data.value.health != null && data.value.maxHealth != null && data.value.maxHealth >= 1)
const canEditHunger = computed(() => editable('foodLevel') && data.value.foodLevel != null)
// Only an existing respawn point with integer coordinates is editable; a missing one is never created.
const canEditRespawn = computed(() => {
  const pos = data.value?.respawn?.position
  return editable('respawn') && !!pos && ['x', 'y', 'z'].every((k) => Number.isInteger(pos[k]))
})
const canEditStats = computed(() => canEdit.value && (canEditHealth.value || canEditHunger.value || canEditRespawn.value))
const healthMax = computed(() => Math.min(data.value?.maxHealth ?? 1024, 1024))

/** Shortest decimal that reads back as the same Float32 (19.4, not 19.399999618530273); else the full value. */
function shortFloat(value) {
  for (let digits = 1; digits <= 9; digits++) {
    const text = String(Number(value.toPrecision(digits)))
    if (Math.fround(Number(text)) === value) return text
  }
  return String(value)
}

// Untouched drafts are the stored value's short form, and any draft naming the same Float32 is unchanged.
function draftState(draft, stored, valid) {
  if (stored == null || draft === shortFloat(stored)) return 'same'
  if (!valid(draft)) return 'invalid'
  return Math.fround(Number(draft)) === stored ? 'same' : 'changed'
}
const healthState = computed(() => draftState(health.value, canEditHealth.value ? data.value.health : null,
  (v) => /^\d+(\.\d+)?$/.test(v) && Number(v) >= 1 && Number(v) <= healthMax.value))
const hungerState = computed(() => draftState(hunger.value, canEditHunger.value ? data.value.foodLevel : null,
  (v) => /^\d+$/.test(v) && Number(v) <= 20))

const RESPAWN_LIMITS = { x: 29999984, y: [-64, 319], z: 29999984 }
// Untouched respawn never blocks, even outside policy; once any coordinate differs, all three must be in policy.
const respawnStates = computed(() => {
  const pos = canEditRespawn.value ? data.value.respawn.position : null
  const keys = ['x', 'y', 'z']
  const touched = !!pos && keys.some((k) => respawn.value[k] !== String(pos[k]))
  return Object.fromEntries(keys.map((k) => {
    const draft = respawn.value[k]
    const [min, max] = k === 'y' ? RESPAWN_LIMITS.y : [-RESPAWN_LIMITS[k], RESPAWN_LIMITS[k]]
    if (!touched) return [k, 'same']
    if (!/^-?\d+$/.test(draft) || Number(draft) < min || Number(draft) > max) return [k, 'invalid']
    return [k, Number(draft) === pos[k] ? 'same' : 'changed']
  }))
})

/** PATCH body with only the changed stats, or null while nothing changed or a draft is invalid. */
const statsPayload = computed(() => {
  const revision = data.value?.inventoryRevision
  const respawnChanged = Object.values(respawnStates.value).includes('changed')
  const states = [healthState.value, hungerState.value, ...Object.values(respawnStates.value)]
  if (!editingStats.value || typeof revision !== 'string' || states.includes('invalid') || !states.includes('changed')) return null
  const { x, y, z } = respawn.value
  return {
    revision,
    ...(healthState.value === 'changed' && { health: Number(health.value) }),
    ...(hungerState.value === 'changed' && { foodLevel: Number(hunger.value) }),
    ...(respawnChanged && { respawn: { x: Number(x), y: Number(y), z: Number(z) } }),
  }
})
const saturationDrop = computed(() => {
  const food = statsPayload.value?.foodLevel
  const saturation = data.value?.saturation
  return food != null && saturation != null && food < saturation
    ? t('players.data.stats.saturationDrop', { from: shortFloat(saturation), to: food })
    : ''
})

function startStats() {
  saveError.value = ''
  savedNotice.value = ''
  health.value = canEditHealth.value ? shortFloat(data.value.health) : ''
  hunger.value = canEditHunger.value ? String(data.value.foodLevel) : ''
  const pos = canEditRespawn.value ? data.value.respawn.position : {}
  respawn.value = { x: String(pos.x ?? ''), y: String(pos.y ?? ''), z: String(pos.z ?? '') }
  editingStats.value = true
}

async function cancelStats() {
  stopEditing()
  await nextTick()
  statsButton.value?.$el?.focus()
}

const isCell = (cell, section, index) => cell?.section === section && cell.index === index

/** PATCH body removing the picked stack, offered only while a source is picked and no target. */
const removal = computed(() => {
  const { source, target } = selection.value ?? {}
  const revision = data.value?.inventoryRevision
  const from = source?.item && !target && typeof revision === 'string' ? slotFor(source.section, source.index) : null
  return from && { revision, container: from.container, source: from.slot, remove: true }
})

const removeQuestion = computed(() => {
  const source = selection.value?.source
  return source ? t('players.data.edit.removeQuestion', { item: itemName(source.item), slot: slotName(source.section, source.index) }) : ''
})

async function stageRemoval() {
  if (!removal.value || saving.value) return
  removing.value = true
  await nextTick()
  cancelRemoveButton.value?.$el?.focus()
}

async function cancelRemoval() {
  removing.value = false
  await nextTick()
  removeButton.value?.$el?.focus()
}

function confirmRemoval(event) {
  // detail > 1 is the tail of a double-click, not a separate deliberate press.
  if (event.detail > 1 || !removing.value) return
  save(removal.value)
}

function pick(section, index, item) {
  if (saving.value || removing.value) return
  selection.value = selectCell(selection.value, { section, index, item })
}

/** Once a stack is picked, only its own container can receive it; an edited quantity blocks moves entirely. */
function blocked(section, index) {
  const source = selection.value?.source
  if (!source || selection.value.target) return false
  if (quantityDirty.value) return !isCell(source, section, index)
  return slotFor(section, 0).container !== slotFor(source.section, 0).container
}

function itemName(item) {
  if (!item) return t('players.data.edit.empty')
  const name = item.customName || describeId(item.id).name
  return item.count > 1 ? `${item.count}× ${name}` : name
}

const slotName = (section, index) =>
  t('players.data.edit.slot', { section: t(`players.data.${section}`), n: index + 1 })

const cellLabel = (section, index, item) => `${slotName(section, index)}: ${itemName(item)}`

const description = computed(() => {
  const { source, target } = selection.value ?? {}
  if (!source) return t('players.data.edit.help')
  if (!target && quantityPayload.value) {
    return t('players.data.edit.quantitySet', { item: itemName(source.item), slot: slotName(source.section, source.index), count: quantityPayload.value.count })
  }
  if (!target && quantityDirty.value) {
    return t('players.data.edit.quantityInvalid', { max: quantityMax(source.item), count: source.item.count })
  }
  if (!target) return t('players.data.edit.pickTarget', { item: itemName(source.item) })
  const values = {
    item: itemName(source.item),
    from: slotName(source.section, source.index),
    other: itemName(target.item),
    to: slotName(target.section, target.index),
  }
  return t(target.item ? 'players.data.edit.swap' : 'players.data.edit.move', values)
})

async function save(body = payload.value) {
  if (!body || saving.value) return
  const stats = editingStats.value
  const keys = stats ? 'players.data.stats' : 'players.data.edit'
  const request = latestRequest
  saving.value = true
  saveError.value = ''
  try {
    await (stats ? editPlayerStats : movePlayerInventoryItem)(props.serverId, props.uuid, body)
  } catch (e) {
    if (request !== latestRequest) return
    saving.value = false
    selection.value = null
    removing.value = false
    // 409 covers both a stale revision and a running server; the API message says which.
    if (e.status === 409) {
      saveError.value = e.message || t(`${keys}.stale`)
      stopEditing()
      load()
    } else {
      saveError.value = e.message || t(`${keys}.saveFailed`)
    }
    return
  }
  if (request !== latestRequest) return
  saving.value = false
  stopEditing()
  const reloading = load()
  const reload = latestRequest
  await reloading
  // Close, player/server switch or another reload bumps latestRequest; then neither announce nor steal focus.
  if (reload !== latestRequest || !data.value) return
  savedNotice.value = t(`${keys}.saved`)
  await nextTick()
  if (reload === latestRequest) (stats ? statsButton : editButton).value?.$el?.focus()
}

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

      <div class="pd__edit">
        <template v-if="editing">
          <p class="pd__state pd__edit-description" aria-live="polite">{{ description }}</p>
          <p class="pd__state">{{ $t('players.data.edit.backup') }}</p>
        </template>
        <div v-else-if="editingStats" class="pd__stats">
          <div v-if="canEditHealth" class="pd__quantity">
            <label for="pd-health" class="pd__quantity-label">{{ $t('players.data.stats.health') }}</label>
            <input
              id="pd-health"
              class="pd__quantity-input"
              type="number"
              inputmode="decimal"
              min="1"
              step="any"
              :max="healthMax"
              :value="health"
              :disabled="saving"
              :aria-invalid="healthState === 'invalid'"
              aria-describedby="pd-health-hint"
              @input="health = $event.target.value"
            />
            <span id="pd-health-hint" class="pd__slot-label">{{ $t('players.data.stats.healthHint', { max: healthMax }) }}</span>
          </div>
          <div v-if="canEditHunger" class="pd__quantity">
            <label for="pd-hunger" class="pd__quantity-label">{{ $t('players.data.stats.hunger') }}</label>
            <input
              id="pd-hunger"
              class="pd__quantity-input"
              type="number"
              inputmode="numeric"
              min="0"
              max="20"
              step="1"
              :value="hunger"
              :disabled="saving"
              :aria-invalid="hungerState === 'invalid'"
              aria-describedby="pd-hunger-hint"
              @input="hunger = $event.target.value"
            />
            <span id="pd-hunger-hint" class="pd__slot-label">{{ $t('players.data.stats.hungerHint') }}</span>
          </div>
          <fieldset v-if="canEditRespawn" class="pd__respawn" aria-describedby="pd-respawn-hint">
            <legend class="pd__quantity-label">{{ $t('players.data.stats.respawn', { dimension: data.respawn.dimension }) }}</legend>
            <div v-for="k in ['x', 'y', 'z']" :key="k" class="pd__quantity">
              <label :for="`pd-respawn-${k}`" class="pd__quantity-label">{{ $t(`players.data.stats.respawn${k.toUpperCase()}`) }}</label>
              <input
                :id="`pd-respawn-${k}`"
                class="pd__quantity-input pd__respawn-input"
                type="text"
                :value="respawn[k]"
                :disabled="saving"
                :aria-invalid="respawnStates[k] === 'invalid'"
                @input="respawn[k] = $event.target.value"
              />
            </div>
            <span id="pd-respawn-hint" class="pd__slot-label">{{ $t('players.data.stats.respawnHint') }}</span>
          </fieldset>
          <p v-if="saturationDrop" class="pd__state pd__edit-description" aria-live="polite">{{ saturationDrop }}</p>
          <p class="pd__state">{{ $t('players.data.edit.backup') }}</p>
        </div>
        <div v-else-if="canEdit" class="pd__confirm-actions">
          <AppButton ref="editButton" variant="ghost" size="sm" @click="startEditing">
            {{ $t('players.data.edit.start') }}
          </AppButton>
          <AppButton v-if="canEditStats" ref="statsButton" variant="ghost" size="sm" @click="startStats">
            {{ $t('players.data.stats.start') }}
          </AppButton>
        </div>
        <p v-else class="pd__state">{{ $t('players.data.edit.readOnly') }}</p>
        <p v-if="saveError" class="pd__state pd__state--error" role="alert">{{ saveError }}</p>
        <p v-if="savedNotice" class="pd__state" role="status">{{ savedNotice }}</p>
      </div>

      <section v-for="grid in grids" :key="grid.key">
        <h3 class="pd__heading">{{ $t(`players.data.${grid.key}`) }}</h3>
        <div class="pd__scroll">
          <div class="pd__grid">
            <template v-if="editing">
              <button
                v-for="(item, i) in grid.cells"
                :key="i"
                type="button"
                class="pd__cell"
                :class="{
                  'pd__cell--source': isCell(selection?.source, grid.key, i),
                  'pd__cell--target': isCell(selection?.target, grid.key, i),
                }"
                :aria-label="cellLabel(grid.key, i, item)"
                :aria-pressed="isCell(selection?.source, grid.key, i) || isCell(selection?.target, grid.key, i)"
                :disabled="saving || removing || blocked(grid.key, i)"
                @click="pick(grid.key, i, item)"
              >
                <ItemSlot :item="item" />
              </button>
            </template>
            <template v-else>
              <ItemSlot v-for="(item, i) in grid.cells" :key="i" :item="item" />
            </template>
          </div>
        </div>
      </section>
    </div>

    <template v-if="(editing || editingStats) && data" #footer>
      <!-- In the footer so question and buttons stay visible together however far the body is scrolled. -->
      <div v-if="editingStats" class="pd__confirm">
        <div class="pd__confirm-actions">
          <AppButton variant="ghost" size="md" :disabled="saving" @click="cancelStats">
            {{ $t('common.cancel') }}
          </AppButton>
          <AppButton variant="primary" size="md" :disabled="!statsPayload || saving" :loading="saving" @click="save(statsPayload)">
            {{ $t('common.save') }}
          </AppButton>
        </div>
      </div>
      <div v-else-if="removing" class="pd__confirm" role="group" aria-labelledby="pd-remove-question">
        <p id="pd-remove-question" class="pd__confirm-question">{{ removeQuestion }}</p>
        <div class="pd__confirm-actions">
          <AppButton ref="cancelRemoveButton" variant="ghost" size="md" :disabled="saving" @click="cancelRemoval">
            {{ $t('common.cancel') }}
          </AppButton>
          <AppButton variant="danger" size="md" :disabled="!removal || saving" :loading="saving" @click="confirmRemoval">
            {{ $t('players.data.edit.removeConfirm') }}
          </AppButton>
        </div>
      </div>
      <div v-else class="pd__confirm">
        <div v-if="quantityItem" class="pd__quantity">
          <label for="pd-quantity" class="pd__quantity-label">{{ $t('players.data.edit.quantity') }}</label>
          <input
            id="pd-quantity"
            class="pd__quantity-input"
            type="number"
            inputmode="numeric"
            min="1"
            step="1"
            :max="quantityMax(quantityItem)"
            :value="quantity"
            :disabled="saving"
            :aria-invalid="quantityDirty && !quantityPayload"
            aria-describedby="pd-quantity-hint"
            @input="quantity = $event.target.value"
          />
          <span id="pd-quantity-hint" class="pd__slot-label">{{ quantityHint }}</span>
        </div>
        <div class="pd__confirm-actions">
          <AppButton v-if="removal" ref="removeButton" variant="ghost" size="md" :disabled="saving" @click="stageRemoval">
            {{ $t('players.data.edit.remove') }}
          </AppButton>
          <AppButton variant="ghost" size="md" :disabled="saving" @click="stopEditing">
            {{ $t('common.cancel') }}
          </AppButton>
          <AppButton variant="primary" size="md" :disabled="!payload || saving" :loading="saving" @click="save()">
            {{ $t('common.save') }}
          </AppButton>
        </div>
      </div>
    </template>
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

.pd__edit {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--space-1);
}
.pd__edit-description { color: var(--text-primary); }
.pd__stats {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  max-width: 100%;
}

.pd__cell {
  min-width: 0;
  padding: 0;
  background: none;
  border: 0;
  border-radius: var(--radius-sm);
  font: inherit;
  text-align: inherit;
  cursor: pointer;
}
.pd__cell:focus-visible { outline: 2px solid var(--text-primary); outline-offset: 2px; }
.pd__cell:disabled { cursor: not-allowed; opacity: 0.4; }
/* Source and target differ by line style too, not only by colour. */
.pd__cell--source { outline: 3px solid var(--primary); outline-offset: 1px; }
.pd__cell--target { outline: 3px dashed var(--info); outline-offset: 1px; }

.pd__confirm {
  flex: 1;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-2) var(--space-3);
}
.pd__confirm-question {
  flex: 1 1 12rem;
  margin: 0;
  color: var(--text-primary);
  font-weight: 600;
  overflow-wrap: anywhere;
}
.pd__confirm-actions { display: flex; gap: var(--space-3); }

.pd__quantity {
  flex: 1 1 12rem;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-1) var(--space-2);
}
.pd__quantity-label { color: var(--text-primary); font-weight: 600; }
.pd__quantity-input { width: 5rem; }
.pd__quantity-input[aria-invalid='true'] { border-color: var(--danger); }
/* .pd__stats is a column, where a 12rem flex-basis would become row height. */
.pd__stats .pd__quantity { flex: 0 0 auto; }
.pd__respawn {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-3);
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
}
.pd__respawn > legend { padding: 0; margin-bottom: var(--space-1); overflow-wrap: anywhere; }
/* Room for -29999984. */
.pd__respawn-input { width: 12ch; max-width: 100%; font-variant-numeric: tabular-nums; }

@media (max-width: 768px) {
  .pd__confirm-actions { flex: 1 1 100%; }
  .pd__confirm-actions > * { flex: 1; }
  .pd__vitals { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
