import { beforeEach, describe, expect, it, vi } from 'vitest'
import { authApi, api } from '../api/client'
import { applyAuthStatus, clearWebSession, webAuth } from './auth-state'

const loggedIn = { enabled: true, configured: true, authenticated: true, csrf_token: 'test-csrf', expires_at: '2026-12-01T00:00:00Z' }

describe('web authentication', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    clearWebSession()
  })

  it('keeps no credential after clearing the session', () => {
    applyAuthStatus(loggedIn)
    clearWebSession()
    expect(webAuth.authenticated).toBe(false)
    expect(webAuth.csrf_token).toBeNull()
    expect(webAuth.expires_at).toBeNull()
  })

  it('includes cookie and CSRF when logging out', async () => {
    applyAuthStatus(loggedIn)
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{"ok":true}'))
    await authApi.logout()
    const init = fetchMock.mock.calls[0]![1]!
    expect(init.credentials).toBe('include')
    expect(new Headers(init.headers).get('X-CSRF-Token')).toBe('test-csrf')
    expect(webAuth.authenticated).toBe(false)
  })

  it('applies status after login', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(loggedIn)))
    await authApi.login('isolated-test-password')
    expect(webAuth.authenticated).toBe(true)
    expect(webAuth.csrf_token).toBe('test-csrf')
  })

  it('does not invalidate the session for an incorrect current password', async () => {
    applyAuthStatus(loggedIn)
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{"detail":"wrong password"}', { status: 401 }))
    await expect(authApi.password('wrong', 'new-test-password')).rejects.toThrow('wrong password')
    expect(webAuth.authenticated).toBe(true)
  })

  it('locks the UI on an expired business request', async () => {
    applyAuthStatus(loggedIn)
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{"detail":"login required"}', { status: 401 }))
    await expect(api.dashboard()).rejects.toThrow('login required')
    expect(webAuth.authenticated).toBe(false)
  })
})
