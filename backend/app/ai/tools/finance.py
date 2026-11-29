"""Finance tools: record an expense, look expenses up. Both go through the finance service."""

import datetime as dt
import uuid
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.ai.tools.base import ApprovalRequest, Tool, ToolContext, ToolOutcome
from app.db.session import SessionLocal
from app.modules.finance import service
from app.modules.finance.categories import Category
from app.modules.finance.models import Expense
from app.modules.finance.schemas import ExpenseCreate

MAX_ITEMS = 25
_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


def money(amount: Decimal, currency: str) -> str:
    symbol = _SYMBOLS.get(currency)
    return f"{symbol}{amount:,.2f}" if symbol else f"{currency} {amount:,.2f}"


def nice_date(value: dt.date) -> str:
    return f"{value.day} {value.strftime('%b %Y')}"


def nice_category(value: str) -> str:
    return value.replace("_", " ").capitalize()


# ------------------------------------------------------------------ log_expense


class LogExpenseArgs(BaseModel):
    # No user_id field, and unknown fields are rejected: the model cannot choose the user.
    model_config = ConfigDict(extra="forbid")

    amount: Annotated[str, StringConstraints(pattern=r"^\d{1,10}(\.\d{1,2})?$")] = Field(
        description='Amount as a plain decimal string, e.g. "250" or "99.50"'
    )
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")] | None = Field(
        default=None, description="ISO 4217 code if the user stated it, else null (the app applies the default)"
    )
    category: Category
    merchant: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    date: dt.date | None = Field(default=None, description="YYYY-MM-DD if the user gave a date, else null (means today)")


async def _log_expense(args: LogExpenseArgs, ctx: ToolContext) -> ToolOutcome:
    data = ExpenseCreate(
        amount=Decimal(args.amount),
        currency=args.currency or ctx.default_currency,
        category=args.category,
        merchant=args.merchant,
        description=args.description,
        spent_on=args.date or ctx.today,
        source="chat",
    )
    async with SessionLocal() as db:
        created = await service.create_expense(db, ctx.user_id, data, today=ctx.today)

    # VERIFY: read the row back in a fresh session (not the cached object) and compare it with
    # what we meant to save. Only a verified write may be reported as done.
    async with SessionLocal() as db:
        stored = await service.get_expense(db, ctx.user_id, created.id)
    verified = (stored.amount, stored.currency, stored.category, stored.merchant, stored.spent_on) == (
        data.amount,
        data.currency,
        data.category,
        data.merchant,
        data.spent_on,
    )
    if not verified:
        return ToolOutcome.failed("Could not verify", "The expense was saved but did not read back as expected.")

    date_note = " (assumed today)" if args.date is None else ""
    currency_note = " (default currency)" if args.currency is None else ""
    fields = [
        ("Amount", money(stored.amount, stored.currency) + currency_note),
        ("Category", nice_category(stored.category)),
    ]
    if stored.merchant:
        fields.append(("Merchant", stored.merchant))
    fields.append(("Date", nice_date(stored.spent_on) + date_note))
    return ToolOutcome(
        ok=True,
        data={
            "ok": True,
            "verified": True,
            "expense_id": str(stored.id),
            "amount": format(stored.amount, "f"),
            "currency": stored.currency,
            "category": stored.category,
            "merchant": stored.merchant,
            "date": stored.spent_on.isoformat(),
            "date_assumed": args.date is None,
            "currency_assumed": args.currency is None,
        },
        title="Saved and verified",
        fields=fields,
        record_ref=f"expense {str(stored.id)[-8:]}",
    )


LOG_EXPENSE = Tool(
    name="log_expense",
    label="Saving expense",
    description=(
        "Record one expense the user has ALREADY made and whose amount they stated. Call it once per "
        "expense. Do not call it for plans, wishes, income, money lent or borrowed, or when the amount "
        "is unknown: ask the user instead. Leave currency and date null unless the user stated them. "
        "Only tell the user it was saved if the result says verified: true."
    ),
    args_model=LogExpenseArgs,
    run=_log_expense,
)


# ---------------------------------------------------------------- find_expenses


class FindExpensesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_date: dt.date = Field(description="First day, inclusive (YYYY-MM-DD)")
    end_date: dt.date = Field(description="Last day, inclusive (YYYY-MM-DD)")
    category: Category | None = Field(default=None, description="Only this category, or null for all")


async def _find_expenses(args: FindExpensesArgs, ctx: ToolContext) -> ToolOutcome:
    async with SessionLocal() as db:
        totals = await service.totals_by_currency(
            db, ctx.user_id, start=args.start_date, end=args.end_date, category=args.category
        )
        items = await service.list_expenses(
            db, ctx.user_id, start=args.start_date, end=args.end_date, category=args.category, limit=MAX_ITEMS
        )
    count = sum(t.count for t in totals)
    period = f"{nice_date(args.start_date)} – {nice_date(args.end_date)}"
    fields = [("Period", period), ("Category", nice_category(args.category) if args.category else "All")]
    fields.append(("Found", f"{count} expense{'s' if count != 1 else ''}"))
    if totals:
        fields.append(("Total", " + ".join(money(t.total, t.currency) for t in totals)))
    return ToolOutcome(
        ok=True,
        data={
            "ok": True,
            "start_date": args.start_date.isoformat(),
            "end_date": args.end_date.isoformat(),
            "category": args.category,
            # Computed by the database. Report these; never add amounts up yourself.
            "totals": [t.model_dump(mode="json") for t in totals],
            "expense_count": count,
            "expenses_shown": len(items),
            # Only what an answer needs. The id is included so a specific expense can be
            # deleted (which still requires the user's approval).
            "expenses": [
                {
                    "id": str(e.id),
                    "date": e.spent_on.isoformat(),
                    "amount": format(e.amount, "f"),
                    "currency": e.currency,
                    "category": e.category,
                    "merchant": e.merchant,
                    "description": e.description,
                }
                for e in items
            ],
        },
        title="Looked up expenses",
        fields=fields,
    )


FIND_EXPENSES = Tool(
    name="find_expenses",
    label="Looking up expenses",
    description=(
        "Look up the user's recorded expenses between two dates (inclusive), optionally for one category. "
        "Returns totals per currency computed by the database and up to 25 recent expenses. Use it for "
        "every question about past spending, converting periods like 'this week' or 'last month' into "
        "dates using today's date. Never estimate or add up totals yourself. Each expense has an id, "
        "used by delete_expense."
    ),
    args_model=FindExpensesArgs,
    run=_find_expenses,
)


# --------------------------------------------------------------- delete_expense (sensitive)


class DeleteExpenseArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expense_id: uuid.UUID = Field(description="The id of the expense, from find_expenses")


def _describe(expense: Expense) -> list[tuple[str, str]]:
    fields = [("Amount", money(expense.amount, expense.currency)), ("Category", nice_category(expense.category))]
    if expense.merchant:
        fields.append(("Merchant", expense.merchant))
    fields.append(("Date", nice_date(expense.spent_on)))
    return fields


async def _preview_delete(args: DeleteExpenseArgs, ctx: ToolContext) -> ApprovalRequest:
    # The summary is built from the database row, never from the model's words: the user
    # approves what will really happen.
    async with SessionLocal() as db:
        expense = await service.get_expense(db, ctx.user_id, args.expense_id)  # 404 unless theirs
    what = " · ".join(value for _, value in _describe(expense))
    return ApprovalRequest(
        summary=f"Delete this expense: {what}. This can't be undone.",
        confirm_label="Delete expense",
        fields=_describe(expense),
    )


async def _delete_expense(args: DeleteExpenseArgs, ctx: ToolContext) -> ToolOutcome:
    async with SessionLocal() as db:
        deleted = await service.delete_expense(db, ctx.user_id, args.expense_id)
    # VERIFY: the row must really be gone.
    async with SessionLocal() as db:
        try:
            await service.get_expense(db, ctx.user_id, args.expense_id)
        except service.ExpenseNotFoundError:
            pass
        else:
            return ToolOutcome.failed("Could not verify", "The expense still exists after deleting it.")
    return ToolOutcome(
        ok=True,
        data={"ok": True, "deleted": True, "verified": True},
        title="Deleted and verified",
        fields=_describe(deleted),
    )


DELETE_EXPENSE = Tool(
    name="delete_expense",
    label="Preparing deletion",
    description=(
        "Delete one of the user's expenses, by the id find_expenses returned. This does NOT delete "
        "anything by itself: the app shows the user an approval card and deletes only if they approve. "
        "After calling it, tell the user to review and confirm the request in the app. Never say the "
        "expense was deleted."
    ),
    args_model=DeleteExpenseArgs,
    run=_delete_expense,
    sensitive=True,
    preview=_preview_delete,
)
