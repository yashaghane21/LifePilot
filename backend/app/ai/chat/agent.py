"""The agent: call the model with the tools; if it asks for tools, run them, give it the results,
and call it again, until it answers in text.

Two interchangeable engines produce the same AgentEvents (setting AGENT_ENGINE):
- "handbuilt": a plain loop (run_agent_handbuilt below).
- "langgraph": the same steps as a LangGraph state graph (app/ai/chat/graph.py).
Both are built from the same three blocks, so they differ only in orchestration:
model_round (one streamed model call), run_tool_calls, final_reply.
"""

import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.ai.errors import AssistantFailedError, AssistantUnavailableError
from app.ai.prompts.system import PROMPT_VERSION
from app.ai.providers.base import (
    ChatMessage,
    ChatResult,
    LLMProvider,
    StreamDone,
    TextDelta,
    ToolSpec,
    UsageTotals,
    cost_to_decimal,
)
from app.ai.tools.base import Approval, ToolContext
from app.ai.tools.registry import execute_tool, tool_label, tool_specs
from app.core.config import get_settings
from app.modules.conversations import service as conversations

logger = logging.getLogger(__name__)

# Cap on reply length (and therefore on the cost of one reply). Reasoning models spend part of
# this budget on hidden "thinking" tokens, so it is set well above a typical visible answer.
MAX_OUTPUT_TOKENS = 4096
# Model calls that may request tools in one turn. Stops a confused model from looping forever
# (and spending tokens) while allowing "look up, then answer" or "log two expenses".
MAX_TOOL_ROUNDS = 4


@dataclass(frozen=True)
class AgentInput:
    """What one turn gives the agent."""

    user_id: uuid.UUID
    today: date
    messages: list[ChatMessage]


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
    """What the agent has produced so far. Kept outside the engine so an interrupted turn
    (Stop, provider error) can still store the text shown and the actions already taken."""

    rounds: list[list[str]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    # Sensitive actions proposed this turn; stored as pending actions together with the turn.
    approvals: list[Approval] = field(default_factory=list)
    usage: UsageTotals = field(default_factory=UsageTotals)

    def text(self) -> str:
        return "\n\n".join(t for t in ("".join(r).strip() for r in self.rounds) if t)


# ------------------------------------------------------------------ building blocks


async def model_round(
    provider: LLMProvider, messages: list[ChatMessage], specs: tuple[ToolSpec, ...], state: AgentState
) -> AsyncIterator[AgentDelta | ChatResult]:
    """One streamed model call: yields AgentDelta as text arrives, then the ChatResult."""
    state.rounds.append([])
    result: ChatResult | None = None
    # aclosing: stopping this generator closes the provider stream (and its HTTP request) at once.
    async with aclosing(provider.stream(messages, tools=specs, max_output_tokens=MAX_OUTPUT_TOKENS)) as stream:
        async for event in stream:
            if isinstance(event, TextDelta):
                if not state.rounds[-1] and state.text():
                    yield AgentDelta("\n\n")  # separate this round's text from the previous round's
                state.rounds[-1].append(event.text)
                yield AgentDelta(event.text)
            elif isinstance(event, StreamDone):
                result = event.result
    if result is None:
        raise AssistantUnavailableError("The reply ended unexpectedly. Please try again.")
    state.usage.add(result)
    yield result


def check_round_limit(result: ChatResult, round_no: int) -> None:
    if result.tool_calls and round_no > MAX_TOOL_ROUNDS:
        raise AssistantFailedError("The assistant needed too many steps. Please try a simpler request.")


async def run_tool_calls(
    result: ChatResult, messages: list[ChatMessage], ctx: ToolContext, state: AgentState
) -> AsyncIterator[AgentToolStart | AgentToolResult]:
    """Run the requested tools, appending the request and one result per call to `messages`, so the
    next model call sees exactly what it asked for and what happened."""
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


def final_reply(state: AgentState, result: ChatResult) -> conversations.AssistantReply:
    content = state.text()
    if not content:
        if not state.trace:
            # e.g. a reasoning model that used its whole token budget on thinking. Storing an empty
            # reply would also poison the history sent on later turns.
            logger.warning("chat_empty_reply", extra={"model": result.model, "finish_reason": result.finish_reason})
            raise AssistantFailedError("The assistant returned an empty reply. Please try again.")
        content = "Done. The details are shown above."
    return conversations.AssistantReply(
        content=content,
        model=result.model,
        prompt_version=PROMPT_VERSION,
        input_tokens=state.usage.input_tokens,
        output_tokens=state.usage.output_tokens,
        cost_usd=cost_to_decimal(state.usage.cost_usd),
        latency_ms=round(state.usage.latency_ms),
        finish_reason=result.finish_reason,
        tool_trace=state.trace or None,
    )


# ------------------------------------------------------------------------ engines


async def run_agent_handbuilt(
    provider: LLMProvider, turn: AgentInput, state: AgentState
) -> AsyncIterator[AgentEvent]:
    ctx = ToolContext.for_user(turn.user_id, turn.today)
    specs = tool_specs()
    messages = list(turn.messages)
    round_no = 0
    while True:
        round_no += 1
        result: ChatResult | None = None
        async with aclosing(model_round(provider, messages, specs, state)) as round_events:
            async for item in round_events:
                if isinstance(item, ChatResult):
                    result = item
                else:
                    yield item
        assert result is not None
        check_round_limit(result, round_no)
        if not result.tool_calls:
            break
        async for event in run_tool_calls(result, messages, ctx, state):
            yield event
    yield AgentFinished(final_reply(state, result))


async def run_agent(provider: LLMProvider, turn: AgentInput, state: AgentState) -> AsyncIterator[AgentEvent]:
    """Run one turn with the configured engine. Raises LLMError (provider) or AppError
    (empty reply, too many steps)."""
    if get_settings().agent_engine == "langgraph":
        from app.ai.chat.graph import run_agent_graph  # imported lazily: only needed for this engine

        engine = run_agent_graph(provider, turn, state)
    else:
        engine = run_agent_handbuilt(provider, turn, state)
    async with aclosing(engine) as events:
        async for event in events:
            yield event
