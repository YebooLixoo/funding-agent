"""Run-scoped tally of OpenAI calls that failed and were silently degraded.

The LLM steps (``src.filter.llm_filter``, ``src.fetcher.opportunity_validator``,
``src.summarizer``) catch API errors and fall back: borderline items are dropped,
scraped pages are treated as irrelevant, summaries become templates. That keeps a
run alive, but it hid a five-week OpenAI outage (account out of credits,
2026-11-05 .. 2026-12-03) behind ``fetch_history.success = 1``. Every fallback now
records itself here; ``web.services.fetch_runner.run_fetch`` resets the tally at
the start of a run and reads it at the end, and ``web.cli fetch`` emails the
operator an alert (``web.services.alerts``) whenever it is non-empty.
"""

from __future__ import annotations

from collections import Counter

NO_CLIENT = "OpenAI client unavailable (is OPENAI_API_KEY set?)"

_failures: Counter[str] = Counter()
_last_error: str | None = None


def reset() -> None:
    global _last_error
    _failures.clear()
    _last_error = None


def record_failure(component: str, error: BaseException | str | None = None) -> None:
    """Count one degraded call; keep the latest error text for the operator alert."""
    global _last_error
    _failures[component] += 1
    if error is not None:
        text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else error
        _last_error = text[:500]


def failures() -> dict[str, int]:
    """Failed-call counts by component since the last ``reset()``."""
    return dict(_failures)


def last_error() -> str | None:
    """Text of the most recent failure since the last ``reset()`` (None if unknown)."""
    return _last_error
