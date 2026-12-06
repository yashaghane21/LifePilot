"""Client-facing errors shared by every LLM-backed endpoint."""

from app.ai.providers.base import LLMError
from app.core.errors import AppError


class AssistantUnavailableError(AppError):
    """Temporary: rate limited, timed out or provider down. The client may retry."""

    status_code = 503
    code = "assistant_unavailable"


class AssistantFailedError(AppError):
    """Not fixable by retrying (bad configuration, out of credit, unusable reply)."""

    status_code = 502
    code = "assistant_failed"


def to_client_error(exc: LLMError) -> AppError:
    # The provider already logged the details; the client gets a generic message.
    if exc.retryable:
        return AssistantUnavailableError("The assistant is busy right now. Please try again.")
    return AssistantFailedError("The assistant could not answer. Please try again later.")
