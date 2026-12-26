/**
 * Unit tests for the colour / abbreviation lookup helpers in src/lib/colors.ts.
 */

import { describe, it, expect } from 'vitest'
import {
  BOOK_COLORS,
  SPORT_ABBR,
  SPORT_COLORS,
  getBookColor,
  getSportAbbr,
  getSportColor,
} from '../../src/lib/colors'

describe('getBookColor', () => {
  it('matches known bookmakers regardless of case and spacing', () => {
    expect(getBookColor('TAB').abbr).toBe('TB')
    expect(getBookColor('  SportsBet ').bg).toBe(BOOK_COLORS.sportsbet.bg)
    expect(getBookColor('Points Bet').abbr).toBe('Pb')
  })

  it('falls back to a neutral dark badge with the first two letters', () => {
    const c = getBookColor('NewBook')
    expect(c.bg).toBe('#333')
    expect(c.text).toBe('#fff')
    expect(c.abbr).toBe('NE')
  })
})

describe('getSportColor', () => {
  it('returns the mapped colour for a known sport', () => {
    expect(getSportColor('aussierules_afl')).toBe(SPORT_COLORS.aussierules_afl)
    expect(getSportColor('rugbyleague_nrl')).toBe('#D64545')
  })

  it('falls back to the neutral colour for unknown sports', () => {
    expect(getSportColor('table_tennis_wtt')).toBe('#8F9AAE')
  })
})

describe('getSportAbbr', () => {
  it('returns the mapped abbreviation for known sports', () => {
    expect(getSportAbbr('aussierules_afl')).toBe('AFL')
    expect(getSportAbbr('americanfootball_nfl')).toBe(SPORT_ABBR.americanfootball_nfl)
  })

  it('derives a short abbreviation from the last key segment', () => {
    expect(getSportAbbr('icehockey_ahl')).toBe('AHL')
    expect(getSportAbbr('something_longname')).toBe('LON')
  })
})
