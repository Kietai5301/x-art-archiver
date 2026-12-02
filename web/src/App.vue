<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  Activity,
  Archive,
  Gauge,
  Image,
  KeyRound,
  ListChecks,
  LogOut,
  Settings,
  UserPlus,
  Users,
} from 'lucide-vue-next'
import { API_BASE, authApi } from './api/client'
import { webAuth } from './lib/auth-state'
import LoginView from './views/LoginView.vue'
import { useProgressStore } from './stores/progress'

const progress = useProgressStore()
const apiLabel = API_BASE.replace(/^https?:\/\//, '')
const ready = ref(false)
const authError = ref('')
const unlocked = computed(() => ready.value && (!webAuth.enabled || webAuth.authenticated))

async function loadAuth() {
  authError.value = ''
  try {
    await authApi.status()
    ready.value = true
  } catch (err) {
    authError.value = err instanceof Error ? err.message : String(err)
  }
}

async function logout() {
  try { await authApi.logout() } catch (err) { window.alert(err instanceof Error ? err.message : String(err)) }
}

const navItems = [
  { to: '/dashboard', label: '总览', icon: Gauge },
  { to: '/artists', label: '画师', icon: Users },
  { to: '/candidates', label: '候选', icon: UserPlus },
  { to: '/gallery', label: '图库', icon: Image },
  { to: '/accounts', label: '账号池', icon: KeyRound },
  { to: '/runs', label: '任务', icon: ListChecks },
  { to: '/settings', label: '设置', icon: Settings },
]

watch(unlocked, value => value ? progress.startPolling() : progress.stopPolling())
onMounted(loadAuth)
onUnmounted(progress.stopPolling)
</script>

<template>
  <main v-if="!ready" class="login-page"><div class="login-form"><h1>x-art-archiver</h1><p v-if="!authError">正在连接</p><p v-else class="notice error" role="alert">{{ authError }}</p><button v-if="authError" class="primary-button" @click="loadAuth">重试</button></div></main>
  <LoginView v-else-if="!unlocked" />
  <div v-else class="app-shell">
    <aside class="sidebar">
      <RouterLink to="/dashboard" class="brand">
        <Archive :size="22" />
        <span>x-art-archiver</span>
      </RouterLink>
      <nav class="nav">
        <RouterLink v-for="item in navItems" :key="item.to" :to="item.to" class="nav-link">
          <component :is="item.icon" :size="18" />
          <span>{{ item.label }}</span>
          <span v-if="item.to === '/runs' && progress.activeCount" class="nav-status-dot" title="任务运行中"></span>
        </RouterLink>
      </nav>
      <div class="api-pill">
        <Activity :size="16" />
        <span>{{ apiLabel }}</span>
        <button v-if="webAuth.enabled" class="icon-button" title="退出登录" aria-label="退出登录" @click="logout"><LogOut :size="18" /></button>
      </div>
    </aside>
    <main class="main">
      <RouterView />
    </main>
  </div>
</template>
