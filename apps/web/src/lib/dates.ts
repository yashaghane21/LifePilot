// Calendar-date helpers on "YYYY-MM-DD" strings. Dates have no time zone, so the arithmetic is
// done in UTC and a date can never shift by a day.
import type { IsoDate } from '../api/types'

export const DAY_MS = 86_400_000

/** A calendar date as midnight UTC, so formatting in UTC never shifts it by a day. */
export function toUtc(date: IsoDate): Date {
  return new Date(`${date}T00:00:00Z`)
}

function iso(date: Date): IsoDate {
  return date.toISOString().slice(0, 10)
}

/** Today in the viewer's own time zone (in India, 1 AM is already the next day). */
export function todayIso(now: Date = new Date()): IsoDate {
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60_000)
  return local.toISOString().slice(0, 10)
}

/** Monday of the week containing `date`. */
export function weekStart(date: IsoDate): IsoDate {
  const d = toUtc(date)
  const sinceMonday = (d.getUTCDay() + 6) % 7
  return iso(new Date(d.getTime() - sinceMonday * DAY_MS))
}

/** "2026-11-14" → "2026-11" */
export function monthOf(date: IsoDate): string {
  return date.slice(0, 7)
}

/** "2026-11" → { from: "2026-11-01", to: "2026-11-30" } */
export function monthRange(month: string): { from: IsoDate; to: IsoDate } {
  const first = toUtc(`${month}-01`)
  const last = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 0))
  return { from: iso(first), to: iso(last) }
}

/** ("2026-11", -1) → "2026-10" */
export function shiftMonth(month: string, delta: number): string {
  const first = toUtc(`${month}-01`)
  return iso(new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + delta, 1))).slice(0, 7)
}
