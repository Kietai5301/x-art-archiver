import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './client'

describe('candidate import', () => {
  afterEach(() => vi.restoreAllMocks())

  it('always imports the fixed owner instead of a managed scraping account', async () => {
    const result = { total: 0, imported: 0, refreshed: 0, skipped_existing: 0, skipped_decided: 0 }
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response(JSON.stringify({ task_id: 'import-task' })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ active: false, phase: 'completed', result })))

    expect(await api.importFollowing('example_artist')).toEqual(result)
    expect(fetchMock.mock.calls[0]![0]).toBe('/api/candidates/import')
    const request = fetchMock.mock.calls[0]![1]!
    expect(request.method).toBe('POST')
    expect(JSON.parse(request.body as string)).toEqual({ source_username: 'example_artist', limit: -1 })
    expect(fetchMock.mock.calls[1]![0]).toBe('/api/progress/import-task')
  })
})
