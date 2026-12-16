<script setup>
import { computed } from 'vue'
import { t } from '../../i18n'

const props = defineProps({
  status: {
    type: String,
    required: true,
    validator: (v) => ['running', 'starting', 'stopped', 'pending', 'installing', 'failed', 'unknown'].includes(v)
  },
  label: {
    type: String,
    default: ''
  },
  sub: {
    type: String,
    default: ''
  }
})

const STATUS_META = {
  running:    { dot: 'var(--success)', label: 'status.running' },
  starting:   { dot: 'var(--warning)', label: 'status.starting' },
  stopped:    { dot: 'var(--text-disabled)', label: 'status.stopped' },
  pending:    { dot: 'var(--warning)', label: 'status.pending' },
  installing: { dot: 'var(--primary)', label: 'status.installing' },
  failed:     { dot: 'var(--danger)', label: 'status.failed' },
  unknown:    { dot: 'var(--text-disabled)', label: 'status.unknown' }
}

const meta = computed(() => STATUS_META[props.status] || STATUS_META.unknown)
const displayLabel = computed(() => props.label || t(meta.value.label))
</script>

<template>
  <div class="status-pill" :class="`status-pill--${status}`">
    <span class="status-pill__dot" :style="{ background: meta.dot }"></span>
    <span class="status-pill__label">{{ displayLabel }}</span>
    <span v-if="sub" class="status-pill__sub">· {{ sub }}</span>
  </div>
</template>

<style scoped>
.status-pill {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-tertiary);
  border: 1px solid var(--border-color);
  font-size: var(--text-xs);
  /* Lets the pill shrink below its text's min-content width when it's a flex
     item in a tight row, handing the overflow to __sub's ellipsis below. */
  min-width: 0;
}

.status-pill__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}

.status-pill__label {
  color: var(--text-muted);
  font-weight: 500;
  /* The status word is the point of the pill — it never truncates. */
  white-space: nowrap;
}

.status-pill__sub {
  color: var(--text-disabled);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.status-pill--running .status-pill__label {
  color: var(--success);
}

.status-pill--starting .status-pill__label {
  color: var(--warning);
}
</style>
