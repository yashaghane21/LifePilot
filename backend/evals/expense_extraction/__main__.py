"""Expense-extraction eval: run labelled cases against the real model and score the results.

    cd backend
    python -m evals.expense_extraction                       # the model from LLM_MODEL
    python -m evals.expense_extraction --model anthropic/claude-haiku-5.5
    python -m evals.expense_extraction --only hinglish,two-expenses

Spends real tokens. Cases are synthetic: never put real personal data in cases.jsonl.
Results are saved under evals/results/ so runs can be compared over time.
"""

import argparse
import asyncio
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.ai.extraction.expenses import ExtractedExpense, ExtractionFailedError, extract_expenses
from app.ai.prompts.extraction import EXPENSE_PROMPT_VERSION
from app.ai.providers.base import LLMError
from app.ai.providers.factory import close_llm_provider, get_llm_provider

HERE = Path(__file__).parent
RESULTS_DIR = HERE.parent / "results"
# Fixed "today", so relative dates in the cases ("yesterday", "last Tuesday") have one right answer.
TODAY = date(2026, 11, 14)
FIELDS = ("amount", "currency", "category", "merchant", "date")


@dataclass
class CaseResult:
    id: str
    status: str  # "pass" | "fail" | "invalid" (unparseable after repair) | "error" (provider failure)
    attempts: int = 0
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    # field -> [correct, total] over the expected expenses of this case
    fields: dict[str, list[int]] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def _merchant_key(value: str | None) -> str | None:
    return re.sub(r"[^a-z0-9]", "", value.lower()) if value else None


def _field_matches(name: str, expected: Any, got: ExtractedExpense) -> bool:
    if name == "amount":
        return got.amount == (Decimal(expected) if expected is not None else None)
    if name == "category":
        return got.category in expected
    if name == "merchant":
        return _merchant_key(got.merchant) == _merchant_key(expected)
    if name == "date":
        return (got.date.isoformat() if got.date else None) == expected
    return getattr(got, name) == expected


def _shown(name: str, got: ExtractedExpense) -> str:
    value = getattr(got, name)
    return str(value) if value is not None else "null"


def score(case: dict[str, Any], expenses: list[ExtractedExpense], result: CaseResult) -> None:
    expected: list[dict[str, Any]] = case["expected"]
    result.fields = {name: [0, len(expected)] for name in FIELDS}
    if len(expenses) != len(expected):
        result.problems.append(f"found {len(expenses)} expense(s), expected {len(expected)}")
    else:
        for index, (want, got) in enumerate(zip(expected, expenses, strict=True)):
            for name in FIELDS:
                if _field_matches(name, want[name], got):
                    result.fields[name][0] += 1
                else:
                    result.problems.append(f"#{index + 1} {name}: got {_shown(name, got)}, expected {want[name]}")
    result.status = "fail" if result.problems else "pass"


async def run_case(case: dict[str, Any], model: str | None, gate: asyncio.Semaphore) -> CaseResult:
    result = CaseResult(id=case["id"], status="error")
    async with gate:
        try:
            extraction = await extract_expenses(get_llm_provider(), case["text"], today=TODAY, model=model)
        except ExtractionFailedError:
            result.status, result.attempts = "invalid", 2
            result.problems.append("output still invalid after repair")
            return result
        except LLMError as exc:
            result.problems.append(f"provider error: {type(exc).__name__}")
            return result
    result.attempts = extraction.attempts
    result.latency_ms = extraction.latency_ms
    result.input_tokens, result.output_tokens = extraction.input_tokens, extraction.output_tokens
    result.cost_usd = extraction.cost_usd
    score(case, extraction.expenses, result)
    return result


def summarise(results: list[CaseResult], cases: list[dict[str, Any]]) -> dict[str, Any]:
    answered = [r for r in results if r.status in ("pass", "fail")]
    by_id = {c["id"]: c for c in cases}
    field_totals = {name: [0, 0] for name in FIELDS}
    for r in answered:
        for name, (correct, total) in r.fields.items():
            field_totals[name][0] += correct
            field_totals[name][1] += total
    # Only cases the model actually answered count towards quality metrics.
    negatives = [r for r in answered if not by_id[r.id]["expected"]]
    costs = [r.cost_usd for r in results if r.cost_usd is not None]
    latencies = sorted(r.latency_ms for r in answered)
    return {
        # A run with provider errors measured the provider, not the model: don't trust its numbers.
        "complete": all(r.status != "error" for r in results),
        "cases": len(results),
        "passed": sum(r.status == "pass" for r in results),
        "valid_first_try": sum(r.attempts == 1 for r in answered),
        "repaired": sum(r.attempts == 2 for r in answered),
        "invalid": sum(r.status == "invalid" for r in results),
        "provider_errors": sum(r.status == "error" for r in results),
        "field_accuracy": {
            name: round(correct / total, 3) if total else None for name, (correct, total) in field_totals.items()
        },
        "non_expenses_rejected": f"{sum(r.status == 'pass' for r in negatives)}/{len(negatives)}",
        "latency_ms_median": round(latencies[len(latencies) // 2]) if latencies else None,
        "latency_ms_max": round(latencies[-1]) if latencies else None,
        "tokens_in": sum(r.input_tokens for r in results),
        "tokens_out": sum(r.output_tokens for r in results),
        "cost_usd": round(sum(costs), 6) if costs else None,
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description="Run the expense-extraction eval against the real model.")
    parser.add_argument("--model", help="OpenRouter model id (default: LLM_MODEL from .env)")
    parser.add_argument("--only", help="comma-separated case ids")
    parser.add_argument("--concurrency", type=int, default=2, help="parallel requests (keep low on free models)")
    args = parser.parse_args()

    cases = [json.loads(line) for line in (HERE / "cases.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    model = args.model or get_llm_provider().default_model
    print(f"Expense extraction eval · {len(cases)} cases · model {model} · prompt {EXPENSE_PROMPT_VERSION}\n")

    started = time.perf_counter()
    gate = asyncio.Semaphore(args.concurrency)
    try:
        results = await asyncio.gather(*(run_case(c, args.model, gate) for c in cases))
    finally:
        await close_llm_provider()

    marks = {"pass": "PASS", "fail": "FAIL", "invalid": "BAD ", "error": "ERR "}
    for r in results:
        print(f"{marks[r.status]}  {r.id:<24} {r.latency_ms / 1000:5.1f}s  attempts={r.attempts}")
        for problem in r.problems:
            print(f"        - {problem}")

    summary = summarise(results, cases)
    if not summary["complete"]:
        print(
            f"\n*** INCOMPLETE RUN: {summary['provider_errors']} case(s) failed at the provider (e.g. rate limit). "
            "Accuracy below covers only answered cases; do not compare it with other runs. ***"
        )
    print(f"\nPassed {summary['passed']}/{summary['cases']} cases in {time.perf_counter() - started:.0f}s")
    print(
        f"JSON valid first try: {summary['valid_first_try']} · repaired: {summary['repaired']} · "
        f"invalid: {summary['invalid']} · provider errors: {summary['provider_errors']}"
    )
    print("Field accuracy: " + ", ".join(f"{k} {v:.0%}" for k, v in summary["field_accuracy"].items() if v is not None))
    print(f"Non-expenses correctly rejected: {summary['non_expenses_rejected']}")
    print(
        f"Latency median {summary['latency_ms_median']} ms, max {summary['latency_ms_max']} ms · "
        f"tokens {summary['tokens_in']} in / {summary['tokens_out']} out · cost ${summary['cost_usd']}"
    )

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    suffix = "" if summary["complete"] else "-INCOMPLETE"
    out = RESULTS_DIR / f"expense_extraction-{stamp}{suffix}-{re.sub(r'[^A-Za-z0-9.-]+', '_', model)}.json"
    out.write_text(
        json.dumps(
            {"model": model, "prompt_version": EXPENSE_PROMPT_VERSION, "today": TODAY.isoformat(),
             "summary": summary, "results": [asdict(r) for r in results]},
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved {out.relative_to(HERE.parent.parent)}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(asyncio.run(main()))
