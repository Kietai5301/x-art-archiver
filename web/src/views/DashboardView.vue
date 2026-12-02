<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { AlertTriangle, CalendarClock, Database, Download, History, RefreshCcw, RotateCcw } from 'lucide-vue-next'
import { api, type MediaItem } from '../api/client'
import TaskProgressPanel from '../components/TaskProgressPanel.vue'
import { useDashboardStore } from '../stores/dashboard'
import { useProgressStore } from '../stores/progress'
import { formatDate } from '../lib/format'

const store = useDashboardStore()
const progress = useProgressStore()
const actionError = ref('')
const busy = ref('')
const actionResult = ref<Record<string, unknown> | null>(null)
const failedQueue = ref<MediaItem[]>([])
const missingQueue = ref<MediaItem[]>([])

const healthIssues = computed(
  () =>
    (store.data?.artists.failing ?? 0) +
    (store.data?.artists.auth_blocked ?? 0) +
    (store.data?.artists.suspended ?? 0),
)

async function loadAll() {
  await Promise.all([store.load(), loadFailedQueue(), loadMissingQueue(), progress.load()])
}

async function loadFailedQueue() {
  failedQueue.value = await api.failedMedia()
}

async function loadMissingQueue() {
  missingQueue.value = await api.missingMedia()
}

async function runAction(name: string, action: () => Promise<unknown>) {
  busy.value = name
  actionError.value = ''
  actionResult.value = null
  await progress.load()
  try {
    actionResult.value = (await action()) as Record<string, unknown>
    await loadAll()
  } catch (err) {
    actionError.value = err instanceof Error ? err.message : String(err)
    await progress.load()
  } finally {
    busy.value = ''
  }
}

onMounted(loadAll)
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>总览</h1>
        <p>抓取状态、账号池、画师健康、存储和失败队列。</p>
      </div>
      <div class="header-actions">
        <button class="icon-button" title="刷新" @click="loadAll"><RefreshCcw :size="18" /></button>
        <button class="primary" :disabled="!!busy" @click="runAction('fetch', api.fetchWatchlist)">
          <Download :size="16" />抓取启用画师
        </button>
        <button class="secondary" :disabled="!!busy || failedQueue.length === 0" @click="runAction('retry', api.retryFailed)">
          <RotateCcw :size="16" />重试失败队列
        </button>
        <button class="secondary" :disabled="!!busy || missingQueue.length === 0" @click="runAction('retry-missing', api.retryMissing)">
          <RotateCcw :size="16" />重试跳过媒体
        </button>
      </div>
    </header>

    <p v-if="store.error" class="notice error">{{ store.error }}</p>
    <p v-if="actionError" class="notice error">{{ actionError }}</p>

    <TaskProgressPanel />

    <section v-if="actionResult" class="notice ok">
      本次执行：
      <span v-if="'selected' in actionResult">选中 {{ actionResult.selected }}，</span>
      <span v-if="'artists_processed' in actionResult">画师 {{ actionResult.artists_processed }}，</span>
      <span>成功 {{ actionResult.media_done ?? 0 }}，跳过 {{ actionResult.media_skipped ?? 0 }}，失败 {{ actionResult.media_failed ?? 0 }}</span>
    </section>

    <div class="metrics">
      <div class="metric">
        <span>启用画师</span>
        <strong>{{ store.data?.artists.enabled ?? '-' }}</strong>
      </div>
      <div class="metric">
        <span>已下载</span>
        <strong>{{ store.data?.media.done ?? '-' }}</strong>
      </div>
      <div class="metric warn">
        <span>失败队列</span>
        <strong>{{ store.data?.media.failed ?? '-' }}</strong>
      </div>
      <div class="metric warn">
        <span>跳过媒体</span>
        <strong>{{ store.data?.media.missing ?? '-' }}</strong>
      </div>
      <div class="metric">
        <span>可用账号</span>
        <strong>{{ store.data?.accounts.enabled ?? '-' }}</strong>
      </div>
      <div class="metric warn">
        <span>健康异常</span>
        <strong>{{ healthIssues }}</strong>
      </div>
    </div>

    <section class="panel">
      <div class="panel-title">
        <CalendarClock :size="18" />
        <h2>每日增量计划</h2>
      </div>
      <div class="run-summary">
        <span>上次抓取 {{ formatDate(store.data?.last_fetch_at) }}</span>
        <span>下次计划 {{ formatDate(store.data?.next_scheduled_fetch_at) }}</span>
        <span>每日时间 {{ store.data?.daily_run_time || '-' }}</span>
        <span>账号 {{ store.data?.accounts.enabled ?? 0 }}/{{ store.data?.accounts.managed ?? 0 }}</span>
      </div>
    </section>

    <section class="panel">
      <div class="panel-title">
        <Database :size="18" />
        <h2>存储</h2>
      </div>
      <div class="run-summary">
        <span>模式 {{ store.data?.storage_mode || '-' }}</span>
        <span>本地 {{ store.data?.storage.local_done ?? 0 }}</span>
        <span>OSS {{ store.data?.storage.oss_uploaded ?? 0 }}</span>
        <span>{{ store.data?.oss_configured ? 'OSS 已配置' : 'OSS 未配置' }}</span>
      </div>
    </section>

    <section class="panel">
      <div class="panel-title">
        <History :size="18" />
        <h2>最近运行</h2>
      </div>
      <div v-if="store.data?.last_run" class="run-summary">
        <span>{{ store.data.last_run.mode }}</span>
        <strong :class="['status', store.data.last_run.status]">{{ store.data.last_run.status }}</strong>
        <span>开始 {{ formatDate(store.data.last_run.started_at) }}</span>
        <span>完成 {{ formatDate(store.data.last_run.finished_at) }}</span>
        <span>成功 {{ store.data.last_run.media_done }}</span>
        <span>失败 {{ store.data.last_run.media_failed }}</span>
      </div>
      <p v-else class="empty">还没有运行记录。</p>
    </section>

    <section class="panel">
      <div class="panel-title">
        <AlertTriangle :size="18" />
        <h2>失败队列</h2>
        <span class="badge failed">{{ failedQueue.length }}</span>
      </div>
      <div v-if="failedQueue.length" class="failure-list">
        <a
          v-for="failure in failedQueue.slice(0, 12)"
          :key="`${failure.tweet_id}-${failure.media_index}`"
          :href="failure.tweet_url"
          target="_blank"
          rel="noreferrer"
        >
          @{{ failure.username }} / {{ failure.tweet_id }} #{{ failure.media_index }}
          · {{ failure.error_type || 'failed' }}
          · 下次 {{ formatDate(failure.next_retry_at) }}
          · {{ failure.error || '-' }}
        </a>
      </div>
      <p v-else class="empty">失败队列为空。</p>
    </section>

    <section class="panel">
      <div class="panel-title">
        <AlertTriangle :size="18" />
        <h2>跳过媒体</h2>
        <span class="badge muted">{{ missingQueue.length }}</span>
      </div>
      <div v-if="missingQueue.length" class="failure-list">
        <a
          v-for="item in missingQueue.slice(0, 12)"
          :key="`${item.tweet_id}-${item.media_index}`"
          :href="item.tweet_url"
          target="_blank"
          rel="noreferrer"
        >
          @{{ item.username }} / {{ item.tweet_id }} #{{ item.media_index }}
          · {{ item.error_type || 'missing' }}
          · 最近 {{ formatDate(item.last_failed_at) }}
          · {{ item.error || '-' }}
        </a>
      </div>
      <p v-else class="empty">跳过媒体为空。</p>
    </section>
  </section>
</template>
