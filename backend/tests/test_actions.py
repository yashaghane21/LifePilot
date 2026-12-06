"""Human in the loop: sensitive tools are proposed, never run, until the user approves; then they
run once, exactly as shown, only for their owner, only before they expire, and are verified."""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.ai.providers.factory import provider_dependency
from app.ai.providers.fake import FakeProvider
from app.ai.tools.base import ToolContext
from app.ai.tools.registry import execute_tool
from app.db.session import SessionLocal
from app.modules.actions.models import PendingAction
from app.modules.conversations.models import Message
from app.modules.finance import service
from app.modules.finance.models import Expense
from app.modules.users.models import User
from tests.test_auth import bearer, token_for
from tests.test_chat import parse_sse, stream
from tests.test_tools import TODAY, call, expense, user_id

pytestmark = pytest.mark.usefixtures("clean_db")


@pytest.fixture
def fake(app: FastAPI) -> Iterator[FakeProvider]:
    provider = FakeProvider()
    app.dependency_overrides[provider_dependency] = lambda: provider
    yield provider
    app.dependency_overrides.clear()


async def owner_id(email: str) -> uuid.UUID:
    async with SessionLocal() as db:
        return (await db.scalars(select(User.id).where(User.email == email))).one()


async def add_expense(user: uuid.UUID, **overrides: Any) -> uuid.UUID:
    async with SessionLocal() as db:
        created = await service.create_expense(
            db, user, expense(amount=Decimal("432.50"), merchant="Swiggy", **overrides), today=TODAY
        )
    return created.id


async def expense_exists(expense_id: uuid.UUID) -> bool:
    async with SessionLocal() as db:
        return await db.scalar(select(func.count()).select_from(Expense).where(Expense.id == expense_id)) == 1


async def propose_delete(client: httpx.AsyncClient, fake: FakeProvider, token: str, expense_id: uuid.UUID) -> dict[str, Any]:
    """Run a chat turn in which the model asks to delete an expense. Returns the approval card."""
    fake.reply(tool_calls=[call("delete_expense", expense_id=str(expense_id))])
    fake.reply("I've prepared that. Please confirm in the card above.")
    events = parse_sse((await stream(client, token, "Delete my Swiggy expense")).text)
    assert events[-1][0] == "done", events[-1]
    [card] = events[-1][1]["assistant_message"]["tool_trace"]
    return card


async def approve(client: httpx.AsyncClient, token: str, action_id: str) -> httpx.Response:
    return await client.post(f"/api/v1/actions/{action_id}/approve", headers=bearer(token))


@pytest.mark.usefixtures("agent_engine")
class TestProposal:
    async def test_sensitive_tool_never_runs_from_the_model(self, client: httpx.AsyncClient) -> None:
        uid = await user_id(client, "a@example.com")
        target = await add_expense(uid)
        ctx = ToolContext(user_id=uid, today=TODAY, default_currency="INR")

        outcome = await execute_tool(call("delete_expense", expense_id=str(target)), ctx)

        assert await expense_exists(target)
        assert outcome.approval is not None and outcome.data["status"] == "awaiting_approval"
        assert "Nothing has been done" in outcome.data["note"]
        # The summary comes from the database row, not the model.
        assert "₹432.50" in outcome.approval.summary and "Swiggy" in outcome.approval.summary

    async def test_cannot_propose_deleting_someone_elses_expense(self, client: httpx.AsyncClient) -> None:
        alice = await user_id(client, "alice@example.com")
        bob = await user_id(client, "bob@example.com")
        target = await add_expense(alice)
        ctx = ToolContext(user_id=bob, today=TODAY, default_currency="INR")

        outcome = await execute_tool(call("delete_expense", expense_id=str(target)), ctx)

        assert outcome.ok is False and outcome.approval is None
        assert await expense_exists(target)

    async def test_chat_turn_stores_a_pending_action_linked_to_its_card(
        self, client: httpx.AsyncClient, fake: FakeProvider
    ) -> None:
        token = await token_for(client, "a@example.com")
        target = await add_expense(await owner_id("a@example.com"))

        card = await propose_delete(client, fake, token, target)

        assert card["kind"] == "approval" and card["status"] == "pending"
        assert card["confirm_label"] == "Delete expense"
        async with SessionLocal() as db:
            action = await db.get(PendingAction, uuid.UUID(card["action_id"]))
        assert action is not None and action.status == "pending" and action.tool == "delete_expense"
        assert action.arguments == {"expense_id": str(target)}
        assert await expense_exists(target)
        # The model was told nothing happened yet.
        assert json.loads(fake.calls[1].messages[-1].content or "")["status"] == "awaiting_approval"


class TestDecision:
    async def test_approve_runs_it_once_and_verifies(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        target = await add_expense(await owner_id("a@example.com"))
        card = await propose_delete(client, fake, token, target)
        calls_before = len(fake.calls)

        response = await approve(client, token, card["action_id"])

        assert response.status_code == 200
        body = response.json()
        assert body["action"]["status"] == "done"
        assert body["message"]["tool_trace"][0]["title"] == "Deleted and verified"
        assert not await expense_exists(target)
        assert len(fake.calls) == calls_before  # no model involved after approval

        # The original card now shows the decision; the outcome is in the chat.
        async with SessionLocal() as db:
            messages = list(await db.scalars(select(Message).where(Message.role == "assistant").order_by(Message.created_at, Message.id)))
        assert messages[0].tool_trace and messages[0].tool_trace[0]["status"] == "done"
        assert messages[-1].content.startswith("Done")

    async def test_double_approve_runs_once(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        target = await add_expense(await owner_id("a@example.com"))
        card = await propose_delete(client, fake, token, target)

        first = await approve(client, token, card["action_id"])
        second = await approve(client, token, card["action_id"])

        assert first.status_code == 200
        assert second.status_code == 409 and second.json()["error"]["code"] == "action_already_decided"

    async def test_reject_changes_nothing(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        target = await add_expense(await owner_id("a@example.com"))
        card = await propose_delete(client, fake, token, target)

        response = await client.post(f"/api/v1/actions/{card['action_id']}/reject", headers=bearer(token))

        assert response.status_code == 200
        assert response.json()["action"]["status"] == "rejected"
        assert response.json()["message"]["content"].startswith("Cancelled")
        assert await expense_exists(target)
        assert (await approve(client, token, card["action_id"])).status_code == 409  # can't approve later

    async def test_only_the_owner_can_decide(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        alice = await token_for(client, "alice@example.com")
        bob = await token_for(client, "bob@example.com")
        target = await add_expense(await owner_id("alice@example.com"))
        card = await propose_delete(client, fake, alice, target)

        response = await approve(client, bob, card["action_id"])

        assert response.status_code == 404
        assert await expense_exists(target)
        # Bob's attempt must not have touched it: Alice can still decide.
        async with SessionLocal() as db:
            action = await db.get(PendingAction, uuid.UUID(card["action_id"]))
        assert action is not None and action.status == "pending"
        assert (await approve(client, alice, card["action_id"])).status_code == 200

    async def test_expired_approval_does_not_run(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        target = await add_expense(await owner_id("a@example.com"))
        card = await propose_delete(client, fake, token, target)
        async with SessionLocal() as db:
            await db.execute(
                update(PendingAction).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await db.commit()

        response = await approve(client, token, card["action_id"])

        assert response.status_code == 409 and response.json()["error"]["code"] == "action_expired"
        assert await expense_exists(target)

    async def test_target_gone_before_approval_is_reported_as_failed(
        self, client: httpx.AsyncClient, fake: FakeProvider
    ) -> None:
        token = await token_for(client, "a@example.com")
        uid = await owner_id("a@example.com")
        target = await add_expense(uid)
        card = await propose_delete(client, fake, token, target)
        async with SessionLocal() as db:
            await service.delete_expense(db, uid, target)  # e.g. deleted from another tab

        response = await approve(client, token, card["action_id"])

        assert response.status_code == 200
        assert response.json()["action"]["status"] == "failed"
        assert response.json()["message"]["content"].startswith("That didn't work")

    async def test_unknown_action_is_404(self, client: httpx.AsyncClient) -> None:
        token = await token_for(client, "a@example.com")

        assert (await approve(client, token, str(uuid.uuid7()))).status_code == 404
