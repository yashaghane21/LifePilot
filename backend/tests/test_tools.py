"""Finance service, tools, and the agent loop: the model proposes, the app validates, executes,
verifies and reports."""

import json
import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.ai.providers.base import ToolCall
from app.ai.providers.factory import provider_dependency
from app.ai.providers.fake import FakeProvider
from app.ai.tools.base import ToolContext
from app.ai.tools.registry import TOOLS, execute_tool, tool_specs
from app.db.session import SessionLocal
from app.modules.conversations.models import Message
from app.modules.finance import service
from app.modules.finance.models import Expense
from app.modules.finance.schemas import ExpenseCreate
from app.modules.finance.service import InvalidExpenseError, InvalidRangeError
from app.modules.users.models import User
from tests.test_auth import bearer, register, token_for
from tests.test_chat import parse_sse, stream

pytestmark = pytest.mark.usefixtures("clean_db")

TODAY = date(2026, 11, 14)


async def user_id(client: httpx.AsyncClient, email: str) -> uuid.UUID:
    await register(client, email=email)
    async with SessionLocal() as db:
        return (await db.scalars(select(User.id).where(User.email == email))).one()


def expense(**overrides: Any) -> ExpenseCreate:
    values: dict[str, Any] = {
        "amount": Decimal("250"),
        "currency": "INR",
        "category": "food",
        "merchant": "Cafe Madras",
        "spent_on": date(2026, 11, 13),
        "source": "chat",
    }
    return ExpenseCreate(**(values | overrides))


def call(name: str, **args: Any) -> ToolCall:
    return ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(args))


async def expense_count() -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(func.count()).select_from(Expense)) or 0


class TestFinanceService:
    async def test_totals_are_per_currency_and_exact(self, client: httpx.AsyncClient) -> None:
        uid = await user_id(client, "a@example.com")
        async with SessionLocal() as db:
            for amount, currency in [("0.10", "INR"), ("0.20", "INR"), ("15.49", "USD")]:
                await service.create_expense(db, uid, expense(amount=Decimal(amount), currency=currency), today=TODAY)
            totals = await service.totals_by_currency(db, uid, start=date(2026, 11, 1), end=TODAY)

        assert [(t.currency, t.total, t.count) for t in totals] == [
            ("INR", Decimal("0.30"), 2),  # 0.1 + 0.2 == 0.3 exactly: NUMERIC, not float
            ("USD", Decimal("15.49"), 1),
        ]

    async def test_users_never_see_each_others_expenses(self, client: httpx.AsyncClient) -> None:
        alice = await user_id(client, "alice@example.com")
        bob = await user_id(client, "bob@example.com")
        async with SessionLocal() as db:
            created = await service.create_expense(db, alice, expense(), today=TODAY)
            assert await service.list_expenses(db, bob, start=date(2026, 11, 1), end=TODAY) == []
            assert await service.totals_by_currency(db, bob, start=date(2026, 11, 1), end=TODAY) == []
            with pytest.raises(service.ExpenseNotFoundError):
                await service.get_expense(db, bob, created.id)

    async def test_future_dates_and_bad_ranges_are_rejected(self, client: httpx.AsyncClient) -> None:
        uid = await user_id(client, "a@example.com")
        async with SessionLocal() as db:
            with pytest.raises(InvalidExpenseError):
                await service.create_expense(db, uid, expense(spent_on=date(2026, 11, 15)), today=TODAY)
            with pytest.raises(InvalidRangeError):
                await service.list_expenses(db, uid, start=TODAY, end=date(2026, 11, 1))
            with pytest.raises(InvalidRangeError):
                await service.list_expenses(db, uid, start=date(2024, 1, 1), end=TODAY)

    async def test_expenses_api_lists_only_own(self, client: httpx.AsyncClient) -> None:
        alice = await token_for(client, "alice@example.com")
        bob = await token_for(client, "bob@example.com")
        body = {"amount": "99.50", "currency": "INR", "category": "food", "spent_on": "2026-11-13"}
        created = await client.post("/api/v1/expenses", json=body, headers=bearer(alice))

        alice_list = await client.get("/api/v1/expenses?from=2026-11-01&to=2026-11-30", headers=bearer(alice))
        bob_list = await client.get("/api/v1/expenses?from=2026-11-01&to=2026-11-30", headers=bearer(bob))

        assert created.status_code == 201 and created.json()["amount"] == "99.50"
        assert len(alice_list.json()) == 1 and bob_list.json() == []


class TestTools:
    def test_specs_expose_no_user_id(self) -> None:
        for spec in tool_specs():
            assert "user_id" not in json.dumps(spec.parameters)
            assert spec.parameters["additionalProperties"] is False

    async def test_log_expense_saves_verifies_and_applies_defaults(self, client: httpx.AsyncClient) -> None:
        uid = await user_id(client, "a@example.com")
        ctx = ToolContext(user_id=uid, today=TODAY, default_currency="INR")

        outcome = await execute_tool(call("log_expense", amount="250", category="food", merchant="Cafe Madras"), ctx)

        assert outcome.ok and outcome.data["verified"] is True
        assert outcome.data["currency"] == "INR" and outcome.data["currency_assumed"] is True
        assert outcome.data["date"] == "2026-11-14" and outcome.data["date_assumed"] is True
        assert outcome.title == "Saved and verified"
        assert ("Amount", "₹250.00 (default currency)") in outcome.fields
        async with SessionLocal() as db:
            stored = await service.get_expense(db, uid, uuid.UUID(outcome.data["expense_id"]))
        assert (stored.amount, stored.source) == (Decimal("250.00"), "chat")

    async def test_write_that_reads_back_differently_is_not_reported_as_saved(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uid = await user_id(client, "a@example.com")
        real_get = service.get_expense

        async def tampered_read(db: Any, owner: uuid.UUID, expense_id: uuid.UUID) -> Expense:
            stored = await real_get(db, owner, expense_id)
            stored.amount = Decimal("25.00")  # e.g. a trigger, rounding or a bug changed the row
            return stored

        monkeypatch.setattr(service, "get_expense", tampered_read)
        ctx = ToolContext(user_id=uid, today=TODAY, default_currency="INR")

        outcome = await execute_tool(call("log_expense", amount="250", category="food"), ctx)

        assert outcome.ok is False and outcome.title == "Could not verify"
        assert "verified" not in outcome.data  # the model is never told it was saved

    async def test_model_cannot_choose_the_user(self, client: httpx.AsyncClient) -> None:
        alice = await user_id(client, "alice@example.com")
        bob = await user_id(client, "bob@example.com")
        ctx = ToolContext(user_id=alice, today=TODAY, default_currency="INR")

        outcome = await execute_tool(call("log_expense", amount="250", category="food", user_id=str(bob)), ctx)

        assert not outcome.ok and "user_id" in outcome.data["error"]
        assert await expense_count() == 0

    @pytest.mark.parametrize(
        ("args", "problem"),
        [
            ({"amount": "-250", "category": "food"}, "amount"),
            ({"amount": "250", "category": "snacks"}, "category"),
            ({"amount": "250", "category": "food", "date": "2026-11-20"}, "future"),
            ({"category": "food"}, "amount"),
        ],
    )
    async def test_invalid_arguments_become_a_readable_error(
        self, client: httpx.AsyncClient, args: dict[str, Any], problem: str
    ) -> None:
        ctx = ToolContext(user_id=await user_id(client, "a@example.com"), today=TODAY, default_currency="INR")

        outcome = await execute_tool(call("log_expense", **args), ctx)

        assert outcome.ok is False and problem in outcome.data["error"]
        assert await expense_count() == 0

    async def test_unknown_tool_and_broken_json(self, client: httpx.AsyncClient) -> None:
        ctx = ToolContext(user_id=await user_id(client, "a@example.com"), today=TODAY, default_currency="INR")

        unknown = await execute_tool(call("drop_tables"), ctx)
        broken = await execute_tool(ToolCall("c1", "log_expense", '{"amount": "25'), ctx)

        assert not unknown.ok and "drop_tables" in unknown.data["error"]
        assert not broken.ok and "JSON" in broken.data["error"]

    async def test_find_expenses_reports_database_totals(self, client: httpx.AsyncClient) -> None:
        uid = await user_id(client, "a@example.com")
        async with SessionLocal() as db:
            await service.create_expense(db, uid, expense(amount=Decimal("250")), today=TODAY)
            await service.create_expense(db, uid, expense(amount=Decimal("80"), category="transport"), today=TODAY)
        ctx = ToolContext(user_id=uid, today=TODAY, default_currency="INR")

        outcome = await execute_tool(
            call("find_expenses", start_date="2026-11-08", end_date="2026-11-14", category="food"), ctx
        )

        assert outcome.ok
        assert outcome.data["totals"] == [{"currency": "INR", "total": "250.00", "count": 1}]
        # Only what an answer (or a deletion request) needs.
        assert set(outcome.data["expenses"][0]) == {"id", "date", "amount", "currency", "category", "merchant", "description"}


@pytest.mark.usefixtures("agent_engine")
class TestAgentLoop:
    @pytest.fixture
    def fake(self, app: FastAPI) -> Iterator[FakeProvider]:
        provider = FakeProvider()
        app.dependency_overrides[provider_dependency] = lambda: provider
        yield provider
        app.dependency_overrides.clear()

    async def test_logs_an_expense_then_confirms(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        fake.reply(tool_calls=[call("log_expense", amount="250", category="food", merchant="Cafe Madras")])
        fake.reply("Saved ₹250 for food at Cafe Madras.")

        events = parse_sse((await stream(client, token, "Spent 250 on lunch at Cafe Madras")).text)

        names = [name for name, _ in events]
        assert names[0] == "start" and names[-1] == "done"
        assert names.index("tool_start") < names.index("tool_result") < names.index("delta")
        result = dict(events)["tool_result"]
        assert result["tool"] == "log_expense" and result["ok"] is True and result["title"] == "Saved and verified"
        assert await expense_count() == 1

        # The second model call saw its own request and the verified result.
        second = fake.calls[1].messages
        assert second[-2].role == "assistant" and second[-2].tool_calls[0].name == "log_expense"
        assert second[-1].role == "tool" and json.loads(second[-1].content or "")["verified"] is True

        # The reply is stored with the tool trace, so the cards survive a reload.
        done = events[-1][1]
        assert done["assistant_message"]["tool_trace"][0]["title"] == "Saved and verified"
        assert {s.name for s in fake.calls[0].tools} == set(TOOLS)  # every registered tool is offered

    async def test_invalid_arguments_are_fed_back_and_nothing_is_saved(
        self, client: httpx.AsyncClient, fake: FakeProvider
    ) -> None:
        token = await token_for(client, "a@example.com")
        fake.reply(tool_calls=[call("log_expense", amount="-5", category="food")])
        fake.reply("Sorry, that amount isn't valid. How much did you spend?")

        events = parse_sse((await stream(client, token, "spent minus 5")).text)

        assert dict(events)["tool_result"]["ok"] is False
        assert json.loads(fake.calls[1].messages[-1].content or "")["ok"] is False
        assert events[-1][0] == "done"
        assert await expense_count() == 0

    async def test_runaway_tool_loop_is_stopped(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        for _ in range(10):
            fake.reply(tool_calls=[call("find_expenses", start_date="2026-11-01", end_date="2026-11-14")])

        events = parse_sse((await stream(client, token, "loop forever")).text)

        assert events[-1][0] == "error" and "too many steps" in events[-1][1]["message"]
        assert len(fake.calls) == 5  # MAX_TOOL_ROUNDS + 1 model calls, then stop
        # Actions were taken (lookups), so the interrupted turn is kept with its trace.
        from app.ai.chat.service import drain_background_saves

        await drain_background_saves()
        async with SessionLocal() as db:
            stored = await db.scalar(select(Message).where(Message.role == "assistant"))
        assert stored is not None and stored.finish_reason == "error" and len(stored.tool_trace or []) == 4

    async def test_plain_chat_endpoint_uses_tools_too(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        fake.reply(tool_calls=[call("log_expense", amount="80", category="transport")])
        fake.reply("Saved ₹80 for transport.")

        response = await client.post("/api/v1/chat", json={"message": "auto 80"}, headers=bearer(token))

        assert response.status_code == 200
        assert response.json()["assistant_message"]["tool_trace"][0]["ok"] is True
        assert await expense_count() == 1
