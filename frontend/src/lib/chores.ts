import type { TFunction } from 'i18next'
import i18n from '../i18n/i18n'
import { localeFor } from '../i18n/languages'
import { renderableZone } from './timezones'
import type { AssignmentType, Chore, RepeatPeriod } from './types'

// Option values in display order. The human labels live in the translation
// files under options.repeat.* / options.assignment.*, so callers render them
// with t(`options.repeat.${value}`) for the select, or repeatLabel() below for
// the full schedule as displayed in a list or on Home.
export const repeatOptions: readonly RepeatPeriod[] = [
  'manual',
  'daily',
  'weekly',
  'monthly',
  'yearly',
]

export const assignmentOptions: readonly AssignmentType[] = [
  'manual',
  'alphabetical',
  'random',
  'least_done',
]

// Weekday translation-key suffixes in the order the backend numbers them, so the
// INDEX is the stored value: 0 = Monday .. 6 = Sunday (Python's date.weekday(), and
// the order the Monday-first Calendar renders). Deliberately not derived from JS
// Date.getDay(), which starts at Sunday. Labels live under options.weekday.* (full,
// for accessible names) and options.weekdayShort.* (abbreviated, for display).
//
// This lives here rather than beside WeekdayPicker because eslint's
// react-refresh/only-export-components rule covers src/components/** and its
// allowConstantExport escape hatch does not whitelist array expressions.
export const weekdayKeys = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'] as const

export type WeekdayKey = (typeof weekdayKeys)[number]

// Mirrors the backend's core.chores.MAX_INTERVAL. Bounding it here too keeps the round trip
// out of the way: lib/validationError.ts does now render a pydantic 422 readably, but
// "Repeat every: Must be 365 or less" arriving after a failed save is still worse than the
// field refusing the value in the first place. The form's `max` attribute is what actually
// stops a submit; the clamp on the way out is belt and braces for a value arriving some
// other way.
export const MAX_REPEAT_INTERVAL = 365

// A chore's schedule as one localised string: "Weekly", "Weekly (Tue, Fri)",
// "Every 2 days", "Every 2 weeks (Tue)". Takes `t` rather than reading the i18n
// singleton (the same shape as relativeDueLabel in lib/home.ts), so it uses the
// caller's render-time translator and re-renders on a language change.
export function repeatLabel(
  t: TFunction,
  chore: Pick<Chore, 'repeats' | 'repeat_interval' | 'weekdays'>,
): string {
  // An unscheduled chore never recurs, so neither the interval nor the weekdays apply. Returning
  // here also narrows `repeats` to the four periods the keys below exist for.
  if (chore.repeats === 'manual') return t('options.repeat.manual')

  const interval = Math.max(1, Math.trunc(chore.repeat_interval) || 1)
  const schedule = t(`options.repeatEvery.${chore.repeats}`, { count: interval })
  if (chore.repeats !== 'weekly') return schedule

  // Sorted Monday-first and range-checked: the picker reports days in click order, and
  // a hand-edited row could hold anything.
  const days = (chore.weekdays ?? [])
    .filter((day) => Number.isInteger(day) && day >= 0 && day < weekdayKeys.length)
    .sort((a, b) => a - b)
    .map((day) => t(`options.weekdayShort.${weekdayKeys[day]}`))
  if (days.length === 0) return schedule

  // Joined with a plain ", ": Intl.ListFormat cannot produce a comma list in Italian at
  // any style ('unit' still injects " e ", 'narrow' drops the separators entirely).
  return t('options.repeatOnDays', { schedule, days: days.join(', ') })
}

// Today's date as a "YYYY-MM-DD" string, in `timeZone` when given and the viewer's own zone
// otherwise. Assembled from parts rather than sliced off an ISO string, which would be UTC
// and so wrong for half of every day.
//
// The household's zone is what callers should pass: `start_date` is a calendar date the
// backend interprets in that zone, so prefilling a chore form with the viewer's "today" dates
// it a day out for anyone away from home - and that prefill can trigger a 409 when the
// recomputed slot lands on an occurrence the chore has already completed.
export function todayISO(timeZone?: string): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: renderableZone(timeZone),
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date())
  const part = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((p) => p.type === type)?.value ?? ''
  return `${part('year')}-${part('month')}-${part('day')}`
}

// How many years either side of the household's today a start date may be set. Mirrors
// MAX_START_DATE_YEARS in backend/app/core/chores.py, which refuses anything outside with a
// 400: every overdue walk and "skip all" costs one step or one row per missed slot, so a
// start date far in the past is a huge backlog the moment the chore exists.
export const MAX_START_DATE_YEARS = 1

// The first and last start date a chore may be given, inclusive, as "YYYY-MM-DD", around
// `today` (the household's, from `todayISO`). Plain string arithmetic on the calendar date,
// never a `Date`, which would bring the viewer's zone back in. 29 Feb clamps to 28 Feb, as
// the backend's `start_date_window` does.
export function startDateWindow(today: string): { first: string; last: string } {
  const [year, month, day] = today.split('-').map(Number)
  const shifted = (years: number) => {
    const y = year + years
    // Day 0 of the next month is the last day of this one. `setUTCFullYear` rather than
    // `Date.UTC`, which reads years 0 to 99 as 1900 to 1999.
    const probe = new Date(0)
    probe.setUTCFullYear(y, month, 0)
    const lastDay = probe.getUTCDate()
    const pad = (n: number, width: number) => String(n).padStart(width, '0')
    return `${pad(y, 4)}-${pad(month, 2)}-${pad(Math.min(day, lastDay), 2)}`
  }
  return { first: shifted(-MAX_START_DATE_YEARS), last: shifted(MAX_START_DATE_YEARS) }
}

// Local (timezone-safe) formatting of an ISO date-only string like "2026-07-16",
// in the active language's locale (en -> en-GB, it -> it-IT).
export function formatDate(iso: string): string {
  const [year, month, day] = iso.split('-').map(Number)
  if (!year || !month || !day) return iso
  return new Date(year, month - 1, day).toLocaleDateString(localeFor(i18n.language), {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  })
}

// Formatting of a full ISO timestamp like "2026-07-16T14:30:00Z" as date + time
// in the active language's locale. Used by the History view, where several chores can be
// completed on the same day.
//
// `timeZone` is the IANA zone to render in; pass the row's household zone so "16 Jul, 14:30"
// is the time the household saw, and so it agrees with the server-computed `days_late`
// beside it. Omitted, it falls back to the viewer's own zone.
export function formatDateTime(iso: string, timeZone?: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(localeFor(i18n.language), {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    timeZone: renderableZone(timeZone),
  })
}
