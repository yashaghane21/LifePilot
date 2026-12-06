import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.core.types import DecimalStr


class ConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    created_at: datetime
    updated_at: datetime


class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime
    # Assistant messages only (null for user messages). Shown in the assistant's trace panel.
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # A fixed-point decimal string, like all money in the API.
    cost_usd: DecimalStr | None = None
    latency_ms: int | None = None
    finish_reason: str | None = None
    # Actions taken for this reply: [{tool, ok, title, fields: [{label, value}], record_ref}].
    tool_trace: list[dict[str, Any]] | None = None


class ConversationDetail(ConversationRead):
    messages: list[MessageRead]
