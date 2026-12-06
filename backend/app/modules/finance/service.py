"""Expense rules and storage. The only way anything (a form, the assistant's tools, an import)
reads or writes expenses. Every function filters on the acting user's id."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.modules.finance.models import Expense
from app.modules.finance.schemas import (
    CategoryTotal,
    CurrencyTotal,
    ExpenseCreate,
    ExpenseRead,
    SpendingSummary,
)

MAX_RANGE = timedelta(days=366)
SUMMARY_TRANSACTIONS = 100
OLDEST_ALLOWED = timedelta(days=5 * 365)


class ExpenseNotFoundError(AppError):
    status_code = 404
    code = "expense_not_found"

    def __init__(self) -> None:
        super().__init__("Expense not found")


class InvalidExpenseError(AppError):
    status_code = 422
    code = "invalid_expense"


class InvalidRangeError(AppError):
    status_code = 422
    code = "invalid_date_range"


def check_spent_on(spent_on: date, today: date) -> None:
    if spent_on > today:
        raise InvalidExpenseError("The date is in the future; only expenses that already happened can be recorded.")
    if spent_on < today - OLDEST_ALLOWED:
        raise InvalidExpenseError("The date is more than 5 years ago.")


def check_range(start: date, end: date) -> None:
    if start > end:
        raise InvalidRangeError("The start date is after the end date.")
    if end - start > MAX_RANGE:
        raise InvalidRangeError("The date range is longer than one year.")


async def create_expense(db: AsyncSession, user_id: uuid.UUID, data: ExpenseCreate, *, today: date) -> Expense:
    check_spent_on(data.spent_on, today)
    expense = Expense(user_id=user_id, **data.model_dump())
    db.add(expense)
    await db.commit()
    return expense


async def get_expense(db: AsyncSession, user_id: uuid.UUID, expense_id: uuid.UUID) -> Expense:
    expense = await db.scalar(select(Expense).where(Expense.id == expense_id, Expense.user_id == user_id))
    if expense is None:
        raise ExpenseNotFoundError()
    return expense


async def list_expenses(
    db: AsyncSession, user_id: uuid.UUID, *, start: date, end: date, category: str | None = None, limit: int = 50
) -> list[Expense]:
    check_range(start, end)
    query = select(Expense).where(Expense.user_id == user_id, Expense.spent_on >= start, Expense.spent_on <= end)
    if category:
        query = query.where(Expense.category == category)
    rows = await db.scalars(query.order_by(Expense.spent_on.desc(), Expense.id.desc()).limit(limit))
    return list(rows)


async def totals_by_currency(
    db: AsyncSession, user_id: uuid.UUID, *, start: date, end: date, category: str | None = None
) -> list[CurrencyTotal]:
    """Sums computed by the database with exact decimals, never by the model or the browser."""
    check_range(start, end)
    query = (
        select(Expense.currency, func.sum(Expense.amount), func.count())
        .where(Expense.user_id == user_id, Expense.spent_on >= start, Expense.spent_on <= end)
        .group_by(Expense.currency)
        .order_by(Expense.currency)
    )
    if category:
        query = query.where(Expense.category == category)
    rows = await db.execute(query)
    return [CurrencyTotal(currency=currency, total=total, count=count) for currency, total, count in rows]


async def spending_summary(
    db: AsyncSession, user_id: uuid.UUID, *, start: date, end: date, currency: str
) -> SpendingSummary:
    """Everything the Finance page shows for a period, computed by the database."""
    totals = await totals_by_currency(db, user_id, start=start, end=end)
    main = next((t for t in totals if t.currency == currency), None)
    rows = await db.execute(
        select(Expense.category, func.sum(Expense.amount), func.count())
        .where(
            Expense.user_id == user_id,
            Expense.currency == currency,
            Expense.spent_on >= start,
            Expense.spent_on <= end,
        )
        .group_by(Expense.category)
        .order_by(func.sum(Expense.amount).desc(), Expense.category)
    )
    transactions = await list_expenses(db, user_id, start=start, end=end, limit=SUMMARY_TRANSACTIONS)
    return SpendingSummary(
        start=start,
        end=end,
        currency=currency,
        spent=main.total if main else Decimal("0.00"),
        count=main.count if main else 0,
        by_category=[CategoryTotal(category=c, amount=a, count=n) for c, a, n in rows],
        other_currencies=[t for t in totals if t.currency != currency],
        transactions=[ExpenseRead.model_validate(e) for e in transactions],
        transactions_total=sum(t.count for t in totals),
        transactions_limit=SUMMARY_TRANSACTIONS,
    )


async def delete_expense(db: AsyncSession, user_id: uuid.UUID, expense_id: uuid.UUID) -> Expense:
    """Delete one of the user's expenses and return what was deleted. Commits."""
    # One round trip, owner-scoped: deletes nothing unless the expense exists and is theirs.
    expense = await db.scalar(
        delete(Expense).where(Expense.id == expense_id, Expense.user_id == user_id).returning(Expense)
    )
    if expense is None:
        raise ExpenseNotFoundError()
    await db.commit()
    return expense
