// Approving or rejecting an action the assistant proposed (Phase 3.5b).
import { apiFetch } from './http'
import type { StoredMessage } from './types'

export type ActionStatus = 'pending' | 'approved' | 'rejected' | 'done' | 'failed'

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
