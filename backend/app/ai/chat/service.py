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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.chat.context import MAX_HISTORY_MESSAGES, PastMessage, build_messages
from app.ai.chat.schemas import ChatResponse
from app.ai.prompts.system import PROMPT_VERSION
from app.ai.providers.base import ChatMessage, ChatResult, LLMError, LLMProvider, StreamDone, TextDelta
from app.ai.tools.base import Approval, ToolContext
from app.ai.tools.registry import execute_tool, tool_label, tool_specs
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import request_id_var
from app.db.session import SessionLocal
from app.modules.actions import service as actions
from app.modules.conversations import service as conversations
from app.modules.conversations.models import Conversation, Message
from app.modules.conversations.schemas import ConversationRead, MessageRead

logger = logging.getLogger(__name__)

# Cap on reply length (and therefore on the cost of one reply). Reasoning models spend part of
# this budget on hidden "thinking" tokens, so it is set well above a typical visible answer.
MAX_OUTPUT_TOKENS = 4096
# Model calls that may request tools in one turn. Stops a confused model from looping forever
# (and spending tokens) while allowing "look up, then answer" or "log two expenses".
MAX_TOOL_ROUNDS = 4
COST_QUANTUM = Decimal("0.00000001")  # matches messages.cost_usd NUMERIC(12, 8)


class AssistantUnavailableError(AppError):
    """Temporary: rate limited, timed out or provider down. The client may retry."""

    status_code = 503
    code = "assistant_unavailable"


class AssistantFailedError(AppError):
    """Not fixable by retrying (bad configuration, out of credit, unusable reply)."""

    status_code = 502
    code = "assistant_failed"


def _to_money(cost_usd: float | None) -> Decimal | None:
    # Via str: Decimal(0.1) carries float noise, Decimal("0.1") does not. Quantised to the
    # column's 8 decimal places so the API returns the same string before and after storage.
    return None if cost_usd is None else Decimal(str(cost_usd)).quantize(COST_QUANTUM)


def to_client_error(exc: LLMError) -> AppError:
    # The provider already logged the details; the client gets a generic message.
    if exc.retryable:
        return AssistantUnavailableError("The assistant is busy right now. Please try again.")
    return AssistantFailedError("The assistant could not answer. Please try again later.")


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
        history = await conversations.list_messages(db, user_id, conversation_id, last=MAX_HISTORY_MESSAGES)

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


# ------------------------------------------------------------------ agent loop


@dataclass(frozen=True)
class AgentDelta:
    text: str


@dataclass(frozen=True)
class AgentToolStart:
    call_id: str
    tool: str
    label: str


@dataclass(frozen=True)
class AgentToolResult:
    call_id: str
    entry: dict[str, Any]


@dataclass(frozen=True)
class AgentFinished:
    reply: conversations.AssistantReply


AgentEvent = AgentDelta | AgentToolStart | AgentToolResult | AgentFinished


@dataclass
class AgentState:
    """What the loop has produced so far. Kept outside the loop so an interrupted turn
    (Stop, provider error) can still store the text shown and the actions already taken."""

    rounds: list[list[str]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    # Sensitive actions proposed this turn; stored as pending actions together with the turn.
    approvals: list[Approval] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    costs: list[float] = field(default_factory=list)
    latency_ms: float = 0.0

    def text(self) -> str:
        return "\n\n".join(t for t in ("".join(r).strip() for r in self.rounds) if t)

    def add_usage(self, result: ChatResult) -> None:
        self.input_tokens += result.usage.input_tokens
        self.output_tokens += result.usage.output_tokens
        self.latency_ms += result.latency_ms
        if result.usage.cost_usd is not None:
            self.costs.append(result.usage.cost_usd)


async def run_agent(provider: LLMProvider, turn: PreparedTurn, state: AgentState) -> AsyncIterator[AgentEvent]:
    """Raises LLMError (provider) or AppError (empty reply, too many steps)."""
    ctx = ToolContext(user_id=turn.user_id, today=turn.today, default_currency=get_settings().default_currency)
    specs = tool_specs()
    messages = list(turn.messages)
    result: ChatResult | None = None

    for round_no in range(1, MAX_TOOL_ROUNDS + 2):
        state.rounds.append([])
        result = None
        async for event in provider.stream(messages, tools=specs, max_output_tokens=MAX_OUTPUT_TOKENS):
            if isinstance(event, TextDelta):
                if not state.rounds[-1] and state.text():
                    yield AgentDelta("\n\n")  # separate this round's text from the previous round's
                state.rounds[-1].append(event.text)
                yield AgentDelta(event.text)
            elif isinstance(event, StreamDone):
                result = event.result
        if result is None:
            raise AssistantUnavailableError("The reply ended unexpectedly. Please try again.")
        state.add_usage(result)
        if not result.tool_calls:
            break
        if round_no > MAX_TOOL_ROUNDS:
            raise AssistantFailedError("The assistant needed too many steps. Please try a simpler request.")

        # The model's request goes into the history, followed by one result per call, so the
        # next call sees exactly what it asked for and what happened.
        messages.append(
            ChatMessage(role="assistant", content="".join(state.rounds[-1]) or None, tool_calls=result.tool_calls)
        )
        for call in result.tool_calls:
            yield AgentToolStart(call.id, call.name, tool_label(call.name))
            outcome = await execute_tool(call, ctx)
            entry = outcome.trace_entry(call.name)
            state.trace.append(entry)
            if outcome.approval:
                state.approvals.append(outcome.approval)
            yield AgentToolResult(call.id, entry)
            messages.append(ChatMessage(role="tool", content=json.dumps(outcome.data), tool_call_id=call.id))

    assert result is not None
    content = state.text()
    if not content:
        if not state.trace:
            # e.g. a reasoning model that used its whole token budget on thinking. Storing an empty
            # reply would also poison the history sent on later turns.
            logger.warning("chat_empty_reply", extra={"model": result.model, "finish_reason": result.finish_reason})
            raise AssistantFailedError("The assistant returned an empty reply. Please try again.")
        content = "Done. The details are shown above."
    yield AgentFinished(
        conversations.AssistantReply(
            content=content,
            model=result.model,
            prompt_version=PROMPT_VERSION,
            input_tokens=state.input_tokens,
            output_tokens=state.output_tokens,
            cost_usd=_to_money(sum(state.costs)) if state.costs else None,
            latency_ms=round(state.latency_ms),
            finish_reason=result.finish_reason,
            tool_trace=state.trace or None,
        )
    )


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


async def _save_interrupted(turn: PreparedTurn, state: AgentState, model: str, finish_reason: str) -> None:
    """Keep an interrupted turn when it already did or showed something: the text the user saw,
    and above all any actions that were carried out (an expense logged must not vanish)."""
    content = state.text() or "The reply was interrupted. Completed actions are shown above."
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
        async for event in run_agent(provider, turn, state):
            if isinstance(event, AgentFinished):
                reply = event.reply
    except (LLMError, AppError) as exc:
        if state.trace:
            await _save_interrupted(turn, state, provider.default_model, "error")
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
    try:
        async for event in run_agent(provider, turn, state):
            if isinstance(event, AgentDelta):
                yield sse("delta", {"text": event.text})
            elif isinstance(event, AgentToolStart):
                yield sse("tool_start", {"call_id": event.call_id, "tool": event.tool, "label": event.label})
            elif isinstance(event, AgentToolResult):
                yield sse("tool_result", {"call_id": event.call_id, **event.entry})
            else:
                reply = event.reply
    except (LLMError, AppError) as exc:
        if state.trace:
            _run_in_background(_save_interrupted(turn, state, provider.default_model, "error"))
        yield _sse_error(to_client_error(exc) if isinstance(exc, LLMError) else exc)
        return
    except (asyncio.CancelledError, GeneratorExit):
        # Client disconnected. No awaiting here: the request is being torn down, so the save
        # runs as its own task. (CancelledError comes from the server cancelling the request;
        # GeneratorExit from the generator being closed.)
        if state.text() or state.trace:
            _run_in_background(_save_interrupted(turn, state, provider.default_model, "cancelled"))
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
