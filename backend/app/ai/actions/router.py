import uuid
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from app.ai.actions.service import decide_action
from app.modules.auth.dependencies import CurrentUser
from app.modules.conversations.schemas import MessageRead

router = APIRouter(prefix="/actions", tags=["actions"])


class ActionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tool: str
    summary: str
    # pending | approved | rejected | done | failed
    status: str
    expires_at: datetime
    decided_at: datetime | None
    result: dict[str, Any] | None


class DecisionResponse(BaseModel):
    action: ActionRead
    # The assistant message reporting the outcome, to append to the chat.
    message: MessageRead


async def _decide(user_id: uuid.UUID, action_id: uuid.UUID, approve: bool) -> DecisionResponse:
    decision = await decide_action(user_id, action_id, approve=approve, today=date.today())
    return DecisionResponse(
        action=ActionRead.model_validate(decision.action), message=MessageRead.model_validate(decision.message)
    )


@router.post("/{action_id}/approve", response_model=DecisionResponse)
async def approve_action(action_id: uuid.UUID, user: CurrentUser) -> DecisionResponse:
    """Run a proposed action exactly as it was shown. Runs at most once, only for its owner,
    only before it expires; the result is verified and added to the conversation."""
    return await _decide(user.id, action_id, approve=True)


@router.post("/{action_id}/reject", response_model=DecisionResponse)
async def reject_action(action_id: uuid.UUID, user: CurrentUser) -> DecisionResponse:
    """Cancel a proposed action. Nothing is changed."""
    return await _decide(user.id, action_id, approve=False)
