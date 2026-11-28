from datetime import date

from fastapi import APIRouter, Query

from app.core.config import get_settings
from app.db.session import DbSession
from app.modules.auth.dependencies import CurrentUser
from app.modules.finance import service
from app.modules.finance.categories import Category
from app.modules.finance.schemas import ExpenseCreate, ExpenseRead, SpendingSummary

router = APIRouter(prefix="/expenses", tags=["finance"])
summary_router = APIRouter(prefix="/finance", tags=["finance"])


@router.get("", response_model=list[ExpenseRead])
async def list_expenses(
    user: CurrentUser,
    db: DbSession,
    start: date = Query(alias="from"),
    end: date = Query(alias="to"),
    category: Category | None = None,
) -> list[ExpenseRead]:
    rows = await service.list_expenses(db, user.id, start=start, end=end, category=category, limit=200)
    return [ExpenseRead.model_validate(r) for r in rows]


@router.post("", response_model=ExpenseRead, status_code=201)
async def create_expense(body: ExpenseCreate, user: CurrentUser, db: DbSession) -> ExpenseRead:
    expense = await service.create_expense(db, user.id, body.model_copy(update={"source": "manual"}), today=date.today())
    return ExpenseRead.model_validate(expense)


@summary_router.get("/summary", response_model=SpendingSummary)
async def spending_summary(
    user: CurrentUser,
    db: DbSession,
    start: date = Query(alias="from"),
    end: date = Query(alias="to"),
) -> SpendingSummary:
    """Totals, categories and transactions for a period (at most one year). Sums are exact decimals."""
    return await service.spending_summary(db, user.id, start=start, end=end, currency=get_settings().default_currency)
