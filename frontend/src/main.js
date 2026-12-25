import { createApp } from 'vue'
import { createPinia } from 'pinia'
import '@fontsource-variable/dm-sans'
import './style.css'
import './assets/global.css'
import App from './App.vue'
import router from './router'
import { i18n } from './i18n'
import { setUnauthorizedHandler } from './api/client'
import { useAuthStore } from './stores/auth'
import { usePreferencesStore } from './stores/preferences'

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.use(i18n)

// Instantiate the preference store once at boot so a persisted design choice
// is applied to <html> before the first paint (its watcher runs immediately).
usePreferencesStore()

// On any 401 from the API (session expired), drop auth state and route to login.
const auth = useAuthStore()
setUnauthorizedHandler(() => {
  auth.markUnauthenticated()
  if (router.currentRoute.value.name !== 'Login') {
    router.push({ name: 'Login' })
  }
})

app.mount('#app')
