import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api, type GalleryTweet } from '../api/client'

export const useGalleryStore = defineStore('gallery', () => {
  const groups = ref<GalleryTweet[]>([])
  const hasMore = ref(false)
  const loading = ref(false)
  const error = ref('')

  async function load(query: URLSearchParams) {
    loading.value = true
    error.value = ''
    try {
      const result = await api.mediaTweets(query)
      groups.value = result.groups
      hasMore.value = result.has_more
      return true
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
      return false
    } finally {
      loading.value = false
    }
  }

  return { groups, hasMore, loading, error, load }
})
