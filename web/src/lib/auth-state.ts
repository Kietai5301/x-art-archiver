import { reactive } from 'vue'

export type AuthStatus = {
  enabled: boolean
  configured: boolean
  authenticated: boolean
  csrf_token: string | null
  expires_at: string | null
}

export const webAuth = reactive<AuthStatus>({
  enabled: true, configured: false, authenticated: false, csrf_token: null, expires_at: null,
})

export function clearWebSession() {
  webAuth.authenticated = false
  webAuth.csrf_token = null
  webAuth.expires_at = null
}

export function applyAuthStatus(status: AuthStatus) {
  Object.assign(webAuth, status)
  return status
}
