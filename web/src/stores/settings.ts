import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api, type Settings } from '../api/client'

export const useSettingsStore = defineStore('settings', () => {
  const data = ref<Settings | null>(null)
  const loading = ref(false)
  const error = ref('')

  async function load() {
    loading.value = true
    error.value = ''
    try {
      data.value = await api.settings()
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
    } finally {
      loading.value = false
    }
  }

  return { data, loading, error, load }
})
