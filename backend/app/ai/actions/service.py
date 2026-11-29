"""The user's decision on a proposed action. No model is involved from here on: the stored,
validated arguments are executed by code, verified, and the outcome is written to the chat."""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime

from app.ai.tools.base import ToolContext
from app.ai.tools.registry import run_approved
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.modules.actions import service as actions
from app.modules.actions.models import PendingAction
from app.modules.conversations import service as conversations
from app.modules.conversations.models import Message


@dataclass(frozen=True)
class Decision:
    action: PendingAction
    # The assistant message reporting the outcome, appended to the conversation.
    message: Message


async def decide_action(user_id: uuid.UUID, action_id: uuid.UUID, *, approve: bool, today: date) -> Decision:
    now = datetime.now(UTC)
    # 1. Claim it atomically: from here on, nobody else can approve or reject it.
    async with SessionLocal() as db:
        await actions.decide(db, user_id, action_id, approve=approve, now=now)

    # 2. Run it (approve only), outside any transaction: the tool opens its own sessions.
    outcome = None
    if approve:
        async with SessionLocal() as db:
            action = await actions.get_action(db, user_id, action_id)
        ctx = ToolContext(user_id=user_id, today=today, default_currency=get_settings().default_currency)
        outcome = await run_approved(action.tool, action.arguments, ctx)

    # 3. Record the result, update the approval card, and report it in the chat. One commit.
    async with SessionLocal() as db:
        action = await actions.get_action(db, user_id, action_id)
        entry = None
        if outcome is not None:
            entry = outcome.trace_entry(action.tool)
            await actions.finish(db, action, ok=outcome.ok, result=entry)
            content = "Done. I checked that the change was saved." if outcome.ok else (
                f"That didn't work: {outcome.data.get('error', 'unknown error')} Nothing else was changed."
            )
        else:
            content = "Cancelled. Nothing was changed."
        await conversations.set_action_status(db, user_id, action.message_id, str(action.id), action.status)
        message = await conversations.append_assistant_message(
            db, user_id, action.conversation_id, content, tool_trace=[entry] if entry else None
        )
        await db.commit()
        await db.refresh(action)
    return Decision(action=action, message=message)
