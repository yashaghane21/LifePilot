from datetime import date
from decimal import Decimal

from fastapi import APIRouter

from app.ai.chat.router import ChatProvider
from app.ai.chat.service import COST_QUANTUM, AssistantFailedError, to_client_error
from app.ai.extraction.expenses import ExtractionFailedError, apply_defaults, extract_expenses
from app.ai.extraction.schemas import ExpenseOut, ExtractExpensesRequest, ExtractExpensesResponse
from app.ai.providers.base import LLMError
from app.core.config import get_settings
from app.modules.auth.dependencies import CurrentUser

router = APIRouter(prefix="/extract", tags=["extraction"])


class ExtractionUnreadableError(AssistantFailedError):
    code = "extraction_failed"


@router.post("/expenses", response_model=ExtractExpensesResponse)
async def extract_expenses_endpoint(
    # `user` is unused but required: only signed-in users may spend tokens.
    body: ExtractExpensesRequest, user: CurrentUser, provider: ChatProvider
) -> ExtractExpensesResponse:
    """Read expenses out of a free-text message, e.g. "spent 250 on lunch at Cafe Madras".

    Nothing is saved: the result is for the user to review. An empty list means the message
    described no completed expense.
    """
    today = date.today()
    try:
        extraction = await extract_expenses(provider, body.text, today=today)
    except LLMError as exc:
        raise to_client_error(exc) from exc
    except ExtractionFailedError as exc:
        raise ExtractionUnreadableError("Couldn't read expenses from that message. Try rephrasing it.") from exc

    default_currency = get_settings().default_currency
    resolved = [apply_defaults(e, today=today, default_currency=default_currency) for e in extraction.expenses]
    return ExtractExpensesResponse(
        expenses=[
            ExpenseOut(
                amount=r.amount,
                currency=r.currency,
                currency_assumed=r.currency_assumed,
                category=r.category,
                merchant=r.merchant,
                description=r.description,
                date=r.date,
                date_assumed=r.date_assumed,
                missing=list(r.missing),
            )
            for r in resolved
        ],
        model=extraction.model,
        prompt_version=extraction.prompt_version,
        attempts=extraction.attempts,
        input_tokens=extraction.input_tokens,
        output_tokens=extraction.output_tokens,
        cost_usd=Decimal(str(extraction.cost_usd)).quantize(COST_QUANTUM) if extraction.cost_usd is not None else None,
        latency_ms=round(extraction.latency_ms),
    )
