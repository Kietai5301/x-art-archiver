<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { KeyRound, LogOut, RefreshCcw, Trash2 } from 'lucide-vue-next'
import { authApi, type WebSession } from '../api/client'
import { webAuth } from '../lib/auth-state'
import { formatDate } from '../lib/format'

const sessions = ref<WebSession[]>([])
const error = ref('')
const busy = ref(false)
const form = reactive({ current: '', next: '', confirm: '' })

async function load() {
  if (!webAuth.enabled) return
  error.value = ''
  try { sessions.value = await authApi.sessions() } catch (err) { error.value = err instanceof Error ? err.message : String(err) }
}

async function revoke(session: WebSession) {
  try {
    await authApi.revoke(session.id)
    if (session.current) await authApi.status()
    else await load()
  } catch (err) { error.value = err instanceof Error ? err.message : String(err) }
}

async function revokeAll() {
  if (!window.confirm('退出所有设备的网页登录？')) return
  try { await authApi.revokeAll() } catch (err) { error.value = err instanceof Error ? err.message : String(err) }
}

async function password() {
  error.value = ''
  if (form.next !== form.confirm) { error.value = '两次输入的新密码不一致'; return }
  if (!window.confirm('修改密码后所有设备需要重新登录。确认修改？')) return
  busy.value = true
  try {
    await authApi.password(form.current, form.next)
    form.current = form.next = form.confirm = ''
  } catch (err) { error.value = err instanceof Error ? err.message : String(err) } finally { busy.value = false }
}

onMounted(load)
</script>

<template>
  <section v-if="webAuth.enabled" class="web-access">
    <div class="page-header"><h2>网页登录</h2><div class="row-actions"><button class="icon-button" title="刷新登录设备" aria-label="刷新登录设备" @click="load"><RefreshCcw :size="18" /></button><button class="secondary-button" @click="revokeAll"><LogOut :size="16" />退出所有设备</button></div></div>
    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <div class="table-wrap"><table><thead><tr><th>设备</th><th>来源 IP</th><th>登录时间</th><th>到期时间</th><th></th></tr></thead><tbody><tr v-for="session in sessions" :key="session.id"><td class="session-agent"><span v-if="session.current" class="status-badge">当前设备</span> {{ session.user_agent || '未知设备' }}</td><td>{{ session.client_ip }}</td><td>{{ formatDate(session.created_at) }}</td><td>{{ formatDate(session.expires_at) }}</td><td><button class="icon-button" title="退出该设备" aria-label="退出该设备" @click="revoke(session)"><Trash2 :size="16" /></button></td></tr></tbody></table></div>
    <form class="password-change" @submit.prevent="password"><label>当前密码<input v-model="form.current" type="password" autocomplete="current-password" required maxlength="256" :disabled="busy" /></label><label>新密码<input v-model="form.next" type="password" autocomplete="new-password" required minlength="12" maxlength="256" :disabled="busy" /></label><label>确认新密码<input v-model="form.confirm" type="password" autocomplete="new-password" required minlength="12" maxlength="256" :disabled="busy" /></label><button class="primary-button" type="submit" :disabled="busy"><KeyRound :size="16" />{{ busy ? '正在修改' : '修改密码' }}</button></form>
  </section>
</template>
