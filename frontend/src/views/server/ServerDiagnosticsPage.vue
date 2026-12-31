<script setup>
/**
 * Bedrock connection check.
 *
 * The backend owns the explanations and the safe fixes; this page only renders
 * them. Every fix is explicit (a button press), and manual fixes are shown as
 * instructions rather than silently attempting something privileged.
 */
import { computed, onMounted, ref, watch } from 'vue'
import Panel from '../../components/ui/Panel.vue'
import AppButton from '../../components/ui/AppButton.vue'
import { useServerStore } from '../../stores/server'
import { fixBedrockIssue, getBedrockDiagnostics } from '../../api/bedrock'
import { t } from '../../i18n'

const store = useServerStore()

const report = ref(null)
const loading = ref(false)
const error = ref(null)
const busyFix = ref('')
const fixResult = ref(null)

const hasServer = computed(() => Boolean(store.server?.id))

async function load() {
  if (!hasServer.value) return
  loading.value = true
  error.value = null
  try {
    report.value = await getBedrockDiagnostics(store.server.id)
  } catch (err) {
    error.value = err?.message || t('properties.diagnostics.unknown')
  } finally {
    loading.value = false
  }
}

async function applyFix(fix) {
  if (!fix?.id || !hasServer.value) return
  busyFix.value = fix.id
  fixResult.value = null
  try {
    const result = await fixBedrockIssue(store.server.id, fix.id)
    fixResult.value = result
    await load()
  } catch (err) {
    fixResult.value = {
      success: false,
      message: err?.message || t('properties.diagnostics.failed'),
    }
  } finally {
    busyFix.value = ''
  }
}

function statusLabel(status) {
  return t(`properties.diagnostics.status.${status}`)
}

onMounted(load)
watch(() => store.server?.id, load)
</script>

<template>
  <div class="diagnostics-page">
    <Panel>
      <template #action>
        <AppButton variant="ghost" size="sm" :loading="loading" :disabled="!hasServer" @click="load">
          {{ $t('properties.diagnostics.refresh') }}
        </AppButton>
      </template>

      <h2 class="dg-title">{{ $t('properties.diagnostics.title') }}</h2>
      <p class="dg-subtitle">{{ $t('properties.diagnostics.subtitle') }}</p>

      <div v-if="loading && !report" class="dg-state">{{ $t('properties.diagnostics.checking') }}</div>
      <div v-else-if="error" class="dg-state dg-state--error" role="alert">{{ error }}</div>

      <template v-else-if="report">
        <div
          class="dg-summary"
          :class="report.healthy ? 'dg-summary--ok' : 'dg-summary--warn'"
          role="status"
        >
          <strong v-if="report.healthy">{{ $t('properties.diagnostics.healthy') }}</strong>
          <strong v-else>{{ $t('properties.diagnostics.issues', { count: report.issues }) }}</strong>
          <span v-if="report.server_running">{{ $t('properties.diagnostics.runningHint') }}</span>
        </div>

        <ul class="dg-checks">
          <li
            v-for="check in report.checks"
            :key="check.id"
            class="dg-check"
            :class="`dg-check--${check.status}`"
          >
            <div class="dg-check__head">
              <span class="dg-badge">{{ statusLabel(check.status) }}</span>
              <strong>{{ check.title }}</strong>
            </div>
            <p class="dg-detail">{{ check.detail }}</p>
            <AppButton
              v-if="check.fix"
              size="sm"
              :variant="check.fix.id === 'network' ? 'ghost' : 'primary'"
              :loading="busyFix === check.fix.id"
              @click="applyFix(check.fix)"
            >
              {{ check.fix.id === 'network' ? $t('properties.diagnostics.showFix') : $t('properties.diagnostics.fix') }}
              — {{ check.fix.label }}
            </AppButton>
          </li>
        </ul>

        <div v-if="fixResult" class="dg-result" :class="{ 'dg-result--error': !fixResult.success }" role="status">
          <template v-if="fixResult.manual">
            <p>{{ fixResult.message }}</p>
            <pre class="dg-command">Set-NetFirewallHyperVVMSetting -Name '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -DefaultInboundAction Allow</pre>
          </template>
          <p v-else-if="fixResult.success">
            {{ fixResult.changed ? $t('properties.diagnostics.applied') : $t('properties.diagnostics.fixed') }}
            {{ fixResult.message }}
          </p>
          <p v-else>{{ fixResult.message || $t('properties.diagnostics.failed') }}</p>
        </div>

        <p class="dg-foot">{{ $t('properties.diagnostics.restartHint') }}</p>
        <p class="dg-foot">{{ $t('properties.diagnostics.joinHelp') }}</p>
      </template>
    </Panel>
  </div>
</template>

<style scoped>
.diagnostics-page {
  max-width: 900px;
}

.dg-title {
  margin: 0 0 4px;
  font-size: var(--text-lg);
}

.dg-subtitle {
  margin: 0 0 var(--space-4);
  color: var(--text-muted);
  font-size: var(--text-sm);
}

.dg-state {
  padding: var(--space-4);
  color: var(--text-muted);
}

.dg-state--error {
  color: var(--danger, #ef4444);
}

.dg-summary {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  align-items: baseline;
  padding: var(--space-3);
  border-radius: var(--radius-md);
  margin-bottom: var(--space-4);
  font-size: var(--text-sm);
}

.dg-summary--ok {
  background: rgba(45, 212, 191, 0.09);
  border: 1px solid rgba(45, 212, 191, 0.35);
}

.dg-summary--warn {
  background: rgba(245, 158, 11, 0.09);
  border: 1px solid rgba(245, 158, 11, 0.35);
}

.dg-checks {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: var(--space-3);
}

.dg-check {
  padding: var(--space-3);
  border: 1px solid var(--border-color);
  border-left-width: 3px;
  border-radius: var(--radius-md);
  background: var(--bg-tertiary);
}

.dg-check--ok { border-left-color: #2dd4bf; }
.dg-check--warn { border-left-color: #f59e0b; }
.dg-check--error { border-left-color: #ef4444; }
.dg-check--info { border-left-color: #60a5fa; }

.dg-check__head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
}

.dg-badge {
  text-transform: uppercase;
  font-size: 10px;
  letter-spacing: 0.06em;
  padding: 2px 6px;
  border-radius: 999px;
  border: 1px solid var(--border-color);
  color: var(--text-muted);
}

.dg-detail {
  margin: var(--space-2) 0;
  font-size: var(--text-sm);
  color: var(--text-secondary, var(--text-muted));
  line-height: 1.5;
}

.dg-result {
  margin-top: var(--space-4);
  padding: var(--space-3);
  border-radius: var(--radius-md);
  background: rgba(45, 212, 191, 0.08);
  font-size: var(--text-sm);
}

.dg-result--error {
  background: rgba(239, 68, 68, 0.08);
}

.dg-command {
  margin: var(--space-2) 0 0;
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--bg-primary);
  overflow-x: auto;
  font-size: var(--text-xs);
}

.dg-foot {
  margin: var(--space-4) 0 0;
  font-size: var(--text-xs);
  color: var(--text-muted);
}
</style>
