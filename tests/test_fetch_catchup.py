"""An OpenAI outage must not silently lose a week of opportunities (2026-12-03).

The LLM steps (borderline filter, page/item validator, summarizer) swallow API
errors and degrade silently: borderline items are dropped, pages are treated as
irrelevant. From Nov 5 to Dec 3 2026 the OpenAI account was out of credits and
every weekly run still recorded ``fetch_history.success = 1``; with a fixed
"last Thursday noon" window, nothing posted in those weeks was ever re-evaluated.

Contract under test:
  * every swallowed OpenAI failure is tallied in ``src.llm_health``;
  * a run with any LLM failure is recorded as unsuccessful (with a reason);
  * the next run's window starts at the end of the last *successful* run
    (never later than the usual start, never more than MAX_CATCHUP_DAYS earlier).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from src import llm_health
from src.models import Opportunity as OppDC
from src.utils import MOUNTAIN_TZ
from web.models.fetch_history import FetchHistory


class _BrokenClient:
    """Stands in for ``OpenAI()`` when the account has no credits."""

    class chat:  # noqa: N801 — mimic the SDK attribute path
        class completions:  # noqa: N801
            @staticmethod
            def create(**kw):
                raise RuntimeError("429 insufficient_quota")


def _opp(score: float = 0.4) -> OppDC:
    return OppDC(
        source="grants_gov", source_id="X", title="Borderline grant",
        description="d", url="https://e.com/x", source_type="government",
        relevance_score=score,
    )


@pytest.fixture(autouse=True)
def _clean_tally():
    llm_health.reset()
    yield
    llm_health.reset()


# --- the tally ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_filter_failure_is_tallied():
    from src.filter.llm_filter import LLMFilter

    f = LLMFilter()
    f._client = _BrokenClient()
    assert await f.filter_borderline([_opp(0.4)]) == []  # dropped, as before
    assert llm_health.failures() == {"llm_filter": 1}


@pytest.mark.asyncio
async def test_summarizer_failure_is_tallied_and_falls_back():
    from src.summarizer import Summarizer

    s = Summarizer()
    s._client = _BrokenClient()
    assert await s.summarize(_opp()) == s._template_summary(_opp())
    assert llm_health.failures() == {"summarizer": 1}


def test_validator_failures_are_tallied():
    from src.fetcher.opportunity_validator import OpportunityValidator

    v = OpportunityValidator()
    v._client = _BrokenClient()
    assert v.classify_and_extract("t", "u", "L", [], "src") == ("irrelevant", [], [])
    assert v.validate_page_content("t", "u", "L", "src") == []
    assert v.validate_opportunity("T", "d", None, "u")[0] is True  # still fail-open
    assert llm_health.failures() == {"validator": 3}


def test_missing_client_counts_as_failure(monkeypatch):
    """No API key / SDK -> the filter silently uses keyword scores: still an outage."""
    from src.filter.llm_filter import LLMFilter

    f = LLMFilter()
    monkeypatch.setattr(f, "_get_client", lambda: None)
    import asyncio

    asyncio.run(f.evaluate(_opp()))
    assert llm_health.failures() == {"llm_filter": 1}


# --- the window ---------------------------------------------------------------

_DEFAULT = datetime(2026, 12, 3, 12, 0, tzinfo=MOUNTAIN_TZ)  # "last Thursday noon"


def _hist(end: datetime, ok: bool) -> FetchHistory:
    # Production stores MT wall-clock in SQLite (tz dropped): mirror that.
    end_naive = end.replace(tzinfo=None)
    return FetchHistory(
        source="all", fetch_window_start=end_naive - timedelta(days=7),
        fetch_window_end=end_naive, success=ok, count=0,
    )


@pytest.mark.asyncio
async def test_window_start_defaults_without_history(db_session):
    from web.services.fetch_runner import _resolve_window_start

    assert await _resolve_window_start(_DEFAULT) == _DEFAULT


@pytest.mark.asyncio
async def test_window_rewinds_to_end_of_last_successful_run(db_session):
    from web.services.fetch_runner import _resolve_window_start

    nov26 = datetime(2026, 11, 26, 12, 0, 3, tzinfo=MOUNTAIN_TZ)
    db_session.add_all([_hist(nov26, ok=True), _hist(_DEFAULT, ok=False)])
    await db_session.commit()

    start = await _resolve_window_start(_DEFAULT)
    assert start == nov26
    assert start.utcoffset() == timedelta(hours=-7)  # MST, real tz-aware value


@pytest.mark.asyncio
async def test_window_never_starts_later_than_default(db_session):
    """A healthy mid-week manual run must not shrink Thursday's 7-day window."""
    from web.services.fetch_runner import _resolve_window_start

    db_session.add(_hist(_DEFAULT + timedelta(days=5), ok=True))
    await db_session.commit()
    assert await _resolve_window_start(_DEFAULT) == _DEFAULT


@pytest.mark.asyncio
async def test_window_rewind_is_capped(db_session):
    from web.services.fetch_runner import MAX_CATCHUP_DAYS, _resolve_window_start

    db_session.add(_hist(_DEFAULT - timedelta(days=200), ok=True))
    await db_session.commit()
    assert await _resolve_window_start(_DEFAULT) == _DEFAULT - timedelta(days=MAX_CATCHUP_DAYS)


# --- run_fetch wiring -----------------------------------------------------------


async def _run_fetch_with(admin_user, filter_side_effect):
    from web.config import get_settings
    from web.services.fetch_runner import run_fetch

    get_settings().admin_email = admin_user.email
    with patch(
        "web.services.fetch_runner._collect_opportunities",
        new=AsyncMock(return_value=([], [], set())),
    ), patch(
        "web.services.fetch_runner._summarize_batch",
        new=AsyncMock(side_effect=lambda opps, model: opps),
    ), patch(
        "web.services.fetch_runner._filter_opps",
        new=AsyncMock(side_effect=filter_side_effect),
    ), patch("web.services.fetch_runner._synthesize_curated_opps", lambda cfg: []):
        return await run_fetch(now=datetime(2026, 12, 3, 12, 0, tzinfo=MOUNTAIN_TZ))


@pytest.mark.asyncio
async def test_run_with_llm_failures_is_recorded_unsuccessful(db_session, admin_user):
    def _filter(opps, **kw):
        llm_health.record_failure("llm_filter")
        llm_health.record_failure("llm_filter")
        return opps

    result = await _run_fetch_with(admin_user, _filter)

    assert result.llm_failures == {"llm_filter": 2}
    assert result.errors == []  # source errors stay separate (bootstrap logic uses them)
    [fh] = (await db_session.execute(select(FetchHistory))).scalars().all()
    assert fh.success is False
    assert "LLM unavailable" in fh.error_msg and "llm_filter=2" in fh.error_msg


@pytest.mark.asyncio
async def test_tally_is_reset_per_run(db_session, admin_user):
    llm_health.record_failure("llm_filter")  # left over from an earlier run in-process
    result = await _run_fetch_with(admin_user, lambda opps, **kw: opps)
    assert result.llm_failures == {}
    [fh] = (await db_session.execute(select(FetchHistory))).scalars().all()
    assert fh.success is True and fh.error_msg is None


@pytest.mark.asyncio
async def test_run_after_an_outage_uses_the_rewound_window(db_session, admin_user):
    nov26 = datetime(2026, 11, 26, 12, 0, 3, tzinfo=MOUNTAIN_TZ)
    db_session.add_all([_hist(nov26, ok=True), _hist(_DEFAULT, ok=False)])
    await db_session.commit()

    with patch("web.services.fetch_runner.last_thursday_noon_mt", return_value=_DEFAULT):
        await _run_fetch_with(admin_user, lambda opps, **kw: opps)

    newest = (
        await db_session.execute(select(FetchHistory).order_by(FetchHistory.id.desc()))
    ).scalars().first()
    assert newest.fetch_window_start.replace(tzinfo=None) == nov26.replace(tzinfo=None)
    assert newest.success is True
