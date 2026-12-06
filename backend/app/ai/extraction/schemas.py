import datetime as dt
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.core.types import DecimalStr

ExtractText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ExtractExpensesRequest(BaseModel):
    text: ExtractText


class ExpenseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Null when the message didn't give one: see `missing`.
    amount: DecimalStr | None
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


class ExtractExpensesResponse(BaseModel):
    """Extraction only: nothing is saved."""

    expenses: list[ExpenseOut]
    model: str
    prompt_version: str
    attempts: int
    input_tokens: int
    output_tokens: int
    cost_usd: DecimalStr | None
    latency_ms: int
