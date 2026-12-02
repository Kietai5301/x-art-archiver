<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { BadgeCheck, Download, ListChecks, RefreshCcw, RotateCcw, Send, UserRoundCheck, X } from 'lucide-vue-next'
import { api, type FollowCandidate } from '../api/client'

const items = ref<FollowCandidate[]>([])
const counts = ref<Record<string, number>>({})
const selected = ref<Set<string>>(new Set())
const search = ref('')
const sourceUsername = ref('')
const minScore = ref(0)
const onlyArtLinks = ref(false)
const statusFilter = ref<'new' | 'ignored' | 'adopted'>('new')
const busy = ref('')
const error = ref('')
const notice = ref('')
const listIds = ref<string[]>([])
const targetListId = ref('')
const defaultListId = ref('')

function listFailures(lists: Record<string, { error: string | null }> = {}) {
  return Object.entries(lists).filter(([, value]) => value.error)
    .map(([id, value]) => `List ${id}：${value.error}`).join('；')
}

function parseLinks(raw: string | null): string[] {
  if (!raw) return []
  try {
    const parsed = JSON.parse(raw)
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

function hasArtLinks(c: FollowCandidate): boolean {
  if (!c.signals) return false
  try {
    const s = JSON.parse(c.signals)
    return Array.isArray(s.art_links) && s.art_links.length > 0
  } catch {
    return false
  }
}

function domain(url: string): string {
  try {
    return new URL(url.includes('://') ? url : `http://${url}`).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

function shortListError(error: string): string {
  if (error.startsWith('RemoteProtocolError:')) return '连接中断，可重试'
  return error.length > 48 ? `${error.slice(0, 48)}…` : error
}

const filtered = computed(() =>
  items.value.filter((c) => {
    if (c.score < minScore.value) return false
    if (onlyArtLinks.value && !hasArtLinks(c)) return false
    if (search.value) {
      const q = search.value.toLowerCase()
      const hay = `${c.username} ${c.display_name ?? ''} ${c.bio ?? ''}`.toLowerCase()
      if (!hay.includes(q)) return false
    }
    return true
  }),
)

const allVisibleSelected = computed(
  () => filtered.value.length > 0 && filtered.value.every((c) => selected.value.has(c.user_id)),
)

function toggle(userId: string) {
  const next = new Set(selected.value)
  next.has(userId) ? next.delete(userId) : next.add(userId)
  selected.value = next
}

function toggleAllVisible() {
  const next = new Set(selected.value)
  if (allVisibleSelected.value) {
    filtered.value.forEach((c) => next.delete(c.user_id))
  } else {
    filtered.value.forEach((c) => next.add(c.user_id))
  }
  selected.value = next
}

async function load() {
  error.value = ''
  try {
    const [res, settings] = await Promise.all([api.candidates(statusFilter.value), api.realtimeLists()])
    listIds.value = settings.list_ids
    defaultListId.value = settings.default_list_id || ''
    if (!listIds.value.includes(targetListId.value)) targetListId.value = defaultListId.value
    items.value = res.items
    counts.value = res.counts
    selected.value = new Set()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  }
}

async function runImport() {
  const username = sourceUsername.value.trim().replace(/^@/, '')
  if (!username) return
  busy.value = 'import'
  error.value = ''
  notice.value = ''
  try {
    const r = await api.importFollowing(username)
    notice.value = `导入完成：新增 ${r.imported}，刷新 ${r.refreshed}，已在列表 ${r.skipped_existing}，已处理过 ${r.skipped_decided}（共扫描 ${r.total}）`
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

async function reconcileFullList() {
  busy.value = 'reconcile-list'
  error.value = ''
  notice.value = ''
  try {
    const r = await api.reconcileCandidatesWithList()
    const failures = listFailures(r.lists)
    notice.value = `对账${failures ? '部分完成' : '完成'}：读取 ${r.list_count} 个不同成员，扫描 ${r.pages} 页，自动采纳 ${r.adopted} 个，仍待定 ${r.remaining} 个`
    await load()
    if (failures) error.value = failures
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

async function reconcileCurrent() {
  busy.value = 'reconcile-current'
  error.value = ''
  notice.value = ''
  try {
    const r = await api.reconcileCurrentCandidates()
    const failures = listFailures(r.lists)
    const scope = failures ? '部分 List 未核验' : r.full_scan ? '已扫完所有 List' : '未扫描所有 List'
    notice.value = `当前候选对账完成：${scope}，目标 ${r.targets} 个，自动采纳 ${r.adopted} 个，仍待定 ${r.remaining} 个；扫描 ${r.pages} 页、${r.members_scanned} 个不同成员`
    await load()
    if (failures) error.value = failures
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

async function decide(action: 'submit-list' | 'confirm-list' | 'adopt-individual' | 'ignore' | 'restore') {
  const ids = [...selected.value]
  if (!ids.length) return
  busy.value = action
  error.value = ''
  notice.value = ''
  try {
    if (action === 'submit-list') {
      const r = await api.submitCandidatesToList(ids, targetListId.value)
      notice.value = `已向 List ${r.list_id} 提交 ${r.submitted} 个加入请求，全部保留为候选，等待确认`
      if (Object.keys(r.warnings).length) {
        notice.value += `；${Object.keys(r.warnings).length} 个请求结果不确定：${Object.entries(r.warnings).map(([name, reason]) => `@${name}: ${reason}`).join('；')}`
      }
    } else if (action === 'confirm-list') {
      const r = await api.confirmCandidatesInList(ids, targetListId.value)
      notice.value = `已人工确认并采纳 ${r.confirmed} 个画师，抓取来源设为 List`
    } else if (action === 'adopt-individual') {
      const r = await api.adoptCandidatesAsIndividual(ids)
      notice.value = `已采纳 ${r.individual} 个画师为个人抓取`
    } else if (action === 'ignore') {
      const r = await api.ignoreCandidates(ids)
      notice.value = `已忽略 ${r.ignored} 个`
    } else {
      const r = await api.restoreCandidates(ids)
      notice.value = `已恢复 ${r.restored} 个为待定`
    }
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

async function changeStatus(status: 'new' | 'ignored' | 'adopted') {
  statusFilter.value = status
  await load()
}

onMounted(load)
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>候选画师</h1>
      </div>
      <button class="icon-button" title="刷新" @click="load"><RefreshCcw :size="18" /></button>
    </header>

    <form class="toolbar" @submit.prevent="runImport">
      <label class="inline-field">
        导入来源
        <input v-model="sourceUsername" placeholder="X 用户名" autocomplete="off" required />
      </label>
      <button class="primary" :disabled="!!busy || !sourceUsername.trim().replace(/^@/, '')" type="submit">
        <Download :size="16" />{{ busy === 'import' ? '导入中…' : '导入关注' }}
      </button>
    </form>
    <p v-if="error" class="notice error">{{ error }}</p>
    <p v-if="notice" class="notice info">{{ notice }}</p>

    <div class="toolbar">
      <label class="inline-field">
        视图
        <select :value="statusFilter" @change="changeStatus(($event.target as HTMLSelectElement).value as any)">
          <option value="new">待定</option>
          <option value="ignored">已忽略</option>
          <option value="adopted">已采纳</option>
        </select>
      </label>
      <input v-model="search" placeholder="搜索 用户名 / 显示名 / bio" autocomplete="off" />
      <label class="inline-field">最低分 <input v-model.number="minScore" type="number" min="0" max="100" /></label>
      <label class="inline-field"><input v-model="onlyArtLinks" type="checkbox" /> 只看带画站链接</label>
      <span class="spacer" />
      <template v-if="statusFilter === 'new'">
        <button class="primary" :disabled="!!busy || !(counts.new ?? 0)" @click="reconcileCurrent">
          <ListChecks :size="16" />{{ busy === 'reconcile-current' ? '候选对账中…' : '当前候选对账' }}
        </button>
        <button class="secondary" :disabled="!!busy || !(counts.new ?? 0)" @click="reconcileFullList">
          <RefreshCcw :size="16" />{{ busy === 'reconcile-list' ? '全量对账中…' : '全量 List 对账' }}
        </button>
        <label class="inline-field">
          目标 List
          <select v-model="targetListId" :disabled="!!busy || !listIds.length">
            <option v-if="!listIds.length" value="">未配置</option>
            <option v-for="id in listIds" :key="id" :value="id">{{ id }}{{ id === defaultListId ? '（默认）' : '' }}</option>
          </select>
        </label>
        <button class="primary" :disabled="!selected.size || !!busy || !targetListId" @click="decide('submit-list')">
          <Send :size="16" />提交加入 List ({{ selected.size }})
        </button>
        <button class="secondary" :disabled="!selected.size || !!busy || !targetListId" @click="decide('confirm-list')">
          <BadgeCheck :size="16" />人工确认已在 List
        </button>
        <button class="secondary" :disabled="!selected.size || !!busy" @click="decide('adopt-individual')">
          <UserRoundCheck :size="16" />采纳为个人抓取
        </button>
        <button class="secondary" :disabled="!selected.size || !!busy" @click="decide('ignore')">
          <X :size="16" />忽略选中
        </button>
      </template>
      <template v-else>
        <button class="primary" :disabled="!selected.size || !!busy" @click="decide('restore')">
          <RotateCcw :size="16" />恢复为待定 ({{ selected.size }})
        </button>
      </template>
    </div>

    <p class="hint">
      待定 {{ counts.new ?? 0 }} · 已采纳 {{ counts.adopted ?? 0 }} · 已忽略 {{ counts.ignored ?? 0 }}
      · 当前显示 {{ filtered.length }}
    </p>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th class="check-col"><input type="checkbox" :checked="allVisibleSelected" @change="toggleAllVisible" /></th>
            <th>username</th>
            <th>显示名</th>
            <th>分数</th>
            <th>媒体</th>
            <th>粉丝</th>
            <th>bio</th>
            <th>链接</th>
            <th>List 状态</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="c in filtered" :key="c.user_id" :class="{ 'row-selected': selected.has(c.user_id) }">
            <td class="check-col">
              <input type="checkbox" :checked="selected.has(c.user_id)" @change="toggle(c.user_id)" />
            </td>
            <td>
              <a :href="`https://x.com/${c.username}`" target="_blank" rel="noreferrer">@{{ c.username }}</a>
            </td>
            <td>{{ c.display_name || '-' }}</td>
            <td><span :class="['score-badge', c.score >= 60 ? 'high' : c.score >= 30 ? 'mid' : 'low']">{{ c.score }}</span></td>
            <td>{{ c.media_count }}</td>
            <td>{{ c.followers_count }}</td>
            <td class="bio-cell">{{ c.bio || '-' }}</td>
            <td class="links-cell">
              <a
                v-for="link in parseLinks(c.links)"
                :key="link"
                :href="link"
                target="_blank"
                rel="noreferrer"
                class="link-chip"
              >
                {{ domain(link) }}
              </a>
            </td>
            <td class="list-status-cell">
              <template v-if="c.list_add_checked_at">
                <span :class="['badge', c.list_add_error ? 'paused' : 'running']">
                  {{ c.list_add_error ? '请求结果不确定' : '等待人工确认' }}
                </span>
                <div v-if="c.list_add_error" class="list-error-message" :title="c.list_add_error">
                  {{ shortListError(c.list_add_error) }}
                </div>
              </template>
              <span v-else>未提交</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-if="!filtered.length" class="empty">
        {{ statusFilter === 'new' ? '没有待处理的候选。先从关注列表导入，或调整筛选条件。' : '该视图下没有候选。' }}
      </p>
    </div>
  </section>
</template>
