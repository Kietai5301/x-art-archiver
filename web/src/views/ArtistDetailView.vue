<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Play, RefreshCcw, RotateCcw, Trash2 } from 'lucide-vue-next'
import { useRoute, useRouter } from 'vue-router'
import { api, type Artist, type DeleteArtistResult, type ProgressSnapshot, type UsernameHistory } from '../api/client'
import { formatDate } from '../lib/format'
import { useArtistsStore } from '../stores/artists'

const route = useRoute()
const router = useRouter()
const artistsStore = useArtistsStore()
const artist = ref<Artist | null>(null)
const health = ref<Record<string, unknown> | null>(null)
const usernameHistory = ref<UsernameHistory[]>([])
const progress = ref<ProgressSnapshot | null>(null)
const initResult = ref<Record<string, unknown> | null>(null)
const deleteResult = ref<DeleteArtistResult | null>(null)
const error = ref('')
const busy = ref('')
const pageStep = ref(99)
let pollTimer: number | undefined

const pagesScanned = computed(() => Number(artist.value?.init_pages_scanned || 0))
const mediaFound = computed(() => Number(artist.value?.init_media_found || 0))
const initStatus = computed(() => artist.value?.init_status || 'not_started')
const hasCursor = computed(() => !!artist.value?.init_last_cursor)
const fullDone = computed(() => initStatus.value === 'completed' && !hasCursor.value)
const cursorLost = computed(() => initStatus.value === 'cursor_lost')
const blocked = computed(() => initStatus.value === 'blocked')
const initProgress = computed(() => {
  if (fullDone.value) return 100
  if (pagesScanned.value <= 0) return 0
  return Math.min(95, Math.round((pagesScanned.value / (pagesScanned.value + pageStep.value)) * 100))
})
const downloadPercent = computed(() => {
  const value = progress.value
  if (!value || value.total <= 0) return 0
  return Math.min(100, Math.round((value.completed / value.total) * 100))
})

async function load() {
  const username = String(route.params.username)
  error.value = ''
  try {
    artist.value = await api.artist(username)
    health.value = await api.artistHealth(username) as Record<string, unknown>
    usernameHistory.value = await api.artistUsernames(username)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  }
}

const currentHandle = computed(() => artist.value?.current_username || String(route.params.username))
const otherHandles = computed(() =>
  usernameHistory.value.filter((h) => h.username !== currentHandle.value),
)

async function pollProgress() {
  progress.value = await api.progress()
}

async function runInit(restart = false) {
  if (!artist.value) return
  busy.value = restart ? 'restart' : 'continue'
  error.value = ''
  initResult.value = null
  await pollProgress()
  pollTimer = window.setInterval(() => {
    void load()
    void pollProgress()
  }, 1000)
  try {
    const maxPages = restart ? pageStep.value : pagesScanned.value + pageStep.value
    initResult.value = await api.initArtist(artist.value.username, maxPages, { restart }) as Record<string, unknown>
    await load()
    await pollProgress()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
    await pollProgress()
  } finally {
    if (pollTimer) window.clearInterval(pollTimer)
    pollTimer = undefined
    busy.value = ''
  }
}

async function deleteArtist() {
  if (!artist.value) return
  const username = artist.value.username
  const ok = window.confirm(`将删除 @${username} 的画师记录、数据库媒体记录、本地文件和 OSS 对象。此操作不可恢复。确认继续？`)
  if (!ok) return
  const confirmUsername = window.prompt(`请输入归档用户名 ${username} 以确认删除`)
  const normalizedConfirmUsername = confirmUsername?.replace(/^@/, '') || ''
  if (normalizedConfirmUsername !== username) {
    error.value = '确认用户名不匹配，已取消删除'
    return
  }
  busy.value = 'delete'
  error.value = ''
  deleteResult.value = null
  try {
    deleteResult.value = await api.deleteArtist(username, {
      confirm_username: normalizedConfirmUsername,
      delete_local: true,
      delete_oss: true,
    })
    if (!deleteResult.value.list_removal.success) {
      const removal = deleteResult.value.list_removal
      window.alert(
        `画师数据已删除，但 X List 移除未确认。${removal.pending_retry ? '已保存待重试记录。' : ''}\n${removal.error || '未知错误'}`,
      )
    }
    artistsStore.invalidate()
    await router.push('/artists')
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

async function setRealtimeSource(source: 'list' | 'individual') {
  if (!artist.value || artist.value.realtime_source === source) return
  busy.value = 'realtime-source'
  error.value = ''
  try {
    artist.value = await api.setArtistRealtimeSource(artist.value.username, source)
    artistsStore.invalidate()
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

onMounted(async () => {
  await Promise.all([load(), pollProgress()])
})
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>@{{ currentHandle }}</h1>
        <p>画师元数据、历史全量扫描进度与健康状态。</p>
      </div>
      <div class="header-actions">
        <button class="icon-button" title="刷新" @click="load"><RefreshCcw :size="18" /></button>
        <button class="danger" :disabled="!!busy" type="button" @click="deleteArtist"><Trash2 :size="16" />删除画师</button>
        <RouterLink class="secondary" to="/artists">返回列表</RouterLink>
      </div>
    </header>
    <p v-if="error" class="notice error">{{ error }}</p>
    <p v-if="deleteResult" class="notice ok">
      删除完成：媒体 {{ deleteResult.media_rows }}，本地 {{ deleteResult.deleted_local }}，OSS {{ deleteResult.deleted_oss }}
    </p>

    <section v-if="artist" class="panel init-panel">
      <div class="panel-title">
        <h2>历史全量扫描</h2>
        <span :class="['badge', initStatus]">{{ initStatus }}</span>
        <span :class="['badge', fullDone ? 'ok' : cursorLost || blocked ? 'failed' : 'paused']">
          {{
            fullDone
              ? '已扫到最早'
              : blocked
                ? '当前 cursor 页请求受阻'
                : cursorLost
                  ? '分页中断，未验证到底'
                  : '仍可能有更早内容'
          }}
        </span>
      </div>
      <p class="hint">
        全量扫描的含义：从最新媒体推文开始沿时间线向更早历史翻页；每次按钮只追加指定页数。只有状态为 completed 且没有 cursor 时，才表示 X 明确返回到尽头。blocked 表示保存的 cursor 还在，但当前账号池或 X 响应没有返回下一页。
      </p>
      <div class="progress-track large" :aria-label="`init progress ${initProgress}%`">
        <div class="progress-fill" :style="{ width: `${initProgress}%` }"></div>
      </div>
      <div class="run-summary">
        <span>已扫描 {{ pagesScanned }} 页</span>
        <span>发现 {{ mediaFound }} 个媒体</span>
        <span>最早推文 {{ formatDate(artist.oldest_known_tweet_at) }}</span>
        <span>cursor {{ artist.init_last_cursor ? '已保存，可继续' : cursorLost ? '缺失' : '-' }}</span>
        <span>开始 {{ formatDate(artist.init_started_at) }}</span>
        <span>完成 {{ formatDate(artist.init_completed_at) }}</span>
      </div>
      <p v-if="artist.init_last_error" class="notice error">历史扫描阻塞：{{ artist.init_last_error }}</p>
      <p v-else-if="artist.last_error" class="notice error">最近抓取错误：{{ artist.last_error }}</p>

      <div v-if="busy" class="progress-panel">
        <div class="progress-track" :aria-label="`download progress ${downloadPercent}%`">
          <div class="progress-fill" :style="{ width: `${downloadPercent}%` }"></div>
        </div>
        <div class="run-summary">
          <span>{{ progress?.message || '正在扫描并下载' }}</span>
          <span>{{ progress?.completed ?? 0 }}/{{ progress?.total ?? 0 }}</span>
          <span>成功 {{ progress?.done ?? 0 }}</span>
          <span>失败 {{ progress?.failed ?? 0 }}</span>
        </div>
        <div v-if="progress?.current" class="current-download">
          正在下载：
          <a :href="progress.current.tweet_url" target="_blank" rel="noreferrer">
            {{ progress.current.tweet_id }} #{{ progress.current.media_index }}
          </a>
        </div>
      </div>

      <p v-if="initResult" class="notice ok">
        本次扫描：{{ initResult.status }}，页数 {{ initResult.pages_scanned }}，媒体 {{ initResult.media_found }}，最早 {{ formatDate(String(initResult.oldest_tweet_at || '')) }}
      </p>
      <form class="toolbar" @submit.prevent="runInit(false)">
        <input v-model.number="pageStep" type="number" min="1" max="100" />
        <button class="primary" :disabled="!!busy" type="submit"><Play :size="16" />继续向更早历史扫描 N 页</button>
        <button class="secondary" :disabled="!!busy" type="button" @click="runInit(true)">
          <RotateCcw :size="16" />从最新重新开始历史扫描
        </button>
      </form>
    </section>

    <div v-if="artist" class="split">
      <section class="panel">
        <h2>基础信息</h2>
        <dl class="detail-list">
          <dt>user_id</dt><dd>{{ artist.user_id }}</dd>
          <dt>当前用户名</dt><dd>@{{ currentHandle }}</dd>
          <dt>归档键</dt><dd>@{{ artist.username }}</dd>
          <dt>显示名</dt><dd>{{ artist.display_name || '-' }}</dd>
          <dt>启用</dt><dd>{{ artist.enabled ? '是' : '否' }}</dd>
          <dt>健康</dt><dd>{{ artist.health_state }}</dd>
          <dt>实时来源</dt>
          <dd>
            <select
              :value="artist.realtime_source"
              :disabled="!!busy"
              @change="setRealtimeSource(($event.target as HTMLSelectElement).value as 'list' | 'individual')"
            >
              <option value="list">X List</option>
              <option value="individual">个人时间线</option>
            </select>
          </dd>
          <dt>List 检查时间</dt><dd>{{ formatDate(artist.realtime_list_checked_at) }}</dd>
          <dt>List 同步错误</dt><dd>{{ artist.realtime_list_error || '-' }}</dd>
          <dt>媒体数</dt><dd>{{ artist.media_count ?? 0 }}</dd>
          <dt>失败数</dt><dd>{{ artist.failed_count ?? 0 }}</dd>
          <dt>最近成功</dt><dd>{{ formatDate(artist.last_success_at) }}</dd>
          <dt>最新已知推文</dt><dd>{{ formatDate(artist.latest_known_tweet_at) }}</dd>
          <dt>最早已抓推文</dt><dd>{{ formatDate(artist.oldest_known_tweet_at) }}</dd>
          <dt>添加时间</dt><dd>{{ formatDate(artist.created_at) }}</dd>
        </dl>
        <div v-if="otherHandles.length" class="username-history">
          <h3>历史用户名</h3>
          <ul>
            <li v-for="h in otherHandles" :key="h.username">
              @{{ h.username }}
              <span class="muted-text">最后出现 {{ formatDate(h.last_seen_at) }}</span>
            </li>
          </ul>
        </div>
      </section>
      <section class="panel">
        <h2>健康明细</h2>
        <pre>{{ JSON.stringify(health, null, 2) }}</pre>
      </section>
    </div>
  </section>
</template>
