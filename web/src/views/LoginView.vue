<script setup lang="ts">
import { ref } from 'vue'
import { Archive, Eye, EyeOff, LoaderCircle, LogIn } from 'lucide-vue-next'
import { authApi } from '../api/client'
import { webAuth } from '../lib/auth-state'

const password = ref('')
const visible = ref(false)
const busy = ref(false)
const error = ref('')

async function login() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await authApi.login(password.value)
    password.value = ''
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <main class="login-page">
    <form class="login-form" @submit.prevent="login">
      <div class="login-brand"><Archive :size="26" /><span>x-art-archiver</span></div>
      <h1>管理员登录</h1>
      <p v-if="!webAuth.configured" class="notice">管理员密码尚未设置</p>
      <label v-else class="login-label" for="admin-password">密码</label>
      <div v-if="webAuth.configured" class="password-field">
        <input id="admin-password" v-model="password" :type="visible ? 'text' : 'password'" autocomplete="current-password" required maxlength="256" autofocus :disabled="busy" />
        <button type="button" class="icon-button" :title="visible ? '隐藏密码' : '显示密码'" :aria-label="visible ? '隐藏密码' : '显示密码'" @click="visible = !visible"><component :is="visible ? EyeOff : Eye" :size="18" /></button>
      </div>
      <p v-if="error" class="notice error" role="alert">{{ error }}</p>
      <button v-if="webAuth.configured" class="primary-button login-submit" type="submit" :disabled="busy || !password"><component :is="busy ? LoaderCircle : LogIn" :size="18" :class="{ spinning: busy }" />{{ busy ? '正在登录' : '登录' }}</button>
    </form>
  </main>
</template>
