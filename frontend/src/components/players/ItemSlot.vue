<script setup>
import { computed } from 'vue'
import { describeId } from '../../utils/minecraftId'

const props = defineProps({
  /** `{ id, count, customName? }`, or null for an empty slot. */
  item: { type: Object, default: null },
})

const label = computed(() => (props.item ? describeId(props.item.id) : null))
const tooltip = computed(() =>
  props.item ? [props.item.customName, props.item.id].filter(Boolean).join('\n') : null
)
</script>

<template>
  <div class="item-slot" :title="tooltip">
    <template v-if="item">
      <span v-if="label.namespace" class="item-slot__namespace">{{ label.namespace }}</span>
      <span class="item-slot__name">{{ label.name }}</span>
      <span v-if="item.count > 1" class="item-slot__count">{{ item.count }}</span>
    </template>
  </div>
</template>

<style scoped>
.item-slot {
  display: flex;
  flex-direction: column;
  min-width: 0;
  height: 64px;
  padding: var(--space-1);
  overflow: hidden;
  background: var(--bg-tertiary);
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  font-size: 10px;
  line-height: var(--leading-tight);
}
.item-slot__namespace {
  flex-shrink: 0;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.item-slot__name {
  min-height: 0;
  overflow: hidden;
  overflow-wrap: anywhere;
  color: var(--text-primary);
}
.item-slot__count {
  flex-shrink: 0;
  margin-top: auto;
  align-self: flex-end;
  font-weight: 600;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
</style>
