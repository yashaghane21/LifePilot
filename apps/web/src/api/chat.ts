// Backend calls for the assistant: conversations and streamed replies.
import { apiFetch, authorizedFetch } from './http'
import { readSse } from './sse'
import type { ChatRequest, ChatResponse, ConversationDetail, ConversationSummary, ToolTraceEntry } from './types'

/** Events of POST /chat/stream: start, then deltas and tool events, then done or error. */
export type ChatStreamEvent =
  | { type: 'start'; conversation_id: string; title: string }
  | { type: 'delta'; text: string }
  | { type: 'tool_start'; call_id: string; tool: string; label: string }
  | ({ type: 'tool_result'; call_id: string } & ToolTraceEntry)
  | ({ type: 'done' } & ChatResponse)
  | { type: 'error'; code: string; message: string; request_id: string | null }

export const chatApi = {
  listConversations: (): Promise<ConversationSummary[]> => apiFetch('/conversations'),

  getConversation: (id: string): Promise<ConversationDetail> =>
    apiFetch(`/conversations/${encodeURIComponent(id)}`),

  deleteConversation: (id: string): Promise<void> =>
    apiFetch(`/conversations/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  /**
   * Stream a reply. Errors before the stream starts (validation, 404, 401) throw ApiError;
   * errors after it starts arrive as an `error` event. Abort `signal` to stop the reply.
   */
  async *stream(request: ChatRequest, signal: AbortSignal): AsyncGenerator<ChatStreamEvent> {
    const response = await authorizedFetch('/chat/stream', { method: 'POST', body: JSON.stringify(request), signal })
    if (!response.body) throw new Error('Streaming is not supported by this browser')
    for await (const message of readSse(response.body)) {
      yield { type: message.event, ...JSON.parse(message.data) } as ChatStreamEvent
    }
  },
}
