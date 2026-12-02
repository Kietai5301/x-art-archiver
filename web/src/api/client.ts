import { applyAuthStatus, clearWebSession, webAuth, type AuthStatus } from '../lib/auth-state'

function resolveApiBase(): string {
  const configured = import.meta.env.VITE_API_BASE
  if (configured) {
    return configured.replace(/\/$/, '')
  }

  return ''
}

export const API_BASE = resolveApiBase()

export type Dashboard = {
  artists: { total: number; enabled: number; failing: number; auth_blocked: number; suspended: number }
  media: { total: number; done: number; failed: number; pending: number; missing?: number }
  accounts: { managed: number; enabled: number; active: number; locked: number }
  storage: { local_done: number; oss_uploaded: number }
  last_fetch_at: string | null
  next_scheduled_fetch_at: string | null
  daily_run_time: string
  storage_mode: string
  oss_configured: boolean
  recent_failures: Array<{
    tweet_id: string
    media_index: number
    username: string
    media_type: string
    tweet_url: string
    tweet_created_at: string
    error: string | null
    error_type: string | null
    last_failed_at: string | null
  }>
  last_run: Run | null
}

export type SetupStatus = {
  version: string
  ready_for_incremental: boolean
  checklist: Record<string, boolean>
  counts: { accounts_enabled: number; artists_enabled: number; media_done: number }
  next_scheduled_fetch_at: string | null
}

export type Artist = {
  username: string
  user_id: string
  display_name: string | null
  enabled: number
  health_state: string
  realtime_source: 'list' | 'individual'
  realtime_list_error: string | null
  realtime_list_checked_at: string | null
  latest_known_tweet_at: string | null
  oldest_known_tweet_at?: string | null
  last_success_at: string | null
  init_status: string | null
  init_started_at?: string | null
  init_completed_at?: string | null
  init_last_cursor?: string | null
  init_pages_scanned?: number
  init_media_found?: number
  init_last_error?: string | null
  media_count?: number
  failed_count?: number
  last_error?: string | null
  created_at?: string | null
  current_username?: string | null
}

export type ArtistListItem = Pick<
  Artist,
  | 'username'
  | 'user_id'
  | 'display_name'
  | 'enabled'
  | 'health_state'
  | 'realtime_source'
  | 'init_status'
  | 'current_username'
>

export type ArtistPage = {
  items: ArtistListItem[]
  total: number
  page: number
  page_size: number
  pages: number
}

export type ArtistPageQuery = {
  search?: string
  init_status?: string
  sort_by?: string
  sort_dir?: 'asc' | 'desc'
  page?: number
  page_size?: number
}

export type UsernameHistory = {
  user_id: string
  username: string
  first_seen_at: string | null
  last_seen_at: string | null
}

export type FollowCandidate = {
  user_id: string
  username: string
  display_name: string | null
  bio: string | null
  media_count: number
  followers_count: number
  statuses_count: number
  links: string | null
  score: number
  signals: string | null
  status: string
  source: string | null
  imported_at: string | null
  decided_at: string | null
  list_add_error: string | null
  list_add_checked_at: string | null
}

export type CandidatesResponse = {
  items: FollowCandidate[]
  counts: Record<string, number>
}

export type ImportFollowingResult = {
  total: number
  imported: number
  refreshed: number
  skipped_existing: number
  skipped_decided: number
}

export type Account = {
  username: string
  enabled: number
  active: number
  locked_until: string | null
  last_error: string | null
  has_auth_token: number
  has_ct0: number
  proxy: string | null
  note: string | null
}

export type RateLimitItem = {
  username: string
  queue: string
  source: string
  requests_used: number
  remaining: number | null
  limit: number | null
  reset_at: string | null
  locked_until: string | null
  is_locked: boolean
  active: boolean | null
  last_used: string | null
  error_msg: string | null
  reason: string | null
  last_http_status: number | null
}

export type RateLimitsResponse = {
  items: RateLimitItem[]
  cooldowns: Array<Record<string, unknown>>
}

export type Run = {
  run_id: string
  mode: string
  status: string
  started_at: string
  finished_at: string | null
  artists_processed: number
  media_done: number
  media_failed: number
  error: string | null
}

export type MediaItem = {
  tweet_id: string
  media_index: number
  username: string
  media_type: string
  tweet_url: string
  tweet_created_at: string
  local_path: string | null
  status: string
  error: string | null
  preview_url: string | null
  thumbnail_url?: string | null
  object_key?: string | null
  bucket?: string | null
  oss_url?: string | null
  oss_preview_url?: string | null
  retry_count?: number
  next_retry_at?: string | null
  last_http_status?: number | null
  error_type?: string | null
  last_failed_at?: string | null
}

export type GalleryTweet = { tweet_id: string; items: MediaItem[] }
export type GalleryPage = { groups: GalleryTweet[]; has_more: boolean }

export type ProgressItem = {
  username: string
  tweet_id: string
  media_index: number
  media_type: string
  tweet_url: string
  tweet_created_at: string
  source_url: string
  status?: string
}

export type ProgressSnapshot = {
  task_id?: string | null
  active: boolean
  operation: string | null
  label: string | null
  phase: string
  started_at: string | null
  finished_at: string | null
  total: number
  completed: number
  done: number
  skipped: number
  failed: number
  current: ProgressItem | null
  recent: ProgressItem[]
  queue: ProgressItem[]
  message: string | null
  dedupe_key?: string | null
  result?: unknown
  error?: string | null
}

export type ProgressListResponse = {
  active_count: number
  tasks: ProgressSnapshot[]
}

export type Settings = {
  app_db: string
  download_dir: string
  twscrape_db: string
  fetch_limit: number
  download_concurrency: number
  oss_upload_concurrency: number
  request_timeout_seconds: number
  init_full_max_pages_default: number
  artist_delay_min_default: number
  artist_delay_max_default: number
  page_delay_min_default: number
  page_delay_max_default: number
  daily_run_time: string
  next_scheduled_fetch_at: string | null
  storage_mode: string
  oss: {
    configured: boolean
    endpoint_url: string | null
    bucket: string | null
    region: string | null
    prefix: string
    has_access_key_id: boolean
    has_secret_access_key: boolean
  }
  realtime: {
    list_id: string | null
    list_ids: string[]
    default_list_id: string | null
    interval_minutes: number
    lookback_minutes: number
    max_pages: number
    individual_limit: number
  }
}

export type OssUploadLocalRequest = {
  username?: string
  limit: number
  concurrency: number
  dry_run: boolean
  delete_local_after_upload: boolean
  keep_thumbnail_only: boolean
  reupload_uploaded: boolean
}

export type InitFullBulkRequest = {
  usernames: string[]
  page_step: number
  restart: boolean
}

export type InitFullBulkResult = {
  selected: number
  processed: number
  failed_artists: number
  media_done: number
  media_skipped: number
  media_failed: number
  results: Array<Record<string, unknown>>
  errors: Record<string, string>
}

export type RealtimeListRequest = {
  list_id?: string
  lookback_minutes: number
  max_pages: number
  include_videos: boolean
}

export type RealtimeListRangeRequest = {
  list_id?: string
  start_at: string
  end_at: string
  include_videos: boolean
}

export type RealtimeListResult = {
  list_id: string
  lists?: Record<string, { discovered: number; error: string | null }>
  list_failed?: number
  since_at: string
  lookback_minutes: number
  until_at?: string | null
  discovered: number
  new_or_retry: number
  skipped_existing: number
  matched_artists: number
  media_done: number
  media_skipped: number
  media_failed: number
  bot_pushed: number
  bot_push_failed: number
  individual_artists: number
  individual_failed: number
  pending_selected: number
  pending_done: number
  pending_skipped: number
  pending_failed: number
  errors: Record<string, string>
}

export type RealtimeFollowingRequest = {
  lookback_minutes: number
  max_pages: number
  include_videos: boolean
}

export type RealtimeFollowingResult = {
  source: string
  since_at: string
  lookback_minutes: number
  discovered: number
  new_or_retry: number
  skipped_existing: number
  matched_artists: number
  media_done: number
  media_skipped: number
  media_failed: number
  pending_selected: number
  pending_done: number
  pending_skipped: number
  pending_failed: number
}

export type OssUploadLocalResult = {
  selected: number
  uploaded: number
  skipped: number
  failed: number
  deleted_local: number
  planned_keys: string[]
  errors: Record<string, string>
}

export type DeleteArtistResult = {
  username: string
  media_rows: number
  deleted_local: number
  missing_local: number
  deleted_oss: number
  deleted_db: boolean
  errors: Record<string, string>
  list_removal: {
    attempted: boolean
    success: boolean
    pending_retry: boolean
    list_id: string | null
    user_id: string
    error: string | null
  }
}

type TaskAccepted = {
  accepted: true
  task_id: string
  duplicate: boolean
}

class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers)
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  if (!['GET', 'HEAD', 'OPTIONS'].includes((init?.method || 'GET').toUpperCase()) && webAuth.csrf_token) {
    headers.set('X-CSRF-Token', webAuth.csrf_token)
  }
  const response = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: 'include',
    headers,
  })
  if (!response.ok) {
    if (response.status === 401 && path !== '/api/auth/login' && path !== '/api/auth/password') clearWebSession()
    const body = await response.text()
    let message = ''
    try {
      const parsed = JSON.parse(body)
      if (parsed && typeof parsed.detail === 'string') message = parsed.detail
      else if (parsed?.detail) message = JSON.stringify(parsed.detail)
    } catch {
      const contentType = response.headers.get('content-type') || ''
      const isHtml = contentType.includes('text/html') || /^\s*<(?:!doctype|html)/i.test(body)
      if (!isHtml) message = body
    }
    if (!message && [502, 503, 504].includes(response.status)) {
      message = `网关暂时无法连接后端（${response.status}），请到任务页面确认任务状态`
    }
    throw new ApiError(message || `${response.status} ${response.statusText}`, response.status)
  }
  return response.json() as Promise<T>
}

export type WebSession = {
  id: string
  user_agent: string
  client_ip: string
  created_at: string
  expires_at: string
  current: boolean
}

export const authApi = {
  status: () => request<AuthStatus>('/api/auth/status').then(applyAuthStatus),
  login: (password: string) => request<AuthStatus>('/api/auth/login', {
    method: 'POST', body: JSON.stringify({ password }),
  }).then(applyAuthStatus),
  logout: () => request('/api/auth/logout', { method: 'POST' }).then(clearWebSession),
  sessions: () => request<WebSession[]>('/api/auth/sessions'),
  revoke: (id: string) => request(`/api/auth/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  revokeAll: () => request('/api/auth/sessions', { method: 'DELETE' }).then(clearWebSession),
  password: (current_password: string, new_password: string) => request('/api/auth/password', {
    method: 'POST', body: JSON.stringify({ current_password, new_password }),
  }).then(clearWebSession),
}

const sleep = (milliseconds: number) => new Promise((resolve) => window.setTimeout(resolve, milliseconds))

async function waitForTask<T>(taskId: string): Promise<T> {
  while (true) {
    try {
      const task = await request<ProgressSnapshot>(`/api/progress/${encodeURIComponent(taskId)}`)
      if (task.active) {
        await sleep(1000)
        continue
      }
      if (task.phase === 'failed' || task.phase === 'interrupted') {
        throw new Error(task.error || task.message || `任务${task.phase}`)
      }
      return task.result as T
    } catch (error) {
      if (error instanceof ApiError && [502, 503, 504].includes(error.status)) {
        await sleep(1500)
        continue
      }
      throw error
    }
  }
}

async function taskRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const accepted = await request<TaskAccepted>(path, init)
  return waitForTask<T>(accepted.task_id)
}

export const api = {
  dashboard: () => request<Dashboard>('/api/dashboard'),
  setupStatus: () => request<SetupStatus>('/api/setup/status'),
  artists: (query: ArtistPageQuery = {}) => {
    const params = new URLSearchParams()
    if (query.search) params.set('search', query.search)
    if (query.init_status) params.set('init_status', query.init_status)
    if (query.sort_by) params.set('sort_by', query.sort_by)
    if (query.sort_dir) params.set('sort_dir', query.sort_dir)
    if (query.page) params.set('page', String(query.page))
    if (query.page_size) params.set('page_size', String(query.page_size))
    const suffix = params.toString()
    return request<ArtistPage>(`/api/artists${suffix ? `?${suffix}` : ''}`)
  },
  artist: (username: string) => request<Artist>(`/api/artists/${encodeURIComponent(username)}`),
  artistHealth: (username: string) => request(`/api/artists/${encodeURIComponent(username)}/health`),
  artistUsernames: (username: string) =>
    request<UsernameHistory[]>(`/api/artists/${encodeURIComponent(username)}/usernames`),
  addArtist: (username: string) => request<Artist>('/api/artists', { method: 'POST', body: JSON.stringify({ username }) }),
  deleteArtist: (username: string, payload: { confirm_username: string; delete_local?: boolean; delete_oss?: boolean }) =>
    taskRequest<DeleteArtistResult>(`/api/artists/${encodeURIComponent(username)}`, {
      method: 'DELETE',
      body: JSON.stringify(payload),
    }),
  enableArtist: (username: string) => request<Artist>(`/api/artists/${encodeURIComponent(username)}/enable`, { method: 'POST' }),
  disableArtist: (username: string) => request<Artist>(`/api/artists/${encodeURIComponent(username)}/disable`, { method: 'POST' }),
  setArtistRealtimeSource: (username: string, source: 'list' | 'individual') =>
    request<Artist>(`/api/artists/${encodeURIComponent(username)}/realtime-source`, {
      method: 'POST',
      body: JSON.stringify({ source }),
    }),
  fetchArtist: (username: string, limit?: number) =>
    taskRequest(`/api/artists/${encodeURIComponent(username)}/fetch-latest`, {
      method: 'POST',
      body: JSON.stringify({ username, limit }),
    }),
  initArtist: (username: string, maxPages: number, options?: { restart?: boolean }) =>
    taskRequest(`/api/artists/${encodeURIComponent(username)}/init-full`, {
      method: 'POST',
      body: JSON.stringify({ username, max_pages: maxPages, restart: options?.restart || false }),
    }),
  initArtistsBulk: (payload: InitFullBulkRequest) =>
    taskRequest<InitFullBulkResult>('/api/actions/init-full-bulk', { method: 'POST', body: JSON.stringify(payload) }),
  candidates: (status = 'new') =>
    request<CandidatesResponse>(`/api/candidates?status=${encodeURIComponent(status)}`),
  importFollowing: (sourceUsername: string, limit = -1) =>
    taskRequest<ImportFollowingResult>('/api/candidates/import', {
      method: 'POST',
      body: JSON.stringify({ source_username: sourceUsername, limit }),
    }),
  realtimeLists: () => request<{ list_ids: string[]; default_list_id: string | null }>('/api/realtime/lists'),
  submitCandidatesToList: (userIds: string[], listId: string) =>
    taskRequest<{
      list_id: string
      submitted: number
      request_ok: number
      pending_confirmation: number
      warnings: Record<string, string>
    }>('/api/candidates/submit-list', {
      method: 'POST',
      body: JSON.stringify({ user_ids: userIds, list_id: listId }),
    }),
  confirmCandidatesInList: (userIds: string[], listId: string) =>
    taskRequest<{ confirmed: number; adopted: number }>('/api/candidates/confirm-list', {
      method: 'POST',
      body: JSON.stringify({ user_ids: userIds, list_id: listId }),
    }),
  reconcileCandidatesWithList: () =>
    taskRequest<{
      list_id: string
      list_count: number
      reported_count: number
      pages: number
      candidates_checked: number
      matched: number
      adopted: number
      remaining: number
      scanned_at: string
      lists: Record<string, { error: string | null }>
    }>('/api/candidates/reconcile-list', {
      method: 'POST',
      body: JSON.stringify({}),
    }),
  reconcileCurrentCandidates: () =>
    taskRequest<{
      targets: number
      matched: number
      adopted: number
      remaining: number
      pages: number
      members_scanned: number
      reported_count: number
      full_scan: boolean
      lists: Record<string, { error: string | null }>
    }>('/api/candidates/reconcile-current', {
      method: 'POST',
      body: JSON.stringify({}),
    }),
  adoptCandidatesAsIndividual: (userIds: string[]) =>
    taskRequest<{ adopted: number; individual: number }>('/api/candidates/adopt-individual', {
      method: 'POST',
      body: JSON.stringify({ user_ids: userIds }),
    }),
  ignoreCandidates: (userIds: string[]) =>
    taskRequest<{ ignored: number }>('/api/candidates/ignore', {
      method: 'POST',
      body: JSON.stringify({ user_ids: userIds }),
    }),
  restoreCandidates: (userIds: string[]) =>
    taskRequest<{ restored: number }>('/api/candidates/restore', {
      method: 'POST',
      body: JSON.stringify({ user_ids: userIds }),
    }),
  fetchWatchlist: () => taskRequest('/api/actions/fetch-watchlist', { method: 'POST', body: JSON.stringify({}) }),
  fetchRealtimeList: (payload: RealtimeListRequest) =>
    taskRequest<RealtimeListResult>('/api/actions/realtime-list', { method: 'POST', body: JSON.stringify(payload) }),
  fetchRealtimeListRange: (payload: RealtimeListRangeRequest) =>
    taskRequest<RealtimeListResult>('/api/actions/realtime-list-range', { method: 'POST', body: JSON.stringify(payload) }),
  fetchRealtimeFollowing: (payload: RealtimeFollowingRequest) =>
    taskRequest<RealtimeFollowingResult>('/api/actions/realtime-following', { method: 'POST', body: JSON.stringify(payload) }),
  retryFailed: () => taskRequest('/api/actions/retry-failed', { method: 'POST', body: JSON.stringify({}) }),
  retryMissing: () => taskRequest('/api/actions/retry-missing', { method: 'POST', body: JSON.stringify({}) }),
  progress: () => request<ProgressSnapshot>('/api/progress/current'),
  progressAll: () => request<ProgressListResponse>('/api/progress'),
  accounts: () => request<Account[]>('/api/accounts'),
  addAccount: (payload: { username: string; auth_token: string; ct0: string; proxy?: string; note?: string }) =>
    request<Account>('/api/accounts/cookie', { method: 'POST', body: JSON.stringify(payload) }),
  importAccounts: (path: string) => request('/api/accounts/import', { method: 'POST', body: JSON.stringify({ path }) }),
  enableAccount: (username: string) => request<Account>(`/api/accounts/${encodeURIComponent(username)}/enable`, { method: 'POST' }),
  disableAccount: (username: string) => request<Account>(`/api/accounts/${encodeURIComponent(username)}/disable`, { method: 'POST' }),
  deleteAccount: (username: string) => request(`/api/accounts/${encodeURIComponent(username)}`, { method: 'DELETE' }),
  syncAccounts: () => taskRequest('/api/accounts/sync-twscrape', { method: 'POST' }),
  rateLimits: () => request<RateLimitsResponse>('/api/rate-limits'),
  runs: () => request<Run[]>('/api/runs'),
  media: (query: URLSearchParams) => request<MediaItem[]>(`/api/media?${query.toString()}`),
  mediaTweets: (query: URLSearchParams) => request<GalleryPage>(`/api/media/tweets?${query.toString()}`),
  failedMedia: () => request<MediaItem[]>('/api/media/failed'),
  missingMedia: () => request<MediaItem[]>('/api/media/missing'),
  settings: () => request<Settings>('/api/settings'),
  uploadLocalToOss: (payload: OssUploadLocalRequest) =>
    taskRequest<OssUploadLocalResult>('/api/oss/upload-local', { method: 'POST', body: JSON.stringify(payload) }),
}

export function mediaUrl(item: MediaItem): string | null {
  return item.preview_url ? `${API_BASE}${item.preview_url}` : null
}

export function ossMediaUrl(item: MediaItem): string | null {
  return item.oss_preview_url ? `${API_BASE}${item.oss_preview_url}` : null
}

export function thumbnailUrl(item: MediaItem): string | null {
  return item.thumbnail_url ? `${API_BASE}${item.thumbnail_url}` : null
}
