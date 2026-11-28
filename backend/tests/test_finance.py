"""Spending summary behind the Finance page: exact sums, per-currency, per-user."""

from datetime import date
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.db.session import SessionLocal
from app.modules.finance import service
from app.modules.users.models import User
from tests.test_auth import bearer, token_for
from tests.test_tools import TODAY, expense, user_id

pytestmark = pytest.mark.usefixtures("clean_db")

NOV = {"from": "2026-11-01", "to": "2026-11-30"}


async def seed(owner: object) -> None:
    async with SessionLocal() as db:
        for amount, currency, category, day in [
            ("250", "INR", "food", 13),
            ("80", "INR", "transport", 12),
            ("100.50", "INR", "food", 14),
            ("15.49", "USD", "entertainment", 10),
            ("999", "INR", "rent", 2),
        ]:
            await service.create_expense(
                db,
                owner,  # type: ignore[arg-type]
                expense(amount=Decimal(amount), currency=currency, category=category, spent_on=date(2026, 11, day)),
                today=TODAY,
            )
        # Outside the period: must not count.
        await service.create_expense(db, owner, expense(spent_on=date(2026, 10, 31)), today=TODAY)  # type: ignore[arg-type]


class TestSummary:
    async def test_totals_categories_and_currencies(self, client: httpx.AsyncClient) -> None:
        owner = await user_id(client, "a@example.com")
        await seed(owner)
        async with SessionLocal() as db:
            summary = await service.spending_summary(
                db, owner, start=date(2026, 11, 1), end=date(2026, 11, 30), currency="INR"
            )

        assert (summary.spent, summary.count) == (Decimal("1429.50"), 4)  # INR only, exact
        assert [(c.category, c.amount, c.count) for c in summary.by_category] == [
            ("rent", Decimal("999.00"), 1),
            ("food", Decimal("350.50"), 2),
            ("transport", Decimal("80.00"), 1),
        ]
        assert [(t.currency, t.total) for t in summary.other_currencies] == [("USD", Decimal("15.49"))]
        assert summary.transactions_total == 5
        assert [t.spent_on.day for t in summary.transactions] == [14, 13, 12, 10, 2]  # newest first

    async def test_empty_period(self, client: httpx.AsyncClient) -> None:
        owner = await user_id(client, "a@example.com")
        async with SessionLocal() as db:
            summary = await service.spending_summary(db, owner, start=date(2026, 11, 1), end=date(2026, 11, 30), currency="INR")

        assert (summary.spent, summary.count, summary.by_category, summary.transactions) == (Decimal("0.00"), 0, [], [])


class TestSummaryEndpoint:
    async def test_returns_money_as_strings_for_own_data_only(self, client: httpx.AsyncClient) -> None:
        alice = await token_for(client, "alice@example.com")
        bob = await token_for(client, "bob@example.com")
        async with SessionLocal() as db:
            alice_id = (await db.scalars(select(User.id).where(User.email == "alice@example.com"))).one()
        await seed(alice_id)

        mine = (await client.get("/api/v1/finance/summary", params=NOV, headers=bearer(alice))).json()
        theirs = (await client.get("/api/v1/finance/summary", params=NOV, headers=bearer(bob))).json()

        assert mine["spent"] == "1429.50" and mine["currency"] == "INR"
        assert mine["by_category"][0] == {"category": "rent", "amount": "999.00", "count": 1}
        assert mine["transactions"][0]["amount"] == "100.50"
        assert (theirs["spent"], theirs["count"], theirs["transactions"]) == ("0.00", 0, [])

    async def test_requires_authentication(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/api/v1/finance/summary", params=NOV)).status_code == 401

    @pytest.mark.parametrize(
        "params",
        [{"from": "2026-11-30", "to": "2026-11-01"}, {"from": "2024-01-01", "to": "2026-11-30"}],
    )
    async def test_rejects_backwards_or_huge_ranges(self, client: httpx.AsyncClient, params: dict[str, str]) -> None:
        token = await token_for(client, "a@example.com")

        response = await client.get("/api/v1/finance/summary", params=params, headers=bearer(token))

        assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_date_range"
