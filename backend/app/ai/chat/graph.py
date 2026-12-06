"""The agent as a LangGraph state graph (AGENT_ENGINE=langgraph).

    START ─► model ──(asked for tools?)──► tools ─┐
               ▲  └──────────(no)──────► finish ─► END
               └──────────────────────────────────┘

Same building blocks as the hand-built loop (app/ai/chat/agent.py); LangGraph does the
orchestration: which step runs next, the state passed between steps, and streaming events out
of the steps. Approvals as interrupt() with a Postgres checkpointer come next (Phase 3.6b).
"""

from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.ai.chat.agent import (
    AgentEvent,
    AgentFinished,
    AgentInput,
    AgentState,
    check_round_limit,
    final_reply,
    model_round,
    run_tool_calls,
)
from app.ai.providers.base import ChatMessage, ChatResult, LLMProvider, ToolSpec
from app.ai.tools.base import ToolContext
from app.ai.tools.registry import tool_specs


class GraphState(TypedDict):
    """What flows between the steps. Each step returns the keys it changes."""

    messages: list[ChatMessage]
    # The latest model reply; the router reads its tool calls.
    result: ChatResult | None
    round: int


@dataclass(frozen=True)
class AgentDeps:
    """Per-turn dependencies, passed as LangGraph's run context (not part of the state)."""

    provider: LLMProvider
    tools: ToolContext
    specs: tuple[ToolSpec, ...]
    # Shared with the caller, so an interrupted turn keeps what was shown and done.
    state: AgentState


async def call_model(state: GraphState, runtime: Runtime[AgentDeps]) -> dict[str, object]:
    deps = runtime.context
    result: ChatResult | None = None
    async with aclosing(model_round(deps.provider, state["messages"], deps.specs, deps.state)) as round_events:
        async for item in round_events:
            if isinstance(item, ChatResult):
                result = item
            else:
                runtime.stream_writer(item)
    assert result is not None
    round_no = state["round"] + 1
    check_round_limit(result, round_no)
    return {"result": result, "round": round_no}


def route_after_model(state: GraphState) -> Literal["tools", "finish"]:
    result = state["result"]
    return "tools" if result is not None and result.tool_calls else "finish"


async def call_tools(state: GraphState, runtime: Runtime[AgentDeps]) -> dict[str, object]:
    deps = runtime.context
    assert state["result"] is not None
    messages = list(state["messages"])
    async for event in run_tool_calls(state["result"], messages, deps.tools, deps.state):
        runtime.stream_writer(event)
    return {"messages": messages}


async def finish(state: GraphState, runtime: Runtime[AgentDeps]) -> dict[str, object]:
    assert state["result"] is not None
    runtime.stream_writer(AgentFinished(final_reply(runtime.context.state, state["result"])))
    return {}


def _build() -> object:
    builder = StateGraph(GraphState, context_schema=AgentDeps)
    builder.add_node("model", call_model)
    builder.add_node("tools", call_tools)
    builder.add_node("finish", finish)
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", route_after_model, ["tools", "finish"])
    builder.add_edge("tools", "model")
    builder.add_edge("finish", END)
    return builder.compile()


# Compiled once: the graph's shape never changes; per-turn data travels in the state and context.
AGENT_GRAPH = _build()


async def run_agent_graph(provider: LLMProvider, turn: AgentInput, state: AgentState) -> AsyncIterator[AgentEvent]:
    deps = AgentDeps(
        provider=provider,
        tools=ToolContext.for_user(turn.user_id, turn.today),
        specs=tool_specs(),
        state=state,
    )
    initial: GraphState = {"messages": list(turn.messages), "result": None, "round": 0}
    # stream_mode="custom": only the events the steps write, i.e. exactly the hand-built loop's events.
    stream = AGENT_GRAPH.astream(initial, context=deps, stream_mode="custom")  # type: ignore[attr-defined]
    # Closing the stream cancels the running step (e.g. the model call) instead of letting it finish.
    async with aclosing(stream) as events:
        async for event in events:
            yield event
