"""The one place that decides which LLM provider the app talks to."""

from functools import cache
from typing import Annotated

from fastapi import Depends

from app.ai.errors import AssistantFailedError
from app.ai.providers.base import LLMAuthError, LLMError, LLMProvider
from app.ai.providers.fake import FakeProvider
from app.ai.providers.openrouter import OpenRouterProvider
from app.core.config import get_settings


@cache
def get_llm_provider() -> LLMProvider:
    """Process-wide provider (it owns a pooled HTTP client). Use as a FastAPI dependency."""
    settings = get_settings()
    if settings.llm_provider == "fake":
        return FakeProvider()
    if settings.openrouter_api_key is None:
        raise LLMAuthError("OPENROUTER_API_KEY is not set")
    return OpenRouterProvider(
        api_key=settings.openrouter_api_key.get_secret_value(),
        default_model=settings.llm_model,
        timeout_seconds=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        app_url=settings.web_app_url,
    )


def provider_dependency() -> LLMProvider:
    """FastAPI dependency for every LLM-backed endpoint. Tests override it with a FakeProvider."""
    try:
        return get_llm_provider()
    except LLMError as exc:  # e.g. OPENROUTER_API_KEY not set
        raise AssistantFailedError("The assistant is not configured.") from exc


LLMProviderDep = Annotated[LLMProvider, Depends(provider_dependency)]


async def close_llm_provider() -> None:
    """Called on app shutdown to close the provider's connection pool."""
    if get_llm_provider.cache_info().currsize:
        await get_llm_provider().aclose()
        get_llm_provider.cache_clear()
