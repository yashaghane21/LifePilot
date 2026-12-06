"""One chat turn: load history → build context → run the agent loop → store the turn.

The agent loop: call the model with the tools; if it asks for tools, run them (validated,
verified), give it the results, and call it again, until it answers in text.

Two ways to run a turn:
- run_chat_turn: wait for the whole reply, return it (POST /chat).
- stream_chat_turn: send the reply as it is generated, as Server-Sent Events (POST /chat/stream).
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.chat.agent import (
    AgentDelta,
    AgentFinished,
    AgentInput,
    AgentState,
    AgentToolResult,
    AgentToolStart,
    run_agent,
)
from app.ai.chat.context import MAX_HISTORY_MESSAGES, PastMessage, build_messages
from app.ai.chat.schemas import ChatResponse
from app.ai.errors import (
    to_client_error,
)
from app.ai.prompts.system import PROMPT_VERSION
from app.ai.providers.base import (
    ChatMessage,
    LLMError,
    LLMProvider,
)
from app.ai.tools.base import Approval
from app.core.errors import AppError
from app.core.logging import request_id_var
from app.db.session import SessionLocal
from app.modules.actions import service as actions
from app.modules.conversations import service as conversations
from app.modules.conversations.models import Conversation, Message
from app.modules.conversations.schemas import ConversationRead, MessageRead

logger = logging.getLogger(__name__)



@dataclass(frozen=True)
class ChatTurn:
    conversation: Conversation
    user_message: Message
    assistant_message: Message


@dataclass(frozen=True)
class PreparedTurn:
    """Everything needed to call the model, gathered before any tokens are spent."""

    user_id: uuid.UUID
    text: str
    # None: this turn starts a new conversation.
    conversation_id: uuid.UUID | None
    # The id the conversation has, or will have once this turn is stored.
    target_id: uuid.UUID
    title: str
    messages: list[ChatMessage]
    today: date

    def agent_input(self) -> AgentInput:
        return AgentInput(user_id=self.user_id, today=self.today, messages=self.messages)


async def prepare_turn(
    db: AsyncSession, *, user_id: uuid.UUID, conversation_id: uuid.UUID | None, text: str, today: date
) -> PreparedTurn:
    history: list[Message] = []
    if conversation_id is None:
        target_id, title = uuid.uuid7(), conversations.title_from_message(text)
    else:
        # Raises 404 for a missing conversation or someone else's, before any tokens are spent.
        conversation = await conversations.get_conversation(db, user_id, conversation_id)
        target_id, title = conversation.id, conversation.title
        history = await conversations.list_messages(
            db, user_id, conversation_id, last=MAX_HISTORY_MESSAGES, owner_checked=True
        )

    # End the read transaction so its pooled connection is returned while we wait on the model.
    # An LLM call takes seconds; holding a connection that long would exhaust a small pool
    # (ours has 5) with only a handful of concurrent chats.
    await db.commit()

    messages = build_messages(
        [PastMessage(role=m.role, content=m.content) for m in history],  # type: ignore[arg-type]
        text,
        today=today,
    )
    return PreparedTurn(user_id, text, conversation_id, target_id, title, messages, today)


# --------------------------------------------------------------------- storage


async def _store(
    db: AsyncSession, turn: PreparedTurn, reply: conversations.AssistantReply, approvals: list[Approval]
) -> ChatTurn:
    conversation, user_message, assistant_message = await conversations.record_turn(
        db, turn.user_id, turn.conversation_id, turn.text, reply, new_conversation_id=turn.target_id
    )
    if approvals:
        # Linked to the message whose card shows them. Only a stored turn can create pending
        # actions, so every approval card the user sees has a row behind it.
        now = datetime.now(UTC)
        for approval in approvals:
            await actions.create_pending_action(
                db,
                action_id=approval.action_id,
                user_id=turn.user_id,
                conversation_id=conversation.id,
                message_id=assistant_message.id,
                tool=approval.tool,
                arguments=approval.arguments,
                summary=approval.summary,
                now=now,
            )
        await db.commit()
    logger.info(
        "chat_turn",
        extra={
            "conversation_id": str(conversation.id),
            "new_conversation": turn.conversation_id is None,
            "history_messages": len(turn.messages) - 2,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "finish_reason": reply.finish_reason,
            "tools_used": len(reply.tool_trace or []),
        },
    )
    return ChatTurn(conversation, user_message, assistant_message)


async def _store_in_new_session(
    turn: PreparedTurn, reply: conversations.AssistantReply, approvals: list[Approval]
) -> ChatTurn:
    async with SessionLocal() as db:
        return await _store(db, turn, reply, approvals)


async def _save_interrupted(
    turn: PreparedTurn, state: AgentState, model: str, finish_reason: str, *, shown_text: str
) -> None:
    """Keep an interrupted turn when it already did or showed something: the text the user saw,
    and above all any actions that were carried out (an expense logged must not vanish)."""
    content = shown_text.strip() or "The reply was interrupted. Completed actions are shown above."
    reply = conversations.AssistantReply(
        content=content,
        model=model,
        prompt_version=PROMPT_VERSION,
        # Providers report usage only at the end of a stream, so it is unknown here.
        input_tokens=None,
        output_tokens=None,
        cost_usd=None,
        latency_ms=None,
        finish_reason=finish_reason,
        tool_trace=state.trace or None,
    )
    try:
        await _store_in_new_session(turn, reply, state.approvals)
    except Exception:
        # e.g. the conversation was deleted meanwhile. Nobody is waiting for this result.
        logger.exception("chat_interrupted_reply_not_saved")


# ---------------------------------------------------------------- whole reply


async def run_chat_turn(db: AsyncSession, provider: LLMProvider, turn: PreparedTurn) -> ChatTurn:
    state = AgentState()
    reply: conversations.AssistantReply | None = None
    try:
        async with aclosing(run_agent(provider, turn.agent_input(), state)) as events:
            async for event in events:
                if isinstance(event, AgentFinished):
                    reply = event.reply
    except (LLMError, AppError) as exc:
        if state.trace:
            await _save_interrupted(turn, state, provider.default_model, "error", shown_text=state.text())
        if isinstance(exc, LLMError):
            raise to_client_error(exc) from exc
        raise
    assert reply is not None
    return await _store(db, turn, reply, state.approvals)


# -------------------------------------------------------------------- streaming

# Saves that must finish even though the request that started them was cancelled. A plain
# asyncio task can be garbage-collected mid-flight unless something holds a reference to it.
_background_saves: set[asyncio.Task[Any]] = set()


def _run_in_background(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    _background_saves.add(task)
    task.add_done_callback(_background_saves.discard)
    return task


async def drain_background_saves() -> None:
    """Wait for in-flight saves (app shutdown, tests)."""
    if _background_saves:
        await asyncio.gather(*_background_saves, return_exceptions=True)


def sse(event: str, data: dict[str, Any]) -> str:
    """One Server-Sent Event. json.dumps escapes newlines, so `data` is always a single line."""
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}\n\n"


def _sse_error(error: AppError) -> str:
    return sse("error", {"code": error.code, "message": error.message, "request_id": request_id_var.get()})


async def stream_chat_turn(provider: LLMProvider, turn: PreparedTurn) -> AsyncIterator[str]:
    """Server-Sent Events for one turn:
    `start`, then any mix of `delta` / `tool_start` / `tool_result`, then `done` or `error`.

    The turn is stored when the reply is complete. An interrupted turn (client disconnect,
    provider error) is stored too if it already showed text or carried out an action.
    """
    yield sse("start", {"conversation_id": str(turn.target_id), "title": turn.title})

    state = AgentState()
    reply: conversations.AssistantReply | None = None
    # The text actually handed to the client. An engine may produce ahead of what was sent
    # (LangGraph runs steps as background tasks), and an interrupted turn keeps only what was shown.
    shown: list[str] = []
    try:
        # aclosing: when the client goes away, the engine and the provider stream are closed at
        # once (no more tokens generated or paid for), not whenever garbage collection runs.
        async with aclosing(run_agent(provider, turn.agent_input(), state)) as events:
            async for event in events:
                if isinstance(event, AgentDelta):
                    shown.append(event.text)
                    yield sse("delta", {"text": event.text})
                elif isinstance(event, AgentToolStart):
                    yield sse("tool_start", {"call_id": event.call_id, "tool": event.tool, "label": event.label})
                elif isinstance(event, AgentToolResult):
                    yield sse("tool_result", {"call_id": event.call_id, **event.entry})
                else:
                    reply = event.reply
    except (LLMError, AppError) as exc:
        if state.trace:
            _run_in_background(
                _save_interrupted(turn, state, provider.default_model, "error", shown_text="".join(shown))
            )
        yield _sse_error(to_client_error(exc) if isinstance(exc, LLMError) else exc)
        return
    except (asyncio.CancelledError, GeneratorExit):
        # Client disconnected. No awaiting here: the request is being torn down, so the save
        # runs as its own task. (CancelledError comes from the server cancelling the request;
        # GeneratorExit from the generator being closed.)
        if "".join(shown).strip() or state.trace:
            _run_in_background(
                _save_interrupted(turn, state, provider.default_model, "cancelled", shown_text="".join(shown))
            )
        raise

    assert reply is not None
    # Shielded: if the client disconnects now, the complete reply is still stored.
    try:
        stored = await asyncio.shield(_run_in_background(_store_in_new_session(turn, reply, state.approvals)))
    except AppError as exc:  # e.g. the conversation was deleted while the model was answering
        yield _sse_error(exc)
        return

    response = ChatResponse(
        conversation=ConversationRead.model_validate(stored.conversation),
        user_message=MessageRead.model_validate(stored.user_message),
        assistant_message=MessageRead.model_validate(stored.assistant_message),
    )
    yield sse("done", response.model_dump(mode="json"))
