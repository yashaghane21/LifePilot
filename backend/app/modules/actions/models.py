import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

STATUSES = ("pending", "approved", "rejected", "done", "failed")


class PendingAction(Base):
    """A sensitive action the assistant proposed. It runs only after the user approves it, and
    then exactly as stored here: the arguments are frozen at proposal time."""

    __tablename__ = "pending_actions"
    __table_args__ = (CheckConstraint(f"status IN {STATUSES}", name="status_valid"),)
    __mapper_args__ = {"eager_defaults": True}

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    # The assistant message whose card shows this action.
    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    tool: Mapped[str] = mapped_column(String(64))
    # Validated arguments, frozen at proposal time.
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # What the user was shown and approved, built from the database by code (not by the model).
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    # The verified outcome after running (the card shown for it).
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<PendingAction id={self.id} tool={self.tool} status={self.status}>"
