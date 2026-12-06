// Approving or rejecting an action the assistant proposed.
import { apiFetch } from './http'
import type { ApprovalStatus, StoredMessage } from './types'

/** What the server stores; `expired` exists only in the web app. */
export type ActionStatus = Exclude<ApprovalStatus, 'expired'>

export interface ActionDecision {
  action: { id: string; tool: string; summary: string; status: ActionStatus; expires_at: string }
  /** The assistant message reporting the outcome, to append to the chat. */
  message: StoredMessage
}

const decide = (id: string, verb: 'approve' | 'reject'): Promise<ActionDecision> =>
  apiFetch(`/actions/${encodeURIComponent(id)}/${verb}`, { method: 'POST' })

export const actionsApi = {
  approve: (id: string) => decide(id, 'approve'),
  reject: (id: string) => decide(id, 'reject'),
}
