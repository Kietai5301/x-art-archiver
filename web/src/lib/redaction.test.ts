import { describe, expect, it } from 'vitest'
import { redactSecretPreview } from './redaction'

describe('redactSecretPreview', () => {
  it('does not return full token values', () => {
    expect(redactSecretPreview('abcdefghijklmnopqrstuvwxyz')).toBe('abcd...wxyz')
    expect(redactSecretPreview('short')).toBe('***')
    expect(redactSecretPreview('')).toBe('')
  })
})
