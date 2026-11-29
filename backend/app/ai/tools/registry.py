"""Runs the tool calls a model requests. Every failure becomes a structured result the model can
read and recover from (fix its arguments, or explain the problem): a bad call never crashes the turn."""

import json
import logging
import time
import uuid
from typing import Any

from pydantic import BaseModel, ValidationError

from app.ai.providers.base import ToolCall, ToolSpec
from app.ai.tools.base import Approval, Tool, ToolContext, ToolOutcome
from app.ai.tools.finance import DELETE_EXPENSE, FIND_EXPENSES, LOG_EXPENSE
from app.core.errors import AppError

logger = logging.getLogger(__name__)

TOOLS: dict[str, Tool] = {tool.name: tool for tool in (LOG_EXPENSE, FIND_EXPENSES, DELETE_EXPENSE)}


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
    try:
        raw = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return ToolOutcome.failed(tool.label, "The arguments were not valid JSON.")
    try:
        args = tool.args_model.model_validate(raw)
    except ValidationError as exc:
        return ToolOutcome.failed(tool.label, f"Invalid arguments: {_problems(exc)}")

    if tool.sensitive:
        # Never run here. Describe the action, freeze its arguments, and wait for the user.
        return await _propose(tool, args, ctx)
    return await _run(tool, args, ctx)


async def _run(tool: Tool, args: BaseModel, ctx: ToolContext) -> ToolOutcome:
    try:
        return await tool.run(args, ctx)
    except ValidationError as exc:  # a business model (e.g. ExpenseCreate) rejected the values
        return ToolOutcome.failed(tool.label, f"Invalid values: {_problems(exc)}")
    except AppError as exc:  # a business rule, e.g. "date is in the future"
        return ToolOutcome.failed(tool.label, exc.message)


async def _propose(tool: Tool, args: BaseModel, ctx: ToolContext) -> ToolOutcome:
    assert tool.preview is not None
    try:
        request = await tool.preview(args, ctx)
    except AppError as exc:  # e.g. the expense doesn't exist or isn't the user's
        return ToolOutcome.failed(tool.label, exc.message)
    approval = Approval(
        action_id=uuid.uuid7(),
        tool=tool.name,
        arguments=args.model_dump(mode="json"),
        summary=request.summary,
        confirm_label=request.confirm_label,
        fields=request.fields,
    )
    return ToolOutcome(
        ok=True,
        data={
            "ok": True,
            "status": "awaiting_approval",
            "summary": request.summary,
            "note": "Nothing has been done yet. The user must approve this in the app. Do not say it is done.",
        },
        title="Needs your approval",
        fields=request.fields,
        approval=approval,
    )


async def run_approved(tool_name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """Run an action the user approved, with the arguments frozen at proposal time.
    Never raises: any failure becomes a failed outcome the user is shown."""
    started = time.perf_counter()
    tool = TOOLS.get(tool_name)
    if tool is None or not tool.sensitive:
        outcome = ToolOutcome.failed("Not allowed", "This action can't be run from an approval.")
    else:
        try:
            args = tool.args_model.model_validate(arguments)  # re-validated: stored data is not trusted blindly
        except ValidationError as exc:
            outcome = ToolOutcome.failed(tool.label, f"Invalid arguments: {_problems(exc)}")
        else:
            outcome = await _run(tool, args, ctx)
    logger.info(
        "approved_action",
        extra={"tool": tool_name, "ok": outcome.ok, "duration_ms": round((time.perf_counter() - started) * 1000)},
    )
    return outcome
