export function formatDate(value: string | null | undefined): string {
  if (!value) return '未记录'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  }).format(date)
}

export function duration(started: string, finished: string | null): string {
  if (!finished) return '运行中'
  const ms = new Date(finished).getTime() - new Date(started).getTime()
  if (!Number.isFinite(ms) || ms < 0) return '-'
  const seconds = Math.round(ms / 1000)
  return seconds < 60 ? `${seconds}s` : `${Math.round(seconds / 60)}m`
}
