/**
 * Unit tests for the display formatters in src/lib/format.ts.
 */

import { describe, it, expect, vi, afterEach } from 'vitest'
import { fmtEdge, fmtPrice, fmtPoint, fmtTime, timeAgo } from '../../src/lib/format'

describe('fmtEdge', () => {
  it('adds a plus sign to positive edges and keeps one decimal', () => {
    expect(fmtEdge(12.64)).toBe('+12.6%')
    expect(fmtEdge(0.05)).toBe('+0.1%')
  })

  it('keeps the minus sign on negative edges', () => {
    expect(fmtEdge(-3.2)).toBe('-3.2%')
  })

  it('treats zero as non-negative', () => {
    expect(fmtEdge(0)).toBe('+0.0%')
  })

  it('renders a dash for null/undefined instead of NaN', () => {
    expect(fmtEdge(null)).toBe('–')
    expect(fmtEdge(undefined as unknown as number)).toBe('–')
  })
})

describe('fmtPrice', () => {
  it('always shows two decimals', () => {
    expect(fmtPrice(1.9)).toBe('1.90')
    expect(fmtPrice(2)).toBe('2.00')
    expect(fmtPrice(11.125)).toBe('11.13')
  })
})

describe('fmtPoint', () => {
  it('signs positive handicaps and keeps negatives', () => {
    expect(fmtPoint(4.5)).toBe('+4.5')
    expect(fmtPoint(-4.5)).toBe('-4.5')
    expect(fmtPoint(0)).toBe('0.0')
  })

  it('renders a dash for null', () => {
    expect(fmtPoint(null)).toBe('–')
  })
})

describe('fmtTime', () => {
  it('formats an ISO timestamp as a 12-hour clock time', () => {
    const out = fmtTime('2026-12-27T09:05:00Z')
    expect(out).toMatch(/\d{1,2}:\d{2}\s?(am|pm)/i)
  })

  it('returns a dash for an invalid timestamp', () => {
    expect(fmtTime('not-a-date')).toBe('–')
  })
})

describe('timeAgo', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('returns seconds, minutes, hours and days buckets', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-26T12:00:00Z'))
    expect(timeAgo('2026-12-26T11:59:30Z')).toBe('30s ago')
    expect(timeAgo('2026-12-26T11:45:00Z')).toBe('15m ago')
    expect(timeAgo('2026-12-26T09:00:00Z')).toBe('3h ago')
    expect(timeAgo('2026-12-24T12:00:00Z')).toBe('2d ago')
  })

  it('returns a dash for unparseable input', () => {
    expect(timeAgo('not-a-date')).toBe('–')
  })
})
