"""Expense categories. Business vocabulary, so it lives here; the AI layer imports it."""

from typing import Literal

CATEGORIES = (
    "food",
    "groceries",
    "transport",
    "shopping",
    "bills",
    "rent",
    "health",
    "entertainment",
    "education",
    "travel",
    "personal_care",
    "gifts",
    "other",
)
Category = Literal[CATEGORIES]  # type: ignore[valid-type]
