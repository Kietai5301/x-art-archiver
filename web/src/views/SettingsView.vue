<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Clock3, CloudUpload, ListFilter, Play, RefreshCcw, Search } from 'lucide-vue-next'
import { api, type OssUploadLocalResult, type RealtimeFollowingResult, type RealtimeListResult } from '../api/client'
import ArtistPicker from '../components/ArtistPicker.vue'
import WebAccessSettings from '../components/WebAccessSettings.vue'
import TaskProgressPanel from '../components/TaskProgressPanel.vue'
import { useProgressStore } from '../stores/progress'
import { useSettingsStore } from '../stores/settings'
import { formatDate } from '../lib/format'

const store = useSettingsStore()
const progress = useProgressStore()
const uploadBusy = ref('')
const uploadError = ref('')
const uploadResult = ref<OssUploadLocalResult | null>(null)
const realtimeBusy = ref('')
const realtimeError = ref('')
const realtimeResult = ref<RealtimeFollowingResult | RealtimeListResult | null>(null)
const rangeBusy = ref(false)
const rangeError = ref('')
const rangeResult = ref<RealtimeListResult | null>(null)
const uploadForm = reactive({
  username: '',
  limit: 1000,
  upload_all: false,
  concurrency: 8,
  reupload_uploaded: false,
  delete_local_after_upload: true,
})
const realtimeForm = reactive({
  source: 'list',
  list_id: '',
  lookback_minutes: 15,
  max_pages: 3,
  include_videos: false,
})
const rangeForm = reactive({
  list_id: '',
  start_at: '',
  end_at: '',
  include_videos: false,
})

const hasUploadErrors = computed(() => Object.keys(uploadResult.value?.errors || {}).length > 0)

async function runUpload(dryRun: boolean) {
  uploadBusy.value = dryRun ? 'dry-run' : 'execute'
  uploadError.value = ''
  uploadResult.value = null
  try {
    if (!dryRun && uploadForm.delete_local_after_upload) {
      const ok = window.confirm('上传成功后会删除对应本地原图。确认继续？')
      if (!ok) return
    }
    await progress.load()
    uploadResult.value = await api.uploadLocalToOss({
      username: uploadForm.username || undefined,
      limit: uploadForm.upload_all ? 0 : Math.max(1, Number(uploadForm.limit) || 1),
      concurrency: Math.min(64, Math.max(1, Number(uploadForm.concurrency) || 1)),
      dry_run: dryRun,
      reupload_uploaded: uploadForm.reupload_uploaded,
      delete_local_after_upload: uploadForm.delete_local_after_upload,
      keep_thumbnail_only: false,
    })
    await progress.load()
    await store.load()
  } catch (err) {
    uploadError.value = err instanceof Error ? err.message : String(err)
    await progress.load()
  } finally {
    uploadBusy.value = ''
  }
}

async function runRealtimeList() {
  realtimeBusy.value = 'run'
  realtimeError.value = ''
  realtimeResult.value = null
  try {
    await progress.load()
    if (realtimeForm.source === 'list') {
      realtimeResult.value = await api.fetchRealtimeList({
        list_id: realtimeForm.list_id || undefined,
        lookback_minutes: realtimeForm.lookback_minutes,
        max_pages: realtimeForm.max_pages,
        include_videos: realtimeForm.include_videos,
      })
    } else {
      realtimeResult.value = await api.fetchRealtimeFollowing({
        lookback_minutes: realtimeForm.lookback_minutes,
        max_pages: realtimeForm.max_pages,
        include_videos: realtimeForm.include_videos,
      })
    }
    await progress.load()
  } catch (err) {
    realtimeError.value = err instanceof Error ? err.message : String(err)
    await progress.load()
  } finally {
    realtimeBusy.value = ''
  }
}

async function runRangeBackfill() {
  rangeError.value = ''
  rangeResult.value = null
  const start = new Date(rangeForm.start_at)
  const end = new Date(rangeForm.end_at)
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
    rangeError.value = '请选择有效的开始和结束时间。'
    return
  }
  if (end <= start) {
    rangeError.value = '结束时间必须晚于开始时间。'
    return
  }

  rangeBusy.value = true
  try {
    await progress.load()
    rangeResult.value = await api.fetchRealtimeListRange({
      list_id: rangeForm.list_id || undefined,
      start_at: start.toISOString(),
      end_at: end.toISOString(),
      include_videos: rangeForm.include_videos,
    })
    await progress.load()
  } catch (err) {
    rangeError.value = err instanceof Error ? err.message : String(err)
    await progress.load()
  } finally {
    rangeBusy.value = false
  }
}

onMounted(async () => {
  await Promise.all([store.load(), progress.load()])
  if (store.data?.realtime.lookback_minutes) realtimeForm.lookback_minutes = store.data.realtime.lookback_minutes
  if (store.data?.realtime.max_pages !== undefined) realtimeForm.max_pages = store.data.realtime.max_pages
  if (store.data?.oss_upload_concurrency) uploadForm.concurrency = store.data.oss_upload_concurrency
})
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>设置</h1>
        <p>当前后端运行配置。密钥只显示配置状态，不回显原文。</p>
      </div>
      <button class="icon-button" title="刷新" @click="store.load"><RefreshCcw :size="18" /></button>
    </header>
    <p v-if="store.error" class="notice error">{{ store.error }}</p>
    <WebAccessSettings />

    <section v-if="store.data" class="settings-grid">
      <div class="setting-row"><span>下载目录</span><strong>{{ store.data.download_dir }}</strong></div>
      <div class="setting-row"><span>应用数据库</span><strong>{{ store.data.app_db }}</strong></div>
      <div class="setting-row"><span>twscrape 数据库</span><strong>{{ store.data.twscrape_db }}</strong></div>
      <div class="setting-row"><span>默认 fetch limit</span><strong>{{ store.data.fetch_limit }}</strong></div>
      <div class="setting-row"><span>下载并发</span><strong>{{ store.data.download_concurrency }}</strong></div>
      <div class="setting-row"><span>OSS 上传并发</span><strong>{{ store.data.oss_upload_concurrency }}</strong></div>
      <div class="setting-row"><span>请求超时</span><strong>{{ store.data.request_timeout_seconds }}s</strong></div>
      <div class="setting-row"><span>每日增量时间</span><strong>{{ store.data.daily_run_time }}</strong></div>
      <div class="setting-row"><span>下次计划</span><strong>{{ formatDate(store.data.next_scheduled_fetch_at) }}</strong></div>
      <div class="setting-row"><span>存储模式</span><strong>{{ store.data.storage_mode }}</strong></div>
      <div class="setting-row"><span>OSS 状态</span><strong>{{ store.data.oss.configured ? '已配置' : '未配置' }}</strong></div>
      <div class="setting-row"><span>OSS bucket</span><strong>{{ store.data.oss.bucket || '-' }}</strong></div>
      <div class="setting-row"><span>OSS prefix</span><strong>{{ store.data.oss.prefix || '-' }}</strong></div>
      <div class="setting-row"><span>实时 List</span><strong>{{ store.data.realtime.list_ids?.join('、') || '-' }}</strong></div>
      <div class="setting-row"><span>实时轮询</span><strong>{{ store.data.realtime.interval_minutes }} 分钟</strong></div>
      <div class="setting-row"><span>实时窗口</span><strong>{{ store.data.realtime.lookback_minutes }} 分钟 / {{ store.data.realtime.max_pages === 0 ? '不限页数' : `${store.data.realtime.max_pages} 页` }}</strong></div>
      <div class="setting-row"><span>个人模式单次上限</span><strong>{{ store.data.realtime.individual_limit }} 条</strong></div>
      <div class="setting-row"><span>全量初始化页数</span><strong>{{ store.data.init_full_max_pages_default }}</strong></div>
      <div class="setting-row"><span>画师间延迟</span><strong>{{ store.data.artist_delay_min_default }}-{{ store.data.artist_delay_max_default }}s</strong></div>
      <div class="setting-row"><span>分页延迟</span><strong>{{ store.data.page_delay_min_default }}-{{ store.data.page_delay_max_default }}s</strong></div>
    </section>

    <section class="panel oss-panel">
      <div class="panel-title">
        <Clock3 :size="18" />
        <h2>时间区间补抓</h2>
      </div>
      <p class="hint">按浏览器本地时间选择区间。任务会扫描 X List 和个人模式画师，自动去重、下载到本地并立即推送 QQ；扫描到开始时间后停止，不限制页数。</p>
      <form class="toolbar" @submit.prevent="runRangeBackfill">
        <label class="inline-field">
          补抓范围
          <select v-model="rangeForm.list_id">
            <option value="">所有 List</option>
            <option v-for="id in store.data?.realtime.list_ids" :key="id" :value="id">{{ id }}</option>
          </select>
        </label>
        <label class="inline-field">
          开始时间
          <input v-model="rangeForm.start_at" type="datetime-local" required />
        </label>
        <label class="inline-field">
          结束时间
          <input v-model="rangeForm.end_at" type="datetime-local" required />
        </label>
        <label class="check-row">
          <input v-model="rangeForm.include_videos" type="checkbox" />
          <span>包含视频/GIF</span>
        </label>
        <button class="primary" :disabled="rangeBusy" type="submit">
          <Play :size="16" />{{ rangeBusy ? '补抓中' : '开始补抓' }}
        </button>
      </form>
      <p v-if="rangeError" class="notice error">{{ rangeError }}</p>
      <div v-if="rangeResult" class="upload-result">
        <div class="run-summary">
          <span>匹配画师 {{ rangeResult.matched_artists }}</span>
          <span>发现 {{ rangeResult.discovered }}</span>
          <span>新增 {{ rangeResult.new_or_retry }}</span>
          <span>已存在 {{ rangeResult.skipped_existing }}</span>
          <span>下载 {{ rangeResult.media_done }}</span>
          <span>推送 {{ rangeResult.bot_pushed }}</span>
          <span>推送失败 {{ rangeResult.bot_push_failed }}</span>
          <span>媒体失败 {{ rangeResult.media_failed }}</span>
          <span>个人失败 {{ rangeResult.individual_failed }}</span>
        </div>
        <p class="notice info">补抓区间：{{ formatDate(rangeResult.since_at) }} 至 {{ formatDate(rangeResult.until_at) }}</p>
        <p v-for="(item, id) in rangeResult.lists" :key="id" :class="['notice', item.error ? 'error' : 'info']">
          List {{ id }}：{{ item.error || `扫描成功，发现 ${item.discovered}` }}
        </p>
      </div>
    </section>

    <section class="panel oss-panel">
      <div class="panel-title">
        <ListFilter :size="18" />
        <h2>实时抓取</h2>
      </div>
      <p class="hint">默认扫描 X List，并用本地启用画师过滤；无法加入 List 的画师使用个人时间线补充抓取。最大页数为 0 时按回看时间边界停止。</p>
      <form class="toolbar" @submit.prevent="runRealtimeList">
        <select v-model="realtimeForm.source">
          <option value="following">正在关注</option>
          <option value="list">X List</option>
        </select>
        <select v-if="realtimeForm.source === 'list'" v-model="realtimeForm.list_id" aria-label="抓取范围">
          <option value="">所有 List</option>
          <option v-for="id in store.data?.realtime.list_ids" :key="id" :value="id">{{ id }}</option>
        </select>
        <label class="inline-field">
          回看分钟
          <input v-model.number="realtimeForm.lookback_minutes" type="number" min="1" max="180" />
        </label>
        <label class="inline-field">
          最大页数
          <input v-model.number="realtimeForm.max_pages" type="number" min="0" max="20" />
        </label>
        <label class="check-row">
          <input v-model="realtimeForm.include_videos" type="checkbox" />
          <span>包含视频/GIF</span>
        </label>
        <button class="primary" :disabled="!!realtimeBusy" type="submit">
          <Play :size="16" />执行一次
        </button>
      </form>
      <p v-if="realtimeError" class="notice error">{{ realtimeError }}</p>
      <div v-if="realtimeResult" class="upload-result">
        <div class="run-summary">
          <span>来源 {{ 'list_id' in realtimeResult ? `List ${realtimeResult.list_id}` : '正在关注' }}</span>
          <span>窗口 {{ realtimeResult.lookback_minutes }} 分钟</span>
          <span>匹配画师 {{ realtimeResult.matched_artists }}</span>
          <span>发现 {{ realtimeResult.discovered }}</span>
          <span>新增 {{ realtimeResult.new_or_retry }}</span>
          <span>已存在 {{ realtimeResult.skipped_existing }}</span>
          <span>下载 {{ realtimeResult.media_done }}</span>
          <span>失败 {{ realtimeResult.media_failed }}</span>
          <span v-if="'individual_artists' in realtimeResult">个人抓取 {{ realtimeResult.individual_artists }}</span>
          <span v-if="'individual_failed' in realtimeResult">个人失败 {{ realtimeResult.individual_failed }}</span>
        </div>
        <p class="notice info">扫描起点：{{ formatDate(realtimeResult.since_at) }}</p>
        <template v-if="'list_id' in realtimeResult">
          <p v-for="(item, id) in realtimeResult.lists" :key="id" :class="['notice', item.error ? 'error' : 'info']">
            List {{ id }}：{{ item.error || `扫描成功，发现 ${item.discovered}` }}
          </p>
        </template>
      </div>
    </section>

    <section class="panel oss-panel">
      <div class="panel-title">
        <CloudUpload :size="18" />
        <h2>OSS 上传</h2>
      </div>
      <p v-if="store.data && !store.data.oss.configured" class="notice error">OSS 尚未完整配置，只能使用本地模式。</p>
      <form class="toolbar" @submit.prevent="runUpload(true)">
        <ArtistPicker v-model="uploadForm.username" placeholder="全部画师（输入以搜索）" />
        <label class="inline-field">
          上传数量
          <input v-model.number="uploadForm.limit" type="number" min="1" :disabled="uploadForm.upload_all" />
        </label>
        <label class="check-row">
          <input v-model="uploadForm.upload_all" type="checkbox" />
          <span>全部上传</span>
        </label>
        <label class="inline-field">
          上传并发
          <input v-model.number="uploadForm.concurrency" type="number" min="1" max="64" />
        </label>
        <label class="check-row">
          <input v-model="uploadForm.reupload_uploaded" type="checkbox" />
          <span>重新上传已上传项</span>
        </label>
        <label class="check-row">
          <input v-model="uploadForm.delete_local_after_upload" type="checkbox" />
          <span>上传成功后删除本地原图</span>
        </label>
        <button class="secondary" :disabled="!!uploadBusy || !store.data?.oss.configured" type="submit">
          <Search :size="16" />Dry-run
        </button>
        <button class="primary" :disabled="!!uploadBusy || !store.data?.oss.configured" type="button" @click="runUpload(false)">
          <Play :size="16" />执行上传
        </button>
      </form>

      <p v-if="uploadError" class="notice error">{{ uploadError }}</p>

      <TaskProgressPanel />

      <div v-if="uploadResult" class="upload-result">
        <div class="run-summary">
          <span>候选 {{ uploadResult.selected }}</span>
          <span>上传 {{ uploadResult.uploaded }}</span>
          <span>跳过 {{ uploadResult.skipped }}</span>
          <span>失败 {{ uploadResult.failed }}</span>
          <span>删除本地 {{ uploadResult.deleted_local }}</span>
        </div>
        <div v-if="uploadResult.planned_keys.length" class="key-list">
          <strong>对象 key 预览</strong>
          <code v-for="key in uploadResult.planned_keys.slice(0, 50)" :key="key">{{ key }}</code>
        </div>
        <div v-if="hasUploadErrors" class="key-list error-list">
          <strong>错误</strong>
          <code v-for="(message, label) in uploadResult.errors" :key="label">{{ label }}: {{ message }}</code>
        </div>
      </div>
    </section>
  </section>
</template>
