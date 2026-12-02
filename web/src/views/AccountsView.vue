<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Clock3, RefreshCcw, Save, ShieldCheck, Upload } from 'lucide-vue-next'
import { api, type RateLimitItem } from '../api/client'
import { useAccountsStore } from '../stores/accounts'
import { redactSecretPreview } from '../lib/redaction'
import { formatDate } from '../lib/format'

const store = useAccountsStore()
const form = reactive({ username: '', auth_token: '', ct0: '', proxy: '', note: '' })
const importPath = ref('')
const message = ref('')
const error = ref('')
const busy = ref('')
const rateLimits = ref<RateLimitItem[]>([])

const lockedCount = computed(() => rateLimits.value.filter((item) => item.is_locked).length)

async function loadAll() {
  await Promise.all([store.load(), loadRateLimits()])
}

async function loadRateLimits() {
  const response = await api.rateLimits()
  rateLimits.value = response.items
}

async function run(label: string, action: () => Promise<unknown>) {
  busy.value = label
  error.value = ''
  message.value = ''
  try {
    await action()
    await loadAll()
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = ''
  }
}

async function saveAccount() {
  await run('save', async () => {
    await api.addAccount({ ...form })
    form.username = ''
    form.auth_token = ''
    form.ct0 = ''
    form.proxy = ''
    form.note = ''
    message.value = '账号已保存，密钥输入框已清空。'
  })
}

function accountRateLimits(username: string): RateLimitItem[] {
  return rateLimits.value.filter((item) => item.username === username)
}

function quotaText(item: RateLimitItem): string {
  if (item.remaining === 0) return '剩余 0'
  if (item.remaining === null || item.remaining === undefined) return '剩余未知'
  return item.limit ? `剩余 ${item.remaining}/${item.limit}` : `剩余 ${item.remaining}`
}

function queueLabel(item: RateLimitItem): string {
  return item.source === 'app' ? `${item.queue} / app` : item.queue
}

onMounted(loadAll)
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div>
        <h1>账号池</h1>
        <p>添加 cookie 账号、批量导入并同步到 twscrape。</p>
      </div>
      <button class="icon-button" title="刷新" @click="loadAll"><RefreshCcw :size="18" /></button>
    </header>

    <div class="split">
      <form class="panel form-panel" @submit.prevent="saveAccount">
        <h2>添加 cookie 账号</h2>
        <input v-model="form.username" placeholder="username" autocomplete="off" />
        <input v-model="form.auth_token" placeholder="auth_token" autocomplete="off" type="password" />
        <input v-model="form.ct0" placeholder="ct0" autocomplete="off" type="password" />
        <input v-model="form.proxy" placeholder="proxy，可选" autocomplete="off" />
        <input v-model="form.note" placeholder="note，可选" autocomplete="off" />
        <div class="secret-preview">
          <span>auth_token: {{ redactSecretPreview(form.auth_token) || '-' }}</span>
          <span>ct0: {{ redactSecretPreview(form.ct0) || '-' }}</span>
        </div>
        <button class="primary" :disabled="!form.username || !form.auth_token || !form.ct0 || !!busy">
          <Save :size="16" />保存
        </button>
      </form>

      <form class="panel form-panel" @submit.prevent="run('import', () => api.importAccounts(importPath))">
        <h2>批量导入</h2>
        <input v-model="importPath" placeholder="CSV/JSON 文件路径" autocomplete="off" />
        <button class="secondary" :disabled="!importPath || !!busy"><Upload :size="16" />导入</button>
        <button type="button" class="primary" :disabled="!!busy" @click="run('sync', api.syncAccounts)">
          <ShieldCheck :size="16" />同步 twscrape
        </button>
      </form>
    </div>

    <section class="panel rate-limit-panel">
      <div class="panel-title">
        <Clock3 :size="18" />
        <h2>抓取额度状态</h2>
      </div>
      <div class="run-summary">
        <span class="badge" :class="lockedCount ? 'partial' : 'ok'">锁定队列 {{ lockedCount }}</span>
        <span class="badge muted">记录 {{ rateLimits.length }}</span>
      </div>
      <p class="hint">
        当前 twscrape 持久库只记录锁定重置时间与请求统计；未锁定队列的精确剩余额度显示为未知，锁定时显示剩余 0。
      </p>
    </section>

    <p v-if="message" class="notice ok">{{ message }}</p>
    <p v-if="error || store.error" class="notice error">{{ error || store.error }}</p>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>username</th>
            <th>启用</th>
            <th>active</th>
            <th>额度 / 重置</th>
            <th>auth_token</th>
            <th>ct0</th>
            <th>proxy</th>
            <th>note</th>
            <th>error</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="account in store.items" :key="account.username">
            <td>@{{ account.username }}</td>
            <td><span :class="['badge', account.enabled ? 'ok' : 'muted']">{{ account.enabled ? '是' : '否' }}</span></td>
            <td><span :class="['badge', account.active ? 'ok' : 'muted']">{{ account.active ? '是' : '否' }}</span></td>
            <td class="rate-limit-cell">
              <div v-if="accountRateLimits(account.username).length" class="rate-limit-list">
                <div v-for="item in accountRateLimits(account.username)" :key="`${item.source}:${item.queue}`" class="rate-limit-row">
                  <span :class="['badge', item.is_locked ? 'failed' : 'ok']">{{ queueLabel(item) }}</span>
                  <span>{{ quotaText(item) }}</span>
                  <span>已用 {{ item.requests_used }}</span>
                  <span>重置 {{ formatDate(item.reset_at) }}</span>
                </div>
              </div>
              <span v-else class="muted-text">暂无记录</span>
            </td>
            <td>{{ account.has_auth_token ? '已保存' : '缺失' }}</td>
            <td>{{ account.has_ct0 ? '已保存' : '缺失' }}</td>
            <td>{{ account.proxy || '-' }}</td>
            <td>{{ account.note || '-' }}</td>
            <td class="error-cell">{{ account.last_error || '-' }}</td>
            <td class="row-actions">
              <button class="secondary" @click="run('toggle', () => account.enabled ? api.disableAccount(account.username) : api.enableAccount(account.username))">
                {{ account.enabled ? '禁用' : '启用' }}
              </button>
              <button class="danger" @click="run('delete', () => api.deleteAccount(account.username))">删除</button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-if="!store.items.length && !store.loading" class="empty">还没有可管理的本地账号。</p>
    </div>
  </section>
</template>
