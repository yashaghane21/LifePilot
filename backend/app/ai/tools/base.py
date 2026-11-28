import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import BaseModel

from app.ai.providers.base import ToolSpec


@dataclass(frozen=True)
class ToolContext:
    """Who is acting and when. Comes from the authenticated request, never from the model:
    no tool argument can choose whose data is touched."""

    user_id: uuid.UUID
    today: date
    default_currency: str


@dataclass(frozen=True)
class ToolOutcome:
    ok: bool
    # Sent back to the model as the tool result: facts only, JSON-serialisable.
    data: dict[str, Any]
    # Shown to the user as a card.
    title: str
    fields: list[tuple[str, str]] = field(default_factory=list)
    record_ref: str | None = None

    @classmethod
    def failed(cls, title: str, error: str) -> "ToolOutcome":
        return cls(ok=False, data={"ok": False, "error": error}, title=title, fields=[("Problem", error)])

    def trace_entry(self, tool: str) -> dict[str, Any]:
        """What is stored on the message and rendered as a card (no internal ids beyond record_ref)."""
        return {
            "tool": tool,
            "ok": self.ok,
            "title": self.title,
            "fields": [{"label": label, "value": value} for label, value in self.fields],
            "record_ref": self.record_ref,
        }


@dataclass(frozen=True)
class Tool:
    name: str
    # Written for the model: when to use the tool and, as importantly, when not to.
    description: str
    args_model: type[BaseModel]
    run: Callable[[Any, ToolContext], Awaitable[ToolOutcome]]
    # Label for progress messages, e.g. "Saving expense".
    label: str
    # Sensitive tools (deleting, sending) need the user's approval before they run (Phase 3.5b).
    sensitive: bool = False

    def spec(self) -> ToolSpec:
        return ToolSpec(name=self.name, description=self.description, parameters=_clean_schema(self.args_model.model_json_schema()))


def _clean_schema(node: Any) -> Any:
    """Drop Pydantic's auto-generated `title` keys: they cost tokens and tell the model nothing."""
    if isinstance(node, dict):
        return {k: _clean_schema(v) for k, v in node.items() if k != "title"}
    if isinstance(node, list):
        return [_clean_schema(v) for v in node]
    return node
