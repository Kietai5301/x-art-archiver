import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api, type ArtistListItem } from '../api/client'

export const useArtistsStore = defineStore('artists', () => {
  const items = ref<ArtistListItem[]>([])
  const total = ref(0)
  const pages = ref(0)
  const page = ref(1)
  const pageSize = ref(100)
  const search = ref('')
  const initStatus = ref('')
  const sortKey = ref('username')
  const sortDir = ref<'asc' | 'desc'>('asc')
  const loading = ref(false)
  const error = ref('')
  const loadedKey = ref('')

  function requestKey(): string {
    return JSON.stringify({
      page: page.value,
      page_size: pageSize.value,
      search: search.value.trim(),
      init_status: initStatus.value,
      sort_by: sortKey.value,
      sort_dir: sortDir.value,
    })
  }

  async function load(force = false) {
    const key = requestKey()
    if (!force && loadedKey.value === key) return
    loading.value = true
    error.value = ''
    try {
      const result = await api.artists({
        page: page.value,
        page_size: pageSize.value,
        search: search.value.trim(),
        init_status: initStatus.value,
        sort_by: sortKey.value,
        sort_dir: sortDir.value,
      })
      items.value = result.items
      total.value = result.total
      pages.value = result.pages
      page.value = result.page
      loadedKey.value = key
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
    } finally {
      loading.value = false
    }
  }

  function invalidate() {
    loadedKey.value = ''
  }

  return {
    items,
    total,
    pages,
    page,
    pageSize,
    search,
    initStatus,
    sortKey,
    sortDir,
    loading,
    error,
    load,
    invalidate,
  }
})
