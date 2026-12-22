<script setup>
import { computed, ref, watch } from 'vue'
import { useToast } from '../../composables/useToast'
import { useServerStore } from '../../stores/server'
import Panel from '../ui/Panel.vue'
import FormField from '../ui/FormField.vue'
import ToggleRow from '../ui/ToggleRow.vue'
import AppButton from '../ui/AppButton.vue'
import { updateServerStatusPage } from '../../api/statusPage'
import { t } from '../../i18n'

const store = useServerStore()
const toast = useToast()

// Mirrors DEFAULT_SERVER_OPTIONS in backend/statuspage/service.py: a server
// that was never opted in has nothing stored.
const options = computed(() => ({
  show: false,
  showPlayerNames: false,
  showResources: true,
  address: '',
  displayName: '',
  ...store.server?.statusPage
}))

const TOGGLES = [
  { key: 'show', label: 'statusPage.server.show', hint: 'statusPage.server.showHint' },
  { key: 'showPlayerNames', label: 'statusPage.server.playerNames', hint: 'statusPage.server.playerNamesHint' },
  { key: 'showResources', label: 'statusPage.server.resources', hint: 'statusPage.server.resourcesHint' }
]

// The page polls store.server, so the drafts follow the stored values only
// when those change and typing is never overwritten.
const address = ref('')
const displayName = ref('')
watch(
  [() => store.server?.id, () => options.value.address, () => options.value.displayName],
  ([, storedAddress, storedName]) => {
    address.value = storedAddress
    displayName.value = storedName
  },
  { immediate: true }
)

const saving = ref(false)

async function save(changes) {
  const id = store.server?.id
  if (!id) return
  const previous = store.server.statusPage
  const apply = (statusPage) => {
    if (store.server?.id === id) store.server = { ...store.server, statusPage }
  }
  saving.value = true
  if (!('address' in changes)) apply({ ...options.value, ...changes }) // optimistic toggle
  try {
    apply(await updateServerStatusPage(id, changes))
    toast.success(t('statusPage.settings.saved'), t('statusPage.settings.title'))
  } catch (err) {
    apply(previous)
    toast.error(err?.message || t('statusPage.settings.saveFailed'), t('statusPage.settings.title'))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Panel :title="$t('statusPage.server.title')">
    <ToggleRow
      v-for="toggle in TOGGLES"
      :key="toggle.key"
      :model-value="options[toggle.key]"
      :label="$t(toggle.label)"
      :hint="$t(toggle.hint)"
      :disabled="saving || !store.server"
      @update:model-value="save({ [toggle.key]: $event })"
    />
    <form class="server-status-settings__form" @submit.prevent="save({ address, displayName })">
      <FormField
        :label="$t('statusPage.server.address')"
        :hint="$t('statusPage.server.addressHint')"
        v-slot="{ id, describedBy }"
      >
        <input
          :id="id"
          v-model="address"
          type="text"
          maxlength="100"
          class="server-status-settings__input"
          autocomplete="off"
          spellcheck="false"
          placeholder="play.example.com"
          :aria-describedby="describedBy"
        />
      </FormField>
      <FormField
        :label="$t('statusPage.server.displayName')"
        :hint="$t('statusPage.server.displayNameHint')"
        v-slot="{ id, describedBy }"
      >
        <input
          :id="id"
          v-model="displayName"
          type="text"
          maxlength="100"
          class="server-status-settings__input"
          autocomplete="off"
          :placeholder="store.server?.name"
          :aria-describedby="describedBy"
        />
      </FormField>
      <div class="server-status-settings__actions">
        <AppButton type="submit" :disabled="saving || !store.server">{{ $t('common.save') }}</AppButton>
      </div>
    </form>
  </Panel>
</template>

<style scoped>
.server-status-settings__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  margin-top: var(--space-2);
}

.server-status-settings__input {
  width: 100%;
  max-width: 360px;
}

.server-status-settings__actions {
  display: flex;
  justify-content: flex-end;
}
</style>
