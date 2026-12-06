"""Pending-action state machine:

    pending ──approve──► approved ──► done | failed
       └──────reject──► rejected

The pending → approved step is one atomic UPDATE, so a double click, two tabs or a replayed
request can run an action at most once.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.modules.actions.models import PendingAction

APPROVAL_TTL = timedelta(minutes=15)


class ActionNotFoundError(AppError):
    status_code = 404
    code = "action_not_found"

    def __init__(self) -> None:
        super().__init__("Action not found")


class ActionExpiredError(AppError):
    status_code = 409
    code = "action_expired"

    def __init__(self) -> None:
        super().__init__("This request expired. Ask the assistant again if you still want it done.")


class ActionAlreadyDecidedError(AppError):
    status_code = 409
    code = "action_already_decided"

    def __init__(self, status: str) -> None:
        super().__init__(f"This action was already {status}.")


async def create_pending_action(
    db: AsyncSession,
    *,
    action_id: uuid.UUID,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    message_id: uuid.UUID,
    tool: str,
    arguments: dict[str, Any],
    summary: str,
    now: datetime,
) -> PendingAction:
    action = PendingAction(
        id=action_id,
        user_id=user_id,
        conversation_id=conversation_id,
        message_id=message_id,
        tool=tool,
        arguments=arguments,
        summary=summary,
        expires_at=now + APPROVAL_TTL,
    )
    # No flush: the caller's commit inserts every pending action of a turn in one batch.
    db.add(action)
    return action


async def get_action(db: AsyncSession, user_id: uuid.UUID, action_id: uuid.UUID) -> PendingAction:
    action = await db.scalar(
        select(PendingAction).where(PendingAction.id == action_id, PendingAction.user_id == user_id)
    )
    if action is None:
        raise ActionNotFoundError()
    return action


async def decide(
    db: AsyncSession, user_id: uuid.UUID, action_id: uuid.UUID, *, approve: bool, now: datetime
) -> PendingAction:
    """Move a pending action to approved or rejected, atomically. Commits.

    Raises ActionNotFoundError (not yours / no such action), ActionExpiredError, or
    ActionAlreadyDecidedError (someone, e.g. another tab, decided first).
    """
    claimed = await db.scalar(
        update(PendingAction)
        .where(
            PendingAction.id == action_id,
            PendingAction.user_id == user_id,
            PendingAction.status == "pending",
            PendingAction.expires_at > now,
        )
        .values(status="approved" if approve else "rejected", decided_at=now)
        .returning(PendingAction)
    )
    if claimed is not None:
        await db.commit()
        return claimed
    # Work out why nothing was claimed, to give a precise error.
    await db.rollback()
    action = await get_action(db, user_id, action_id)
    if action.status != "pending":
        raise ActionAlreadyDecidedError(action.status)
    raise ActionExpiredError()


async def finish(db: AsyncSession, action: PendingAction, *, ok: bool, result: dict[str, Any]) -> PendingAction:
    action.status = "done" if ok else "failed"
    action.result = result
    return action
