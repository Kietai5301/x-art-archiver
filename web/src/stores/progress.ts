import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { api, type ProgressSnapshot } from '../api/client'

export const useProgressStore = defineStore('progress', () => {
  const data = ref<ProgressSnapshot | null>(null)
  const tasks = ref<ProgressSnapshot[]>([])
  const loading = ref(false)
  const error = ref('')
  let pollTimer: number | undefined

  const percent = computed(() => {
    const value = data.value
    if (!value || value.total <= 0) return 0
    return Math.min(100, Math.round((value.completed / value.total) * 100))
  })

  const activeCount = computed(() => tasks.value.filter((task) => task.active).length)
  const show = computed(() => activeCount.value > 0)

  async function load() {
    loading.value = true
    error.value = ''
    try {
      const response = await api.progressAll()
      tasks.value = response.tasks
      data.value = response.tasks.find((task) => task.active) || response.tasks[0] || null
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
    } finally {
      loading.value = false
    }
  }

  function startPolling() {
    if (pollTimer) return
    void load()
    pollTimer = window.setInterval(() => {
      void load()
    }, 1000)
  }

  function stopPolling() {
    if (pollTimer) window.clearInterval(pollTimer)
    pollTimer = undefined
  }

  return { data, tasks, loading, error, percent, show, activeCount, load, startPolling, stopPolling }
})
