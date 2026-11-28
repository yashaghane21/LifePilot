import datetime as dt
import uuid
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from app.modules.finance.categories import Category

Money = Annotated[Decimal, Field(gt=0, le=Decimal("9999999999.99"), max_digits=12, decimal_places=2)]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Merchant = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ExpenseCreate(BaseModel):
    """A validated new expense. Every way of adding one (form, assistant, import) goes through this."""

    model_config = ConfigDict(extra="forbid")

    amount: Money
    currency: CurrencyCode
    category: Category
    merchant: Merchant | None = None
    description: Description | None = None
    spent_on: dt.date
    source: Literal["chat", "manual", "import"] = "manual"


class ExpenseRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    amount: Decimal
    currency: str
    category: str
    merchant: str | None
    description: str | None
    spent_on: dt.date
    source: str
    created_at: dt.datetime

    @field_serializer("amount")
    def _money(self, value: Decimal) -> str:
        return format(value, "f")


class CurrencyTotal(BaseModel):
    """Totals are per currency: adding rupees to dollars would be a meaningless number."""

    currency: str
    total: Decimal
    count: int

    @field_serializer("total")
    def _money(self, value: Decimal) -> str:
        return format(value, "f")


class CategoryTotal(BaseModel):
    category: str
    amount: Decimal
    count: int

    @field_serializer("amount")
    def _money(self, value: Decimal) -> str:
        return format(value, "f")


class SpendingSummary(BaseModel):
    """Spending between two dates. Money in the main currency is summarised; other currencies are
    reported separately, never converted or added in."""

    start: dt.date
    end: dt.date
    currency: str
    spent: Decimal
    count: int
    by_category: list[CategoryTotal]
    other_currencies: list[CurrencyTotal]
    # Newest first, all currencies, at most `transactions_limit`; `transactions_total` counts them all.
    transactions: list[ExpenseRead]
    transactions_total: int
    transactions_limit: int

    @field_serializer("spent")
    def _money(self, value: Decimal) -> str:
        return format(value, "f")
