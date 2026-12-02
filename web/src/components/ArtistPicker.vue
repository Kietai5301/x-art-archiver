<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { api, type ArtistListItem } from '../api/client'

const props = withDefaults(defineProps<{
  modelValue: string
  placeholder?: string
}>(), {
  placeholder: '搜索画师',
})

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

const options = ref<ArtistListItem[]>([])
const listId = `artist-options-${Math.random().toString(36).slice(2)}`
let timer: number | undefined

async function loadOptions(value = props.modelValue) {
  try {
    const result = await api.artists({
      search: value,
      sort_by: 'username',
      sort_dir: 'asc',
      page: 1,
      page_size: 30,
    })
    options.value = result.items
  } catch {
    options.value = []
  }
}

function onInput(event: Event) {
  const value = (event.target as HTMLInputElement).value.replace(/^@/, '')
  emit('update:modelValue', value)
  if (timer) window.clearTimeout(timer)
  timer = window.setTimeout(() => void loadOptions(value), 250)
}

onMounted(() => void loadOptions())
onBeforeUnmount(() => {
  if (timer) window.clearTimeout(timer)
})
</script>

<template>
  <div class="artist-picker">
    <input
      type="search"
      :value="modelValue"
      :list="listId"
      :placeholder="placeholder"
      autocomplete="off"
      @input="onInput"
      @focus="loadOptions()"
    />
    <datalist :id="listId">
      <option
        v-for="artist in options"
        :key="artist.username"
        :value="artist.username"
        :label="`${artist.display_name || '@' + (artist.current_username || artist.username)}${artist.current_username && artist.current_username !== artist.username ? ` · @${artist.current_username}` : ''}`"
      />
    </datalist>
  </div>
</template>
