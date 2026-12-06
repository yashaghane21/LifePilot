import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import BaseModel

from app.ai.providers.base import ToolSpec
from app.core.config import get_settings


@dataclass(frozen=True)
class ToolContext:
    """Who is acting and when. Comes from the authenticated request, never from the model:
    no tool argument can choose whose data is touched."""

    user_id: uuid.UUID
    today: date
    default_currency: str

    @classmethod
    def for_user(cls, user_id: uuid.UUID, today: date) -> "ToolContext":
        # The one place that decides the user's defaults (a per-user setting later).
        return cls(user_id=user_id, today=today, default_currency=get_settings().default_currency)


@dataclass(frozen=True)
class ApprovalRequest:
    """What a sensitive tool's preview returns: a description of the action, built from the
    database, for the user to approve. Nothing has been changed yet."""

    summary: str
    confirm_label: str
    fields: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Approval:
    """A proposed sensitive action, frozen at proposal time. Stored as a pending action when the
    turn is saved; it runs only from the approval endpoint, with exactly these arguments."""

    action_id: uuid.UUID
    tool: str
    arguments: dict[str, Any]
    summary: str
    confirm_label: str


@dataclass(frozen=True)
class ToolOutcome:
    ok: bool
    # Sent back to the model as the tool result: facts only, JSON-serialisable.
    data: dict[str, Any]
    # Shown to the user as a card.
    title: str
    fields: list[tuple[str, str]] = field(default_factory=list)
    record_ref: str | None = None
    # Set when a sensitive tool was proposed instead of run.
    approval: Approval | None = None

    @classmethod
    def failed(cls, title: str, error: str) -> "ToolOutcome":
        return cls(ok=False, data={"ok": False, "error": error}, title=title, fields=[("Problem", error)])

    def trace_entry(self, tool: str) -> dict[str, Any]:
        """What is stored on the message and rendered as a card (no internal ids beyond record_ref)."""
        entry: dict[str, Any] = {
            "kind": "result",
            "tool": tool,
            "ok": self.ok,
            "title": self.title,
            "fields": [{"label": label, "value": value} for label, value in self.fields],
            "record_ref": self.record_ref,
        }
        if self.approval:
            entry |= {
                "kind": "approval",
                "action_id": str(self.approval.action_id),
                "summary": self.approval.summary,
                "confirm_label": self.approval.confirm_label,
                # pending → approved/rejected → done/failed; updated when the user decides.
                "status": "pending",
            }
        return entry


@dataclass(frozen=True)
class Tool:
    name: str
    # Written for the model: when to use the tool and, as importantly, when not to.
    description: str
    args_model: type[BaseModel]
    # Does the work. For a sensitive tool this runs only after the user approves.
    run: Callable[[Any, ToolContext], Awaitable[ToolOutcome]]
    # Label for progress messages, e.g. "Saving expense".
    label: str
    # Sensitive tools (deleting, sending money, emailing) need the user's approval first.
    sensitive: bool = False
    # Sensitive tools only: checks the action is possible and describes it, changing nothing.
    preview: Callable[[Any, ToolContext], Awaitable[ApprovalRequest]] | None = None

    def __post_init__(self) -> None:
        if self.sensitive and self.preview is None:
            raise ValueError(f"sensitive tool {self.name!r} needs a preview")

    def spec(self) -> ToolSpec:
        return ToolSpec(name=self.name, description=self.description, parameters=_clean_schema(self.args_model.model_json_schema()))


def _clean_schema(node: Any) -> Any:
    """Drop Pydantic's auto-generated `title` keys: they cost tokens and tell the model nothing."""
    if isinstance(node, dict):
        return {k: _clean_schema(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_clean_schema(v) for v in node]
    return node
