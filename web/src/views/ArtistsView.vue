<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { ArrowDown, ArrowUp, ArrowUpDown, Play, Plus, RefreshCcw, RotateCcw, Search } from 'lucide-vue-next'
import { api, type InitFullBulkResult } from '../api/client'
import TaskProgressPanel from '../components/TaskProgressPanel.vue'
import { useArtistsStore } from '../stores/artists'
import { useProgressStore } from '../stores/progress'

const store = useArtistsStore()
const progress = useProgressStore()
const {
  items,
  total,
  pages,
  page,
  pageSize,
  search,
  initStatus,
  sortKey,
  sortDir,
} = storeToRefs(store)
const username = ref('')
const error = ref('')
const notice = ref('')
const busy = ref('')
const bulkPageStep = ref(99)
const bulkSelectCount = ref(5)
const selected = ref(new Set<string>())
const bulkResult = ref<InitFullBulkResult | null>(null)

type SortKey = 'username' | 'display_name' | 'enabled' | 'health_state' | 'realtime_source' | 'init_status'

const columns: { key: SortKey; label: string }[] = [
  { key: 'username', label: 'username' },
  { key: 'display_name', label: '名称' },
  { key: 'enabled', label: '启用' },
  { key: 'health_state', label: '健康' },
  { key: 'realtime_source', label: '实时来源' },
  { key: 'init_status', label: '历史全量状态' },
]

const initStatuses = ['not_started', 'running', 'paused', 'blocked', 'cursor_lost', 'completed', 'failed']
const selectedCount = computed(() => selected.value.size)
const allVisibleSelected = computed(() => items.value.length > 0 && items.value.every((artist) => selected.value.has(artist.username)))
const bulkSelectOptions = computed(() => {
  const count = items.value.length
  const options: number[] = []
  for (let value = 5; value <= count; value += 5) options.push(value)
  if (count > 0 && options[options.length - 1] !== count) options.push(count)
  return options
})

async function toggleSort(key: SortKey) {
  if (sortKey.value === key) {
    sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc'
  } else {
    sortKey.value = key
    sortDir.value = 'asc'
  }
  page.value = 1
  await store.load()
}

function toggleSelected(name: string, checked: boolean) {
  const next = new Set(selected.value)
  if (checked) next.add(name)
  else next.delete(name)
  selected.value = next
}

function toggleSelectedArtist(name: string) {
  toggleSelected(name, !selected.value.has(name))
}

function toggleAllVisible(checked: boolean) {
  const next = new Set(selected.value)
  for (const artist of items.value) {
    if (checked) next.add(artist.username)
    else next.delete(artist.username)
  }
  selected.value = next
}

function selectTopVisible(count: number) {
  const next = new Set(selected.value)
  for (const artist of items.value.slice(0, count)) next.add(artist.username)
  selected.value = next
}

function clearSelected() {
  selected.value = new Set()
}

async function applyFilters() {
  page.value = 1
  await store.load()
}

async function changePage(nextPage: number) {
  if (nextPage < 1 || nextPage > pages.value || nextPage === page.value) return
  page.value = nextPage
  await store.load()
}

async function changePageSize() {
  page.value = 1
  await store.load()
}

async function addArtist() {
  if (!username.value) return
  busy.value = 'add'
  error.value = ''
  notice.value = ''
  try {
    const artist = await api.addArtist(username.value)
    notice.value = artist.realtime_source === 'list'
      ? `已添加 @${artist.username}，并加入实时 List`
      : `已添加 @${artist.username}；加入 List 失败，已切换为个人抓取：${artist.realtime_list_error || '原因未知'}`
    username.value = ''
    page.value = 1
    store.invalidate()
    await store.load(true)
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err)
    if (message.includes('已存在')) notice.value = message
    else error.value = message
  } finally {
    busy.value = ''
  }
}

async function runBulkInit(restart = false) {
  const usernames = [...selected.value]
  if (!usernames.length) return
  busy.value = restart ? 'bulk-restart' : 'bulk-init'
  error.value = ''
  notice.value = ''
  bulkResult.value = null
  try {
    await progress.load()
    bulkResult.value = await api.initArtistsBulk({
      usernames,
      page_step: bulkPageStep.value,
      restart,
    })
    notice.value = `批量扫描完成：处理 ${bulkResult.value.processed}/${bulkResult.value.selected}，失败 ${bulkResult.value.failed_artists}`
    store.invalidate()
    await Promise.all([store.load(true), progress.load()])
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
    await progress.load()
  } finally {
    busy.value = ''
  }
}

onMounted(() => void store.load())
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>画师</h1>
        <p>维护 watchlist，查看健康状态，并手动触发最新抓取或历史全量扫描。</p>
      </div>
      <button class="icon-button" title="刷新" :disabled="store.loading" @click="store.load(true)">
        <RefreshCcw :size="18" />
      </button>
    </header>

    <form class="toolbar" @submit.prevent="addArtist">
      <input v-model="username" placeholder="username 或 @username" autocomplete="off" />
      <button class="primary" :disabled="!username || !!busy"><Plus :size="16" />添加画师</button>
    </form>
    <p v-if="error || store.error" class="notice error">{{ error || store.error }}</p>
    <p v-if="notice" class="notice info">{{ notice }}</p>
    <TaskProgressPanel />

    <form class="toolbar" @submit.prevent="applyFilters">
      <div class="search-field">
        <Search :size="16" />
        <input v-model="search" type="search" placeholder="搜索用户名、现用用户名或显示名称" autocomplete="off" />
      </div>
      <label class="inline-field">
        历史全量状态
        <select v-model="initStatus" @change="applyFilters">
          <option value="">全部</option>
          <option v-for="status in initStatuses" :key="status" :value="status">{{ status }}</option>
        </select>
      </label>
      <button class="secondary" :disabled="store.loading" type="submit">搜索</button>
    </form>

    <form class="toolbar" @submit.prevent="runBulkInit(false)">
      <span class="inline-field">已选 {{ selectedCount }} 个</span>
      <label class="inline-field">
        勾选当前页前
        <select v-model.number="bulkSelectCount" :disabled="!bulkSelectOptions.length">
          <option v-for="count in bulkSelectOptions" :key="count" :value="count">{{ count }} 条</option>
        </select>
      </label>
      <button class="secondary" :disabled="!bulkSelectOptions.length || !!busy" type="button" @click="selectTopVisible(bulkSelectCount)">
        一键勾选
      </button>
      <button class="secondary" :disabled="!selectedCount || !!busy" type="button" @click="clearSelected">清空勾选</button>
      <label class="inline-field">
        追加页数
        <input v-model.number="bulkPageStep" type="number" min="1" max="500" />
      </label>
      <button class="primary" :disabled="!selectedCount || !!busy" type="submit">
        <Play :size="16" />继续全量扫描所选
      </button>
      <button class="secondary" :disabled="!selectedCount || !!busy" type="button" @click="runBulkInit(true)">
        <RotateCcw :size="16" />从最新重扫所选
      </button>
    </form>
    <p v-if="bulkResult?.failed_artists" class="notice error">
      批量扫描失败 {{ bulkResult.failed_artists }} 个：{{ Object.keys(bulkResult.errors).join(', ') }}
    </p>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th class="check-col">
              <input
                type="checkbox"
                :checked="allVisibleSelected"
                :disabled="!items.length"
                @change="toggleAllVisible(($event.target as HTMLInputElement).checked)"
              />
            </th>
            <th
              v-for="col in columns"
              :key="col.key"
              class="sortable"
              :aria-sort="sortKey === col.key ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'"
              @click="toggleSort(col.key)"
            >
              <span class="th-label">
                {{ col.label }}
                <ArrowUp v-if="sortKey === col.key && sortDir === 'asc'" :size="13" />
                <ArrowDown v-else-if="sortKey === col.key && sortDir === 'desc'" :size="13" />
                <ArrowUpDown v-else :size="13" class="sort-muted" />
              </span>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="artist in items"
            :key="artist.username"
            :class="['clickable-row', selected.has(artist.username) ? 'row-selected' : '']"
            @click="toggleSelectedArtist(artist.username)"
          >
            <td class="check-col">
              <input
                type="checkbox"
                :checked="selected.has(artist.username)"
                @click.stop
                @change="toggleSelected(artist.username, ($event.target as HTMLInputElement).checked)"
              />
            </td>
            <td>
              <RouterLink :to="`/artists/${artist.username}`" @click.stop>
                @{{ artist.current_username || artist.username }}
              </RouterLink>
              <span
                v-if="artist.current_username && artist.current_username !== artist.username"
                class="rename-note"
                :title="`已改名，归档键：@${artist.username}`"
              >
                原 @{{ artist.username }}
              </span>
            </td>
            <td>{{ artist.display_name || '-' }}</td>
            <td><span :class="['badge', artist.enabled ? 'ok' : 'muted']">{{ artist.enabled ? '是' : '否' }}</span></td>
            <td><span :class="['badge', artist.health_state]">{{ artist.health_state }}</span></td>
            <td><span :class="['badge', artist.realtime_source]">{{ artist.realtime_source === 'individual' ? '个人' : 'List' }}</span></td>
            <td><span :class="['badge', artist.init_status || 'not_started']">{{ artist.init_status || 'not_started' }}</span></td>
          </tr>
        </tbody>
      </table>
      <p v-if="!items.length && !store.loading" class="empty">没有匹配的画师。</p>
    </div>

    <div class="pagination-row">
      <label class="inline-field">
        每页
        <select v-model.number="pageSize" @change="changePageSize">
          <option :value="50">50</option>
          <option :value="100">100</option>
          <option :value="200">200</option>
        </select>
      </label>
      <button class="secondary" :disabled="page <= 1 || store.loading" @click="changePage(page - 1)">上一页</button>
      <span>第 {{ page }} / {{ pages || 1 }} 页 · 共 {{ total }} 个</span>
      <button class="secondary" :disabled="page >= pages || store.loading" @click="changePage(page + 1)">下一页</button>
    </div>
  </section>
</template>
