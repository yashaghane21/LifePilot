// Sample data matching the approved UI mockup. Replaced by real API calls phase by phase.
import type { DashboardSummary } from './types'

export const mockDashboard: DashboardSummary = {
  date: '2026-11-14',
  week: {
    spent: '3480.00',
    top_categories: [
      { category: 'Food', amount: '1850.00' },
      { category: 'Transport', amount: '920.00' },
    ],
    dsa_solved: 9,
    dsa_goal: 14,
    gym_sessions: 3,
    gym_goal: 4,
    last_gym: { occurred_on: '2026-11-13', title: 'Push day' },
  },
  last_weight: { kg: '72.4', recorded_on: '2026-11-11', change_30d_kg: '-0.6' },
  recent_activity: [
    { id: 'a1', occurred_at: '2026-11-14T13:05:00+05:30', title: 'Spent ₹250 on food at Cafe Madras', domain: 'finance', source: 'chat', record_ref: 'expense #1042' },
    { id: 'a2', occurred_at: '2026-11-14T11:20:00+05:30', title: 'Got a haircut', domain: 'personal', source: 'chat', record_ref: 'activity #318' },
    { id: 'a3', occurred_at: '2026-11-14T09:40:00+05:30', title: 'Solved 2 DSA problems · Sliding window', domain: 'study', source: 'chat', record_ref: 'study log #77' },
    { id: 'a4', occurred_at: '2026-11-13T19:10:00+05:30', title: 'Gym · Push day, 55 min', domain: 'fitness', source: 'chat', record_ref: 'workout #64' },
    { id: 'a5', occurred_at: '2026-11-13T16:30:00+05:30', title: 'Lent ₹500 to Rutu', domain: 'finance', source: 'manual', record_ref: 'borrowing #12' },
  ],
  tasks: [
    { id: 't1', title: 'Solve 2 DSA problems', done: true },
    { id: 't2', title: 'Revise LLD: Parking lot design', done: false },
    { id: 't3', title: 'Leg day at the gym', done: false },
    { id: 't4', title: 'Pay electricity bill', done: false },
  ],
  budgets: [
    { category: 'Food', spent: '4860.00', limit: '6000.00' },
    { category: 'Shopping', spent: '3990.00', limit: '3500.00' },
    { category: 'Transport', spent: '2140.00', limit: '3000.00' },
  ],
}
