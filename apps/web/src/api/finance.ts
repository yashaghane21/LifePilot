// Real backend calls for money (Phase 5 groundwork).
import { apiFetch } from './http'
import type { IsoDate, SpendingSummary } from './types'

export const financeApi = {
  /** Totals, categories and transactions between two dates (inclusive), summed by the database. */
  summary: (from: IsoDate, to: IsoDate): Promise<SpendingSummary> =>
    apiFetch(`/finance/summary?${new URLSearchParams({ from, to })}`),
}
