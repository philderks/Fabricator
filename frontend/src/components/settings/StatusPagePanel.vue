<script setup>
import { onMounted, ref } from 'vue'
import { useToast } from '../../composables/useToast'
import Panel from '../ui/Panel.vue'
import FormField from '../ui/FormField.vue'
import ToggleRow from '../ui/ToggleRow.vue'
import AppButton from '../ui/AppButton.vue'
import { getStatusPageSettings, updateStatusPageSettings } from '../../api/statusPage'
import { t } from '../../i18n'

const toast = useToast()

const enabled = ref(false)
const title = ref('')
// Nothing is editable until the stored values are on screen.
const busy = ref(true)

onMounted(async () => {
  try {
    const settings = await getStatusPageSettings()
    enabled.value = settings.enabled
    title.value = settings.title
    busy.value = false
  } catch (err) {
    toast.error(err?.message || t('statusPage.settings.loadFailed'), t('statusPage.settings.title'))
  }
})

async function save(changes) {
  busy.value = true
  try {
    await updateStatusPageSettings(changes)
    toast.success(t('statusPage.settings.saved'), t('statusPage.settings.title'))
    return true
  } catch (err) {
    toast.error(err?.message || t('statusPage.settings.saveFailed'), t('statusPage.settings.title'))
    return false
  } finally {
    busy.value = false
  }
}

async function onToggle(next) {
  enabled.value = next // optimistic, so a rollback also resets the switch
  if (!await save({ enabled: next })) enabled.value = !next
}
</script>

<template>
  <Panel :title="$t('statusPage.settings.title')">
    <template v-if="enabled" #action>
      <a class="status-settings__link" href="/status" target="_blank" rel="noopener noreferrer">
        {{ $t('statusPage.settings.open') }}
      </a>
    </template>

    <p class="status-settings__intro">{{ $t('statusPage.settings.intro') }}</p>
    <ToggleRow
      :model-value="enabled"
      :label="$t('statusPage.settings.enable')"
      :disabled="busy"
      @update:model-value="onToggle"
    />
    <form class="status-settings__form" @submit.prevent="save({ title })">
      <FormField
        :label="$t('statusPage.settings.pageTitle')"
        :hint="$t('statusPage.settings.pageTitleHint')"
        v-slot="{ id, describedBy }"
      >
        <input
          :id="id"
          v-model="title"
          type="text"
          maxlength="100"
          class="status-settings__input"
          autocomplete="off"
          :placeholder="$t('statusPage.defaultTitle')"
          :disabled="busy"
          :aria-describedby="describedBy"
        />
      </FormField>
      <div class="status-settings__actions">
        <AppButton type="submit" :disabled="busy">{{ $t('common.save') }}</AppButton>
      </div>
    </form>
  </Panel>
</template>

<style scoped>
.status-settings__link {
  color: var(--primary);
  text-decoration: none;
}

.status-settings__link:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 2px;
}

.status-settings__intro {
  margin: 0 0 var(--space-2);
  font-size: var(--text-sm);
  color: var(--text-muted);
  line-height: var(--leading-normal);
}

.status-settings__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  margin-top: var(--space-2);
}

.status-settings__input {
  width: 100%;
  max-width: 360px;
}

.status-settings__actions {
  display: flex;
  justify-content: flex-end;
}
</style>
