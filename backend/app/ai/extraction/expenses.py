"""Expense extraction: free text → validated expenses.

Three layers, each with one job:
1. EXPENSE_SCHEMA constrains what the model may produce (structured output).
2. ExtractedExpense validates what it actually produced; nothing reaches the app unchecked.
3. apply_defaults fills gaps (date, currency) in code, and records that it did.
If validation fails, the error is sent back to the model once for a corrected answer (repair).
"""

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, ValidationInfo, field_validator

from app.ai.prompts.extraction import EXPENSE_PROMPT_VERSION, expense_extraction_prompt
from app.ai.providers.base import ChatMessage, LLMProvider, ResponseSchema
from app.modules.finance.categories import CATEGORIES, Category

logger = logging.getLogger(__name__)


MAX_EXPENSES = 20
MAX_REPAIRS = 1
# Room for hidden reasoning tokens plus a JSON list; a cut-off reply is invalid JSON anyway.
MAX_OUTPUT_TOKENS = 2048
OLDEST_ALLOWED = timedelta(days=5 * 365)

# The contract given to the model. Written by hand rather than generated from the Pydantic
# model: strict structured output needs every property listed in `required` (nullable via
# ["string", "null"]) and `additionalProperties: false`, which generated schemas don't do.
EXPENSE_SCHEMA = ResponseSchema(
    name="expenses",
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["expenses"],
        "properties": {
            "expenses": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["amount", "currency", "category", "merchant", "description", "date"],
                    "properties": {
                        "amount": {"type": ["string", "null"], "description": 'Plain decimal, e.g. "250" or "99.50"'},
                        "currency": {"type": ["string", "null"], "description": "ISO 4217 code, null if not stated"},
                        "category": {"type": "string", "enum": list(CATEGORIES)},
                        "merchant": {"type": ["string", "null"]},
                        "description": {"type": ["string", "null"]},
                        "date": {"type": ["string", "null"], "description": "YYYY-MM-DD, null if not stated"},
                    },
                },
            }
        },
    },
)

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]


class ExtractedExpense(BaseModel):
    """One expense as the model reported it, after validation. Unstated fields stay None."""

    model_config = ConfigDict(extra="forbid")

    amount: Decimal | None
    currency: str | None
    category: Category
    merchant: ShortText | None
    description: ShortText | None
    # dt.date, not date: a field named `date` would shadow the type in this class body.
    date: dt.date | None

    @field_validator("amount", mode="before")
    @classmethod
    def _amount(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError('must be a string such as "250.00"')
        cleaned = value.replace(",", "").strip()
        if not re.fullmatch(r"\d{1,9}(\.\d{1,2})?", cleaned):
            raise ValueError('must be a plain decimal such as "250" or "99.50"')
        amount = Decimal(cleaned)
        if amount <= 0:
            raise ValueError("must be greater than 0")
        return amount.quantize(Decimal("0.01"))

    @field_validator("currency", mode="before")
    @classmethod
    def _currency(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{3}", value.strip()):
            raise ValueError("must be a 3-letter ISO 4217 code such as INR, or null")
        return value.strip().upper()

    @field_validator("merchant", "description", mode="after")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("date", mode="after")
    @classmethod
    def _plausible_date(cls, value: date | None, info: ValidationInfo) -> date | None:
        today: date | None = (info.context or {}).get("today")
        if value is None or today is None:
            return value
        if value > today:
            raise ValueError(f"is in the future (today is {today.isoformat()}); expenses must have happened")
        if value < today - OLDEST_ALLOWED:
            raise ValueError("is more than 5 years ago")
        return value


class ExpensePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expenses: list[ExtractedExpense] = Field(max_length=MAX_EXPENSES)


class InvalidModelOutput(Exception):
    """The reply wasn't valid JSON for the schema. `reason` is safe to show the model."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ExtractionFailedError(Exception):
    """Still invalid after the repair attempt."""


_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def parse_expense_reply(content: str | None, *, today: date) -> list[ExtractedExpense]:
    text = (content or "").strip()
    if not text:
        raise InvalidModelOutput("the reply was empty")
    # Some models wrap JSON in a Markdown code fence even when asked for JSON only.
    if match := _FENCE.match(text):
        text = match.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidModelOutput(f"not valid JSON ({exc.msg} at line {exc.lineno}, column {exc.colno})") from exc
    if not isinstance(data, dict):
        # A clear instruction helps the repair attempt more than a type error naming our classes.
        raise InvalidModelOutput('the reply must be a JSON object of the form {"expenses": [...]}')
    try:
        return ExpensePayload.model_validate(data, context={"today": today}).expenses
    except ValidationError as exc:
        # Field paths and messages only, never the input values.
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'reply'}: {err['msg']}" for err in exc.errors()[:5]
        )
        raise InvalidModelOutput(problems) from exc


@dataclass(frozen=True)
class ExpenseExtraction:
    expenses: list[ExtractedExpense]
    model: str
    prompt_version: str
    # Model calls made: 1 = valid first time, 2 = needed a repair.
    attempts: int
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    latency_ms: float


_REPAIR = (
    "That reply was invalid: {reason}. Reply again with only the corrected JSON for the same "
    "message, following the schema exactly."
)


async def extract_expenses(
    provider: LLMProvider, text: str, *, today: date, model: str | None = None
) -> ExpenseExtraction:
    """Raises ExtractionFailedError if the output stays invalid, LLMError if the provider fails."""
    messages = [
        ChatMessage(role="system", content=expense_extraction_prompt(today)),
        ChatMessage(role="user", content=text),
    ]
    input_tokens = output_tokens = 0
    costs: list[float] = []
    latency_ms = 0.0
    used_model = model or provider.default_model

    for attempt in range(1, MAX_REPAIRS + 2):
        result = await provider.complete(
            messages, model=model, response_schema=EXPENSE_SCHEMA, max_output_tokens=MAX_OUTPUT_TOKENS
        )
        used_model = result.model
        input_tokens += result.usage.input_tokens
        output_tokens += result.usage.output_tokens
        latency_ms += result.latency_ms
        if result.usage.cost_usd is not None:
            costs.append(result.usage.cost_usd)
        try:
            expenses = parse_expense_reply(result.content, today=today)
        except InvalidModelOutput as exc:
            logger.warning(
                "expense_extraction_invalid",
                extra={"attempt": attempt, "model": used_model, "finish_reason": result.finish_reason},
            )
            messages = [
                *messages,
                ChatMessage(role="assistant", content=result.content or ""),
                ChatMessage(role="user", content=_REPAIR.format(reason=exc.reason)),
            ]
            continue

        logger.info(
            "expense_extraction",
            extra={"attempts": attempt, "model": used_model, "expenses": len(expenses), "prompt_version": EXPENSE_PROMPT_VERSION},
        )
        return ExpenseExtraction(
            expenses=expenses,
            model=used_model,
            prompt_version=EXPENSE_PROMPT_VERSION,
            attempts=attempt,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=sum(costs) if costs else None,
            latency_ms=latency_ms,
        )

    raise ExtractionFailedError(f"model output still invalid after {MAX_REPAIRS} repair attempt(s)")


@dataclass(frozen=True)
class ResolvedExpense:
    """An extracted expense with the app's defaults applied, and a record of which were applied."""

    amount: Decimal | None
    currency: str
    currency_assumed: bool
    category: str
    merchant: str | None
    description: str | None
    date: date
    date_assumed: bool
    # Required information the message didn't contain; the app must ask, not guess.
    missing: tuple[str, ...]


def apply_defaults(expense: ExtractedExpense, *, today: date, default_currency: str) -> ResolvedExpense:
    return ResolvedExpense(
        amount=expense.amount,
        currency=expense.currency or default_currency,
        currency_assumed=expense.currency is None,
        category=expense.category,
        merchant=expense.merchant,
        description=expense.description,
        date=expense.date or today,
        date_assumed=expense.date is None,
        missing=("amount",) if expense.amount is None else (),
    )
