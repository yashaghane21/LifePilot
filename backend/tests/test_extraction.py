"""Expense extraction: schema contract, validation, repair loop, defaults and the endpoint."""

import json
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.ai.extraction.expenses import (
    CATEGORIES,
    EXPENSE_SCHEMA,
    ExtractedExpense,
    ExtractionFailedError,
    InvalidModelOutput,
    apply_defaults,
    extract_expenses,
    parse_expense_reply,
)
from app.ai.providers.base import LLMUnavailableError
from app.ai.providers.factory import provider_dependency
from app.ai.providers.fake import FakeProvider
from tests.test_auth import bearer, token_for
from tests.test_chat import FailingProvider

TODAY = date(2026, 11, 14)


def expense(**overrides: Any) -> dict[str, Any]:
    return {
        "amount": "250",
        "currency": "INR",
        "category": "food",
        "merchant": "Cafe Madras",
        "description": "lunch",
        "date": "2026-11-13",
    } | overrides


def reply(*expenses: dict[str, Any]) -> str:
    return json.dumps({"expenses": list(expenses)})


class TestSchemaContract:
    def test_schema_is_strict_mode_compatible(self) -> None:
        item = EXPENSE_SCHEMA.schema["properties"]["expenses"]["items"]
        assert EXPENSE_SCHEMA.schema["additionalProperties"] is False
        assert item["additionalProperties"] is False
        # Strict mode: every property must be listed as required.
        assert set(item["required"]) == set(item["properties"])

    def test_schema_and_validator_agree_on_fields_and_categories(self) -> None:
        item = EXPENSE_SCHEMA.schema["properties"]["expenses"]["items"]
        assert set(item["properties"]) == set(ExtractedExpense.model_fields)
        assert item["properties"]["category"]["enum"] == list(CATEGORIES)


class TestParse:
    def test_valid_reply(self) -> None:
        [parsed] = parse_expense_reply(reply(expense(amount="1,200.5")), today=TODAY)

        assert parsed.amount == Decimal("1200.50")
        assert (parsed.currency, parsed.category, parsed.date) == ("INR", "food", date(2026, 11, 13))

    def test_code_fence_is_tolerated(self) -> None:
        assert len(parse_expense_reply(f"```json\n{reply(expense())}\n```", today=TODAY)) == 1

    def test_no_expenses_is_an_empty_list(self) -> None:
        assert parse_expense_reply(reply(), today=TODAY) == []

    @pytest.mark.parametrize(
        ("content", "problem"),
        [
            ("", "empty"),
            ("Sure! You spent 250 on lunch.", "not valid JSON"),
            (reply(expense(amount="-250")), "amount"),
            (reply(expense(amount="0")), "amount"),
            (reply(expense(amount=250)), "amount"),  # a JSON number: floats are not money
            (reply(expense(amount="two hundred")), "amount"),
            (reply(expense(currency="rupees")), "currency"),
            (reply(expense(category="snacks")), "category"),
            (reply(expense(date="2026-11-15")), "future"),
            (reply(expense(date="2019-01-01")), "5 years"),
            (reply(expense(date="13/11/2026")), "date"),
            (reply(expense(tip="20")), "tip"),  # unknown field
            (json.dumps([expense()]), "expenses"),  # list instead of object
        ],
    )
    def test_invalid_replies_are_rejected_with_a_reason(self, content: str, problem: str) -> None:
        with pytest.raises(InvalidModelOutput) as excinfo:
            parse_expense_reply(content, today=TODAY)

        assert problem in excinfo.value.reason

    def test_reason_never_echoes_values(self) -> None:
        with pytest.raises(InvalidModelOutput) as excinfo:
            parse_expense_reply(reply(expense(amount="-4821", merchant="x" * 150)), today=TODAY)

        assert "4821" not in excinfo.value.reason and "xxxx" not in excinfo.value.reason


class TestExtract:
    async def test_sends_schema_and_message(self) -> None:
        fake = FakeProvider()
        fake.reply(reply(expense()))

        result = await extract_expenses(fake, "Spent 250 on lunch", today=TODAY)

        [call] = fake.calls
        assert call.response_schema is EXPENSE_SCHEMA
        assert [m.role for m in call.messages] == ["system", "user"]
        assert "Saturday, 2026-11-14" in (call.messages[0].content or "")
        assert call.messages[1].content == "Spent 250 on lunch"  # untrusted text stays in the user turn
        assert result.attempts == 1 and len(result.expenses) == 1

    async def test_invalid_output_is_repaired_once(self) -> None:
        fake = FakeProvider()
        fake.reply("Sure! Here you go: 250 for lunch")
        fake.reply(reply(expense()))

        result = await extract_expenses(fake, "Spent 250 on lunch", today=TODAY)

        assert result.attempts == 2
        repair = fake.calls[1].messages
        assert [m.role for m in repair] == ["system", "user", "assistant", "user"]
        assert "not valid JSON" in (repair[-1].content or "")
        assert (result.input_tokens, result.output_tokens) == (20, 10)  # both calls counted

    async def test_gives_up_after_one_repair(self) -> None:
        fake = FakeProvider()
        fake.reply("nope")
        fake.reply("still nope")

        with pytest.raises(ExtractionFailedError):
            await extract_expenses(fake, "Spent 250 on lunch", today=TODAY)

        assert len(fake.calls) == 2


class TestDefaults:
    def test_unstated_date_and_currency_are_filled_and_flagged(self) -> None:
        parsed = ExtractedExpense.model_validate(expense(currency=None, date=None))

        resolved = apply_defaults(parsed, today=TODAY, default_currency="INR")

        assert (resolved.currency, resolved.currency_assumed) == ("INR", True)
        assert (resolved.date, resolved.date_assumed) == (TODAY, True)
        assert resolved.missing == ()

    def test_stated_values_are_kept(self) -> None:
        parsed = ExtractedExpense.model_validate(expense(currency="USD"))

        resolved = apply_defaults(parsed, today=TODAY, default_currency="INR")

        assert (resolved.currency, resolved.currency_assumed, resolved.date_assumed) == ("USD", False, False)

    def test_missing_amount_is_reported_not_guessed(self) -> None:
        parsed = ExtractedExpense.model_validate(expense(amount=None))

        resolved = apply_defaults(parsed, today=TODAY, default_currency="INR")

        assert resolved.amount is None and resolved.missing == ("amount",)


@pytest.mark.usefixtures("clean_db")
class TestEndpoint:
    @pytest.fixture
    def fake(self, app: FastAPI) -> Iterator[FakeProvider]:
        provider = FakeProvider()
        app.dependency_overrides[provider_dependency] = lambda: provider
        yield provider
        app.dependency_overrides.clear()

    async def post(self, client: httpx.AsyncClient, text: str, token: str | None = None) -> httpx.Response:
        headers = bearer(token) if token else {}
        return await client.post("/api/v1/extract/expenses", json={"text": text}, headers=headers)

    async def test_returns_expenses_with_assumptions_flagged(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        fake.reply(reply(expense(), expense(amount="80", currency=None, merchant=None, category="transport", date=None)))

        response = await self.post(client, "250 lunch at Cafe Madras yesterday, 80 auto", token)

        assert response.status_code == 200
        body = response.json()
        first, second = body["expenses"]
        assert first["amount"] == "250.00" and first["currency_assumed"] is False
        assert second["amount"] == "80.00" and second["currency"] == "INR" and second["currency_assumed"] is True
        assert second["date_assumed"] is True and second["missing"] == []
        assert body["attempts"] == 1 and body["prompt_version"].startswith("expense-extract")

    async def test_requires_authentication(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        response = await self.post(client, "250 lunch")

        assert response.status_code == 401
        assert fake.calls == []

    @pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
    async def test_rejects_empty_or_oversized_text(self, client: httpx.AsyncClient, fake: FakeProvider, text: str) -> None:
        token = await token_for(client, "a@example.com")

        assert (await self.post(client, text, token)).status_code == 422
        assert fake.calls == []

    async def test_unreadable_output_is_a_502(self, client: httpx.AsyncClient, fake: FakeProvider) -> None:
        token = await token_for(client, "a@example.com")
        fake.reply("garbage")
        fake.reply("more garbage")

        response = await self.post(client, "250 lunch", token)

        assert response.status_code == 502
        assert response.json()["error"]["code"] == "extraction_failed"

    async def test_provider_outage_is_a_503(self, client: httpx.AsyncClient, app: FastAPI) -> None:
        token = await token_for(client, "a@example.com")
        app.dependency_overrides[provider_dependency] = lambda: FailingProvider(LLMUnavailableError("down"))

        response = await self.post(client, "250 lunch", token)

        assert response.status_code == 503
