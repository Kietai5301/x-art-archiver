<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { ChevronLeft, ChevronRight, ExternalLink, ImageIcon, Play, RefreshCcw, X } from 'lucide-vue-next'
import { mediaUrl, ossMediaUrl, thumbnailUrl, type GalleryTweet, type MediaItem } from '../api/client'
import ArtistPicker from '../components/ArtistPicker.vue'
import { useGalleryStore } from '../stores/gallery'
import { formatDate } from '../lib/format'

const gallery = useGalleryStore()
const username = ref('')
const storage = ref('local')
const mediaType = ref('')
const dateFrom = ref('')
const dateTo = ref('')
const page = ref(1)
const pageSize = ref(60)
const loadedOss = ref(new Set<string>())
const failedThumbnails = ref(new Set<string>())
const positions = ref(new Map<string, number>())
const preview = ref<GalleryTweet | null>(null)
const dialog = ref<HTMLDialogElement | null>(null)
let appliedFilters = filterQuery()

function activeSlide(group: GalleryTweet) {
  const index = Math.min(positions.value.get(group.tweet_id) ?? 0, group.items.length - 1)
  return { group, index, item: group.items[index]! }
}

const cards = computed(() => gallery.groups.map(activeSlide))
const previewSlide = computed(() => preview.value && activeSlide(preview.value))

function keyOf(item: MediaItem): string {
  return `${item.tweet_id}:${item.media_index}`
}

function srcFor(item: MediaItem): string | null {
  const local = mediaUrl(item)
  if (local) return local
  if (loadedOss.value.has(keyOf(item))) return ossMediaUrl(item)
  return null
}

function canLoadOss(item: MediaItem): boolean {
  return !mediaUrl(item) && !!ossMediaUrl(item)
}

function thumbFor(item: MediaItem): string | null {
  return srcFor(item) && !failedThumbnails.value.has(keyOf(item)) ? thumbnailUrl(item) : null
}

function loadOss(item: MediaItem) {
  if (!canLoadOss(item)) return
  loadedOss.value.add(keyOf(item))
}

function loadAllOssOnPage() {
  const next = new Set(loadedOss.value)
  for (const { item } of cards.value) {
    if (canLoadOss(item)) next.add(keyOf(item))
  }
  loadedOss.value = next
}

function move(group: GalleryTweet, delta: number) {
  const index = activeSlide(group).index + delta
  const item = group.items[index]
  if (!item) return
  positions.value.set(group.tweet_id, index)
  loadOss(item)
}

async function openPreview(group: GalleryTweet, item: MediaItem) {
  if (!srcFor(item)) {
    loadOss(item)
    return
  }
  preview.value = group
  await nextTick()
  dialog.value?.showModal()
}

function filterQuery() {
  const query = new URLSearchParams()
  if (username.value) query.set('username', username.value)
  if (storage.value && storage.value !== 'all') query.set('storage', storage.value)
  if (storage.value === 'all') query.set('storage', 'stored')
  if (mediaType.value) query.set('media_type', mediaType.value)
  if (dateFrom.value) query.set('date_from', dateFrom.value)
  if (dateTo.value) query.set('date_to', dateTo.value)
  query.set('limit', String(pageSize.value))
  return query
}

async function load(targetPage = 1, filters = filterQuery()) {
  if (gallery.loading) return
  const query = new URLSearchParams(filters)
  query.set('offset', String((targetPage - 1) * Number(query.get('limit'))))
  const pageChanged = targetPage !== page.value
  if (await gallery.load(query)) {
    page.value = targetPage
    appliedFilters = filters
    positions.value.clear()
    loadedOss.value.clear()
    failedThumbnails.value.clear()
    if (pageChanged) window.scrollTo({ top: 0, behavior: 'instant' })
  }
}

onMounted(() => void load())
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>图库</h1>
      </div>
      <div class="header-actions">
        <button class="secondary" :disabled="gallery.loading" @click="loadAllOssOnPage">
          <ImageIcon :size="16" />加载本页 OSS 图片
        </button>
        <button class="icon-button" title="刷新" aria-label="刷新图库" @click="load(page, appliedFilters)"><RefreshCcw :size="18" /></button>
      </div>
    </header>

    <form class="toolbar" @submit.prevent="load()">
      <ArtistPicker v-model="username" placeholder="全部画师（输入以搜索）" />
      <select v-model="storage">
        <option value="local">本地</option>
        <option value="oss">OSS</option>
        <option value="all">全部</option>
      </select>
      <select v-model="mediaType">
        <option value="">全部类型</option>
        <option value="photo">photo</option>
        <option value="video">video</option>
        <option value="animated_gif">gif</option>
      </select>
      <select v-model.number="pageSize">
        <option :value="30">30 条推文 / 页</option>
        <option :value="60">60 条推文 / 页</option>
        <option :value="120">120 条推文 / 页</option>
      </select>
      <input v-model="dateFrom" type="date" title="开始日期" />
      <input v-model="dateTo" type="date" title="结束日期" />
      <button class="primary" :disabled="gallery.loading">筛选</button>
    </form>
    <p v-if="gallery.error" class="notice error">{{ gallery.error }}</p>

    <div class="gallery-grid">
      <article v-for="{ group, item, index } in cards" :key="group.tweet_id" class="media-tile">
        <div class="media-stage">
          <button class="media-button" type="button" :aria-label="srcFor(item) ? `查看 @${item.username} 的媒体 ${index + 1}` : '加载 OSS 媒体'" @click="openPreview(group, item)">
            <img v-if="thumbFor(item)" :key="keyOf(item)" :src="thumbFor(item)!" :alt="`@${item.username} ${index + 1}`"
              loading="lazy" decoding="async" @error="failedThumbnails.add(keyOf(item))" />
            <span v-else-if="srcFor(item)" class="media-placeholder">
              <ImageIcon v-if="item.media_type === 'photo'" :size="24" />
              <Play v-else :size="24" />
            </span>
            <span v-else class="media-placeholder">OSS 按需加载</span>
          </button>
          <template v-if="group.items.length > 1">
            <span class="media-count" aria-live="polite">{{ index + 1 }} / {{ group.items.length }}</span>
            <button class="media-step previous" type="button" title="上一张" aria-label="上一张" :disabled="index === 0" @click="move(group, -1)"><ChevronLeft :size="20" /></button>
            <button class="media-step next" type="button" title="下一张" aria-label="下一张" :disabled="index === group.items.length - 1" @click="move(group, 1)"><ChevronRight :size="20" /></button>
          </template>
        </div>
        <div class="media-meta">
          <strong>@{{ item.username }}</strong>
          <span>{{ formatDate(item.tweet_created_at) }}</span>
          <span>{{ item.media_type }} · {{ item.local_path ? '本地' : '-' }}{{ item.object_key ? ' / OSS' : '' }}</span>
          <a :href="item.tweet_url" target="_blank" rel="noreferrer"><ExternalLink :size="14" />原帖</a>
          <button v-if="canLoadOss(item) && !loadedOss.has(keyOf(item))" class="text-button" @click="loadOss(item)">加载 OSS</button>
        </div>
      </article>
    </div>
    <p v-if="!cards.length && !gallery.loading && !gallery.error" class="empty">{{ gallery.hasMore ? '本页没有可显示的媒体，可继续翻页。' : '没有匹配的媒体。' }}</p>

    <div class="pagination-row">
      <button class="secondary" :disabled="page === 1 || gallery.loading" @click="load(page - 1, appliedFilters)">上一页</button>
      <span>第 {{ page }} 页 · {{ cards.length }} 条推文</span>
      <button class="secondary" :disabled="!gallery.hasMore || gallery.loading" @click="load(page + 1, appliedFilters)">下一页</button>
    </div>

    <dialog ref="dialog" class="lightbox" aria-label="媒体预览" @close="preview = null" @click.self="dialog?.close()"
      @keydown.left.prevent="preview && move(preview, -1)" @keydown.right.prevent="preview && move(preview, 1)">
      <template v-if="previewSlide">
        <button class="lightbox-close" type="button" title="关闭" aria-label="关闭预览" autofocus @click="dialog?.close()"><X :size="22" /></button>
        <div class="lightbox-stage" @click.self="dialog?.close()">
          <img v-if="previewSlide.item.media_type === 'photo'" :src="srcFor(previewSlide.item)!" :alt="`@${previewSlide.item.username} ${previewSlide.index + 1}`" />
          <video v-else :src="srcFor(previewSlide.item)!" playsinline controls />
          <template v-if="previewSlide.group.items.length > 1">
            <button class="media-step previous" type="button" title="上一张" aria-label="预览上一张" :disabled="previewSlide.index === 0" @click="move(previewSlide.group, -1)"><ChevronLeft :size="22" /></button>
            <button class="media-step next" type="button" title="下一张" aria-label="预览下一张" :disabled="previewSlide.index === previewSlide.group.items.length - 1" @click="move(previewSlide.group, 1)"><ChevronRight :size="22" /></button>
          </template>
        </div>
        <div class="lightbox-meta" @click.self="dialog?.close()">
          <span>@{{ previewSlide.item.username }}</span>
          <span aria-live="polite">{{ previewSlide.index + 1 }} / {{ previewSlide.group.items.length }}</span>
          <a :href="previewSlide.item.tweet_url" target="_blank" rel="noreferrer">原帖</a>
        </div>
      </template>
    </dialog>
  </section>
</template>
