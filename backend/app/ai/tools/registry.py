"""Runs the tool calls a model requests. Every failure becomes a structured result the model can
read and recover from (fix its arguments, or explain the problem): a bad call never crashes the turn."""

import json
import logging
import time

from pydantic import ValidationError

from app.ai.providers.base import ToolCall, ToolSpec
from app.ai.tools.base import Tool, ToolContext, ToolOutcome
from app.ai.tools.finance import FIND_EXPENSES, LOG_EXPENSE
from app.core.errors import AppError

logger = logging.getLogger(__name__)

TOOLS: dict[str, Tool] = {tool.name: tool for tool in (LOG_EXPENSE, FIND_EXPENSES)}


def tool_specs() -> list[ToolSpec]:
    return [tool.spec() for tool in TOOLS.values()]


def tool_label(name: str) -> str:
    tool = TOOLS.get(name)
    return tool.label if tool else name


def _problems(exc: ValidationError) -> str:
    # Field paths and messages only, never the submitted values.
    return "; ".join(f"{'.'.join(str(p) for p in err['loc']) or 'arguments'}: {err['msg']}" for err in exc.errors()[:5])


async def execute_tool(call: ToolCall, ctx: ToolContext) -> ToolOutcome:
    started = time.perf_counter()
    outcome = await _execute(call, ctx)
    # Metrics only: arguments and results can contain personal data.
    logger.info(
        "tool_call",
        extra={"tool": call.name, "ok": outcome.ok, "duration_ms": round((time.perf_counter() - started) * 1000)},
    )
    return outcome


async def _execute(call: ToolCall, ctx: ToolContext) -> ToolOutcome:
    tool = TOOLS.get(call.name)
    if tool is None:
        return ToolOutcome.failed("Unknown action", f"There is no tool named {call.name!r}.")
    if tool.sensitive:
        # Guard rail until approvals exist (3.5b): a sensitive tool never runs unattended.
        return ToolOutcome.failed(tool.label, "This action needs the user's approval, which is not available yet.")

    try:
        raw = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return ToolOutcome.failed(tool.label, "The arguments were not valid JSON.")
    try:
        args = tool.args_model.model_validate(raw)
    except ValidationError as exc:
        return ToolOutcome.failed(tool.label, f"Invalid arguments: {_problems(exc)}")

    try:
        return await tool.run(args, ctx)
    except ValidationError as exc:  # a business model (e.g. ExpenseCreate) rejected the values
        return ToolOutcome.failed(tool.label, f"Invalid values: {_problems(exc)}")
    except AppError as exc:  # a business rule, e.g. "date is in the future"
        return ToolOutcome.failed(tool.label, exc.message)
