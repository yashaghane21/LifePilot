import datetime as dt
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, StringConstraints, field_serializer

ExtractText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ExtractExpensesRequest(BaseModel):
    text: ExtractText


class ExpenseOut(BaseModel):
    # Null when the message didn't give one: see `missing`.
    amount: Decimal | None
    currency: str
    # True when the message didn't state it and the app's default was used.
    currency_assumed: bool
    category: str
    merchant: str | None
    description: str | None
    date: dt.date
    date_assumed: bool
    # Required fields the message didn't contain. The UI must ask the user for these.
    missing: list[str]

    @field_serializer("amount")
    def _money(self, value: Decimal | None) -> str | None:
        return None if value is None else format(value, "f")


class ExtractExpensesResponse(BaseModel):
    """Extraction only: nothing is saved. Saving arrives with the finance module (Phase 5)."""

    expenses: list[ExpenseOut]
    model: str
    prompt_version: str
    attempts: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None
    latency_ms: int

    @field_serializer("cost_usd")
    def _cost(self, value: Decimal | None) -> str | None:
        return None if value is None else format(value, "f")
