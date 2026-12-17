<script setup>
import { ref, watch, computed } from 'vue'
import BaseModal from './BaseModal.vue'
import AppButton from '../ui/AppButton.vue'
import { t } from '../../i18n'

const props = defineProps({
  show: {
    type: Boolean,
    required: true
  },
  uploading: {
    type: Boolean,
    default: false
  },
  /** Upload percentage 0–100, or -1 when indeterminate. */
  uploadPct: {
    type: Number,
    default: 0
  },
  activeJob: {
    type: Object,
    default: null
  },
  /** Other servers whose world can be copied in ({ id, name }). */
  servers: {
    type: Array,
    default: () => []
  }
})

const emit = defineEmits(['confirm', 'confirm-server', 'cancel', 'cancel-upload'])

const ACCEPT = '.zip,.tar,.tar.gz,.tgz'

const file = ref(null)
const source = ref('upload')
const sourceServerId = ref('')
const localError = ref(null)
const fileInput = ref(null)

watch(
  () => props.show,
  (open) => {
    if (open) {
      file.value = null
      source.value = 'upload'
      sourceServerId.value = ''
      localError.value = null
    }
  }
)

const jobActive = computed(() => props.activeJob?.active)
const busy = computed(() => props.uploading || jobActive.value)

const fileSizeLabel = computed(() => {
  if (!file.value) return ''
  const mb = file.value.size / (1024 * 1024)
  if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`
  return `${mb.toFixed(1)} MB`
})

const indeterminate = computed(() => props.uploadPct < 0)

function looksLikeArchive(name) {
  const lower = name.toLowerCase()
  return lower.endsWith('.zip') || lower.endsWith('.tar')
    || lower.endsWith('.tar.gz') || lower.endsWith('.tgz')
}

function onFileChange(event) {
  const picked = event.target.files?.[0] || null
  if (picked && !looksLikeArchive(picked.name)) {
    localError.value = t('backups.import.badType')
    file.value = null
    return
  }
  localError.value = null
  file.value = picked
}

function onConfirm() {
  if (source.value === 'server') {
    if (!sourceServerId.value) {
      localError.value = t('backups.import.chooseServer')
      return
    }
    localError.value = null
    emit('confirm-server', sourceServerId.value)
    return
  }
  if (!file.value) {
    localError.value = t('backups.import.chooseFile')
    return
  }
  localError.value = null
  emit('confirm', file.value)
}

function onCancel() {
  if (busy.value) return
  emit('cancel')
}
</script>

<template>
  <BaseModal
    :show="props.show"
    :title="$t('backups.importWorld')"
    size="small"
    :close-on-escape="!busy"
    @close="onCancel"
  >
    <div class="import-world-modal">
      <i18n-t keypath="backups.import.intro" tag="p" class="import-world-modal__intro">
        <template #zip><code>.zip</code></template>
        <template #tar><code>.tar</code></template>
        <template #targz><code>.tar.gz</code></template>
      </i18n-t>

      <!-- Warning: destructive + stops the server -->
      <i18n-t keypath="backups.import.warning" tag="div" class="import-world-modal__warning" role="note">
        <template #headsUp><strong>{{ $t('backups.import.headsUp') }}</strong></template>
        <template #replaced><strong>{{ $t('backups.import.replaced') }}</strong></template>
      </i18n-t>

      <fieldset class="import-world-modal__source">
        <legend class="import-world-modal__label">{{ $t('backups.import.source') }}</legend>
        <label>
          <input v-model="source" type="radio" value="upload" :disabled="busy">
          <span>{{ $t('backups.import.sourceUpload') }}</span>
        </label>
        <label>
          <input v-model="source" type="radio" value="server" :disabled="busy">
          <span>{{ $t('backups.import.sourceServer') }}</span>
        </label>
      </fieldset>

      <div v-if="source === 'server'" class="import-world-modal__field">
        <label class="import-world-modal__label" for="iw-server">{{ $t('backups.import.server') }}</label>
        <select
          id="iw-server"
          v-model="sourceServerId"
          class="import-world-modal__input"
          :disabled="busy || !props.servers.length"
        >
          <option value="" disabled>{{ props.servers.length ? $t('backups.import.chooseServer') : $t('backups.import.noOtherServers') }}</option>
          <option v-for="s in props.servers" :key="s.id" :value="s.id">{{ s.name || s.id }}{{ s.version ? ` (${s.version})` : '' }}</option>
        </select>
        <span class="import-world-modal__hint">{{ $t('backups.import.serverHint') }}</span>
      </div>

      <div v-else class="import-world-modal__field">
        <label class="import-world-modal__label" for="iw-file">{{ $t('backups.import.archive') }}</label>
        <input
          id="iw-file"
          ref="fileInput"
          type="file"
          class="import-world-modal__input"
          :accept="ACCEPT"
          :disabled="busy"
          @change="onFileChange"
        />
        <span v-if="file" class="import-world-modal__hint import-world-modal__hint--mono">
          {{ file.name }} · {{ fileSizeLabel }}
        </span>
      </div>

      <!-- Upload progress (during the upload itself) -->
      <div v-if="uploading" class="import-world-modal__progress">
        <div class="import-world-modal__progress-track">
          <div
            class="import-world-modal__progress-bar"
            :class="{ 'is-indeterminate': indeterminate }"
            :style="indeterminate ? {} : { width: `${uploadPct}%` }"
          ></div>
        </div>
        <span class="import-world-modal__progress-label">
          {{ indeterminate ? $t('common.uploading') : $t('backups.import.uploadingPct', { pct: uploadPct }) }}
        </span>
      </div>

      <p v-if="localError" class="import-world-modal__error">{{ localError }}</p>
    </div>

    <template #footer>
      <AppButton
        v-if="uploading"
        variant="ghost"
        size="md"
        @click="emit('cancel-upload')"
      >
        {{ $t('backups.import.cancelUpload') }}
      </AppButton>
      <AppButton v-else variant="ghost" size="md" :disabled="busy" @click="onCancel">
        {{ $t('common.cancel') }}
      </AppButton>
      <AppButton
        variant="primary"
        size="md"
        :disabled="busy || (source === 'server' ? !sourceServerId : !file)"
        :loading="busy"
        @click="onConfirm"
      >
        {{ uploading ? $t('common.uploading') : jobActive ? $t('backups.import.importing') : $t('backups.import.confirm') }}
      </AppButton>
    </template>
  </BaseModal>
</template>

<style scoped>
.import-world-modal {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  padding: var(--space-1) 0;
}

.import-world-modal__intro {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--text-muted);
  line-height: var(--leading-normal);
}

.import-world-modal__intro code {
  font-family: var(--font-mono);
  color: var(--text-primary);
}

.import-world-modal__warning {
  font-size: var(--text-xs);
  color: var(--text-secondary);
  line-height: var(--leading-normal);
  border: 1px solid var(--warning-dark);
  border-radius: var(--radius-md);
  padding: var(--space-3);
  background: rgba(245, 158, 11, 0.07);
}

.import-world-modal__warning strong {
  color: var(--warning);
}

.import-world-modal__field {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.import-world-modal__source {
  display: flex;
  gap: var(--space-4);
  flex-wrap: wrap;
  margin: 0;
  padding: 0;
  border: 0;
  font-size: var(--text-sm);
  color: var(--text-secondary);
}

.import-world-modal__source legend {
  margin-bottom: var(--space-2);
}

.import-world-modal__source label {
  display: flex;
  gap: var(--space-2);
  align-items: center;
  cursor: pointer;
}

.import-world-modal__label {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--text-secondary);
  letter-spacing: 0.04em;
}

.import-world-modal__input {
  width: 100%;
  box-sizing: border-box;
  font: inherit;
  font-size: var(--text-sm);
  color: var(--text-primary);
}

.import-world-modal__input:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.import-world-modal__hint {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.import-world-modal__hint--mono {
  font-family: var(--font-mono);
}

.import-world-modal__progress {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.import-world-modal__progress-track {
  width: 100%;
  height: 6px;
  border-radius: var(--radius-pill);
  background: var(--bg-tertiary);
  overflow: hidden;
}

.import-world-modal__progress-bar {
  height: 100%;
  background: var(--primary);
  border-radius: var(--radius-pill);
  transition: width 0.2s ease;
}

.import-world-modal__progress-bar.is-indeterminate {
  width: 40%;
  animation: import-indeterminate 1.1s ease-in-out infinite;
}

@keyframes import-indeterminate {
  0%   { margin-left: -40%; }
  100% { margin-left: 100%; }
}

.import-world-modal__progress-label {
  font-size: var(--text-xs);
  color: var(--text-muted);
}

.import-world-modal__error {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--danger);
}
</style>
