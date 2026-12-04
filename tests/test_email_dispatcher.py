"""Tests for web.services.email_dispatcher (Task 12).

Verify that ``dispatch_one_user`` and ``dispatch_due_users`` correctly:
  - skip users not due,
  - send to user + active broadcast list (not inactive recipients),
  - render an unsubscribe link only for broadcast copies (not the owner's),
  - write ``UserEmailDelivery`` rows in real mode but NOT in test mode,
  - skip already-delivered opportunities.
"""

from __future__ import annotations

import uuid as _uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from web.models.broadcast import BroadcastRecipient
from web.models.email_pref import UserEmailHistory, UserEmailPref
from web.models.opportunity import Opportunity, UserOpportunityScore
from web.models.user import User
from web.models.user_email_delivery import UserEmailDelivery
from web.services.email_dispatcher import dispatch_due_users, dispatch_one_user


@pytest.mark.asyncio
async def test_dispatch_skips_users_not_due(db_session):
    # No subscribed users → empty result list
    results = await dispatch_due_users(
        now=datetime(2026, 4, 16, 20, 0, tzinfo=timezone.utc)
    )
    assert results == []


@pytest.mark.asyncio
async def test_dispatch_one_user_sends_to_user_plus_active_broadcast_list(
    db_session, admin_user
):
    bcasts = [
        BroadcastRecipient(
            owner_user_id=admin_user.id,
            email="bcast1@x",
            name="B1",
            is_active=True,
            unsubscribe_token=str(_uuid.uuid4()),
        ),
        BroadcastRecipient(
            owner_user_id=admin_user.id,
            email="bcast2@x",
            name="B2",
            is_active=True,
            unsubscribe_token=str(_uuid.uuid4()),
        ),
        BroadcastRecipient(
            owner_user_id=admin_user.id,
            email="inactive@x",
            name="I",
            is_active=False,
            unsubscribe_token=str(_uuid.uuid4()),
        ),
    ]
    pref = UserEmailPref(
        user_id=admin_user.id,
        is_subscribed=True,
        frequency="weekly",
        day_of_week=3,
        time_of_day="20:00",
        min_relevance_score=0.3,
        last_sent_at=None,
    )
    opp = Opportunity(
        composite_id="nsf_X1",
        source="nsf",
        source_id="X1",
        title="ML Grant",
        description="d",
        url="https://e.com/1",
        source_type="government",
        summary="auto",
    )
    db_session.add_all(bcasts + [pref, opp])
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(
            user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.7
        )
    )
    await db_session.commit()

    # Each call captures (tuple-of-recipients, has-unsubscribe-link).
    sent_calls: list[tuple[tuple[str, ...], bool]] = []

    def _capture_send(self, recipients, subject, html_body):
        sent_calls.append((tuple(recipients), "unsubscribe" in (html_body or "").lower()))
        return True

    with patch(
        "web.services.email_dispatcher.HistoryGenerator"
    ) as mock_hg, patch("src.emailer.Emailer.send", new=_capture_send):
        mock_hg.return_value.generate.return_value = None
        results = await dispatch_one_user(admin_user.email, test_mode=False)

    assert len(results) == 1 and results[0].sent == 1
    # Two SMTP sends: owner + one batched broadcast (single email with all
    # active broadcast recipients in To:, matching legacy emailer pattern).
    assert len(sent_calls) == 2
    owner_call = next(c for c in sent_calls if c[0] == (admin_user.email,))
    broadcast_call = next(c for c in sent_calls if admin_user.email not in c[0])
    assert set(broadcast_call[0]) == {"bcast1@x", "bcast2@x"}
    assert "inactive@x" not in broadcast_call[0]
    # Neither owner nor broadcast carries unsubscribe (broadcast recipients
    # are managed manually via the broadcast_recipients table).
    assert owner_call[1] is False
    assert broadcast_call[1] is False


@pytest.mark.asyncio
async def test_dispatch_writes_user_email_deliveries(db_session, admin_user):
    pref = UserEmailPref(
        user_id=admin_user.id,
        is_subscribed=True,
        frequency="weekly",
        day_of_week=3,
        time_of_day="20:00",
        min_relevance_score=0.3,
    )
    opp = Opportunity(
        composite_id="nsf_Y1",
        source="nsf",
        source_id="Y1",
        title="T",
        description="d",
        url="https://e.com/y",
        source_type="government",
    )
    db_session.add_all([pref, opp])
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(
            user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.5
        )
    )
    await db_session.commit()

    with patch(
        "web.services.email_dispatcher.HistoryGenerator"
    ) as mock_hg, patch("src.emailer.Emailer.send", return_value=True):
        mock_hg.return_value.generate.return_value = None
        await dispatch_one_user(admin_user.email, test_mode=False)

    deliveries = (
        await db_session.execute(select(UserEmailDelivery))
    ).scalars().all()
    assert len(deliveries) == 1
    assert deliveries[0].opportunity_id == opp.id

    # UserEmailHistory recorded too
    history = (await db_session.execute(select(UserEmailHistory))).scalars().all()
    assert len(history) == 1
    assert history[0].opportunity_count == 1
    assert history[0].success is True


@pytest.mark.asyncio
async def test_dispatch_skips_already_delivered_opps(db_session, admin_user):
    pref = UserEmailPref(
        user_id=admin_user.id,
        is_subscribed=True,
        frequency="weekly",
        day_of_week=3,
        time_of_day="20:00",
        min_relevance_score=0.3,
    )
    opp = Opportunity(
        composite_id="nsf_Z1",
        source="nsf",
        source_id="Z1",
        title="T",
        description="d",
        url="https://e.com/z",
        source_type="government",
    )
    db_session.add_all([pref, opp])
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(
            user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.5
        )
    )
    db_session.add(UserEmailDelivery(user_id=admin_user.id, opportunity_id=opp.id))
    await db_session.commit()

    with patch(
        "web.services.email_dispatcher.HistoryGenerator"
    ) as mock_hg, patch("src.emailer.Emailer.send") as mock_send:
        mock_hg.return_value.generate.return_value = None
        result = await dispatch_one_user(admin_user.email, test_mode=False)

    assert result[0].sent == 0
    mock_send.assert_not_called()


@pytest.mark.asyncio
async def test_send_failure_logs_but_keeps_deliveries(db_session, admin_user):
    """With outbox pattern: deliveries persist even if SMTP fails. This is
    intentional — better to miss a notification than to spam every hour after
    a transient failure. The previous send-then-commit ordering left a hole
    where a successful send + failed commit caused hourly re-sends."""
    pref = UserEmailPref(
        user_id=admin_user.id,
        is_subscribed=True,
        frequency="weekly",
        day_of_week=3,
        time_of_day="20:00",
        min_relevance_score=0.3,
        last_sent_at=None,
    )
    opp = Opportunity(
        composite_id="nsf_FF",
        source="nsf",
        source_id="FF",
        title="T",
        description="d",
        url="https://e.com/ff",
        source_type="government",
    )
    db_session.add_all([pref, opp])
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(
            user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.5
        )
    )
    await db_session.commit()

    with patch("src.emailer.Emailer.send", return_value=False):  # SMTP failure
        result = await dispatch_one_user(admin_user.email, test_mode=False)

    assert result[0].success is False  # owner send did fail
    # Outbox already wrote the delivery row before attempting the send.
    deliveries = (
        await db_session.execute(select(UserEmailDelivery))
    ).scalars().all()
    assert len(deliveries) == 1
    # And advanced ``last_sent_at`` so the next cron tick won't immediately retry.
    # Drop the test session's identity-map cache — the dispatcher committed via
    # a separate async session that shares this engine, so the in-memory
    # ``UserEmailPref`` row in ``db_session`` still reflects the pre-dispatch
    # state without an explicit expire.
    pref_after = (
        await db_session.execute(
            select(UserEmailPref).where(UserEmailPref.user_id == admin_user.id)
        )
    ).scalar_one()
    await db_session.refresh(pref_after, attribute_names=["last_sent_at"])
    assert pref_after.last_sent_at is not None


@pytest.mark.asyncio
async def test_test_mode_does_not_write_deliveries(db_session, admin_user):
    pref = UserEmailPref(
        user_id=admin_user.id,
        is_subscribed=True,
        frequency="weekly",
        day_of_week=3,
        time_of_day="20:00",
        min_relevance_score=0.3,
    )
    opp = Opportunity(
        composite_id="nsf_W1",
        source="nsf",
        source_id="W1",
        title="T",
        description="d",
        url="https://e.com/w",
        source_type="government",
    )
    db_session.add_all([pref, opp])
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(
            user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.5
        )
    )
    await db_session.commit()

    with patch("src.emailer.Emailer.send", return_value=True):
        await dispatch_one_user(admin_user.email, test_mode=True)

    deliveries = (
        await db_session.execute(select(UserEmailDelivery))
    ).scalars().all()
    assert deliveries == []  # test mode does not persist


@pytest.mark.asyncio
async def test_opps_due_within_30_days_are_listed_only_under_upcoming_deadlines(
    db_session, admin_user
):
    """Too close to the deadline to write a proposal: remind, don't list as a new lead."""
    from datetime import date, timedelta

    def _due(days: int) -> str:
        return f"{(date.today() + timedelta(days=days)).isoformat()}T00:00:00+00:00"

    db_session.add(UserEmailPref(
        user_id=admin_user.id, is_subscribed=True, frequency="weekly", day_of_week=3,
        time_of_day="20:00", min_relevance_score=0.3, last_sent_at=None,
    ))
    soon = Opportunity(composite_id="g_soon", source="grants_gov", source_id="soon",
                       title="Closing Soon Grant", description="d", url="https://e.com/soon",
                       source_type="government", summary="soon summary", deadline=_due(9))
    later = Opportunity(composite_id="g_later", source="grants_gov", source_id="later",
                        title="Plenty Of Time Grant", description="d", url="https://e.com/later",
                        source_type="government", summary="later summary", deadline=_due(31))
    db_session.add_all([soon, later])
    await db_session.flush()
    db_session.add_all([
        UserOpportunityScore(user_id=admin_user.id, opportunity_id=o.id, relevance_score=0.7)
        for o in (soon, later)
    ])
    await db_session.commit()

    sent: list[tuple[str, str]] = []

    def _capture_send(self, recipients, subject, html_body):
        sent.append((subject, html_body))
        return True

    with patch("web.services.email_dispatcher.HistoryGenerator"), patch(
        "web.services.email_dispatcher._find_latest_admin_digest_for_today", return_value=None
    ), patch("src.emailer.Emailer.send", new=_capture_send):
        await dispatch_one_user(admin_user.email, test_mode=False)

    [(subject, html)] = sent
    main, upcoming = html.split("Upcoming Deadlines (Next 30 Days)")
    assert "Plenty Of Time Grant" in main and "Plenty Of Time Grant" not in upcoming
    assert "Closing Soon Grant" in upcoming and "Closing Soon Grant" not in main
    assert "(1 opportunity)" in subject
    delivered = (await db_session.execute(select(UserEmailDelivery.opportunity_id))).scalars()
    assert set(delivered) == {soon.id, later.id}  # reminded once, never re-listed later


# --- "Never email an empty digest" (user rule, 2026-12-03) -------------------

_FRI = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)  # Fri 11:00 MST, after Thu's slot


async def _weekly_pref(db_session, user, **kw):
    pref = UserEmailPref(
        user_id=user.id, is_subscribed=True, frequency="weekly", day_of_week=3,
        time_of_day="20:00", min_relevance_score=0.3, last_sent_at=None, **kw,
    )
    db_session.add(pref)
    await db_session.commit()
    return pref


async def _fresh_pref(db_session, user):
    pref = (
        await db_session.execute(select(UserEmailPref).where(UserEmailPref.user_id == user.id))
    ).scalar_one()
    await db_session.refresh(pref, attribute_names=["last_sent_at"])
    return pref


def _this_weeks_fetch(ok: bool = True):
    """The Thu 2026-12-03 12:00 MT fetch run (fetch_window_end = run start, MT wall clock)."""
    from web.models.fetch_history import FetchHistory

    return FetchHistory(
        source="all", fetch_window_start=datetime(2026, 11, 26, 12, 0),
        fetch_window_end=datetime(2026, 12, 3, 12, 0, 4), success=ok, count=0,
    )


@pytest.fixture
def no_fetch_running(tmp_path, monkeypatch):
    monkeypatch.setattr("web.cli.LOCK_PATH", tmp_path / ".fetch.lock")
    return tmp_path / ".fetch.lock"


@pytest.mark.asyncio
async def test_no_new_opportunities_skips_email_and_consumes_the_slot(
    db_session, admin_user, no_fetch_running
):
    """A due user with nothing new gets NO email. Once this week's fetch has
    succeeded, "nothing new" is final: the slot is closed so the hourly job stops
    re-checking (and can't fire off-schedule later in the week), one audit row
    explains the silence, and the history page is untouched."""
    from web.services.email_scheduler import get_users_due_for_email, snap_last_sent_to_slot

    await _weekly_pref(db_session, admin_user)
    db_session.add(_this_weeks_fetch(ok=True))
    await db_session.commit()

    with patch("web.services.email_dispatcher.HistoryGenerator") as mock_hg, patch(
        "src.emailer.Emailer.send"
    ) as mock_send:
        results = await dispatch_due_users(now=_FRI)

    mock_send.assert_not_called()
    mock_hg.assert_not_called()  # nothing emailed -> nothing to republish
    [res] = results
    assert (res.sent, res.success, res.skipped) == (0, True, True)

    assert (await db_session.execute(select(UserEmailDelivery))).scalars().all() == []
    [hist] = (await db_session.execute(select(UserEmailHistory))).scalars().all()
    assert hist.opportunity_count == 0 and hist.success is True
    assert hist.error_msg.startswith("skipped: no new opportunities")

    pref = await _fresh_pref(db_session, admin_user)
    expected = snap_last_sent_to_slot(pref, _FRI)  # Thu 2026-12-03 20:00 MST
    assert expected == datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
    assert pref.last_sent_at.replace(tzinfo=None) == expected.replace(tzinfo=None)
    # Slot consumed: an hour later the user is no longer due.
    later = expected + timedelta(hours=1)
    assert await get_users_due_for_email(db_session, now=later) == []


@pytest.mark.asyncio
async def test_reminder_only_digest_is_not_emailed(db_session, admin_user):
    """Only a closing-soon item (Upcoming Deadlines) and zero new listings ->
    the digest would read "0 new opportunities", so it is not sent. The
    reminder stays undelivered and rolls into the next non-empty digest."""
    from datetime import date, timedelta

    await _weekly_pref(db_session, admin_user)
    soon = Opportunity(
        composite_id="g_soon2", source="grants_gov", source_id="soon2", title="Closing Soon",
        description="d", url="https://e.com/soon2", source_type="government",
        deadline=f"{(date.today() + timedelta(days=9)).isoformat()}T00:00:00+00:00",
    )
    db_session.add(soon)
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(user_id=admin_user.id, opportunity_id=soon.id, relevance_score=0.7)
    )
    await db_session.commit()

    with patch("web.services.email_dispatcher.HistoryGenerator"), patch(
        "src.emailer.Emailer.send"
    ) as mock_send:
        [res] = await dispatch_one_user(admin_user.email, test_mode=False)

    mock_send.assert_not_called()
    assert res.skipped is True and res.sent == 0
    assert (await db_session.execute(select(UserEmailDelivery))).scalars().all() == []


@pytest.mark.asyncio
async def test_test_mode_skip_writes_nothing(db_session, admin_user):
    await _weekly_pref(db_session, admin_user)
    with patch("src.emailer.Emailer.send") as mock_send:
        [res] = await dispatch_one_user(admin_user.email, test_mode=True)
    mock_send.assert_not_called()
    assert res.skipped is True
    assert (await db_session.execute(select(UserEmailHistory))).scalars().all() == []
    assert (await _fresh_pref(db_session, admin_user)).last_sent_at is None


@pytest.mark.asyncio
async def test_a_real_send_is_not_marked_skipped(db_session, admin_user):
    await _weekly_pref(db_session, admin_user)
    opp = Opportunity(
        composite_id="nsf_NEW", source="nsf", source_id="NEW", title="New Grant",
        description="d", url="https://e.com/new", source_type="government",
    )
    db_session.add(opp)
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.7)
    )
    await db_session.commit()

    with patch("web.services.email_dispatcher.HistoryGenerator") as mock_hg, patch(
        "web.services.email_dispatcher._find_latest_admin_digest_for_today", return_value=None
    ), patch("src.emailer.Emailer.send", return_value=True) as mock_send:
        mock_hg.return_value.generate.return_value = None
        [res] = await dispatch_one_user(admin_user.email, test_mode=False)

    assert mock_send.call_count == 1
    assert (res.sent, res.skipped) == (1, False)


async def _assert_deferred(db_session, admin_user):
    """Deferred skip: no email, no writes, and the user is still due next hour."""
    from web.services.email_scheduler import get_users_due_for_email

    with patch("web.services.email_dispatcher.HistoryGenerator"), patch(
        "src.emailer.Emailer.send"
    ) as mock_send:
        [res] = await dispatch_due_users(now=_FRI)
    mock_send.assert_not_called()
    assert res.skipped is True and res.sent == 0
    assert (await db_session.execute(select(UserEmailHistory))).scalars().all() == []
    assert (await _fresh_pref(db_session, admin_user)).last_sent_at is None
    still_due = await get_users_due_for_email(db_session, now=_FRI + timedelta(hours=1))
    assert [u.id for u in still_due] == [admin_user.id]


@pytest.mark.asyncio
async def test_skip_is_deferred_until_this_weeks_fetch_has_run(
    db_session, admin_user, no_fetch_running
):
    """Mac asleep through Thursday: on wake launchd fires the email job before the
    fetch finishes. 0 rows then means "not fetched yet", NOT "nothing new"; closing
    the slot here would hold the whole week's digest for 7 days."""
    await _weekly_pref(db_session, admin_user)
    await _assert_deferred(db_session, admin_user)


@pytest.mark.asyncio
async def test_skip_is_deferred_when_this_weeks_fetch_failed(
    db_session, admin_user, no_fetch_running
):
    """LLM down (e.g. no OpenAI credits): "nothing new" can't be trusted, so keep the
    week open; a recovery re-fetch after fixing the cause still gets a digest out."""
    await _weekly_pref(db_session, admin_user)
    db_session.add(_this_weeks_fetch(ok=False))
    await db_session.commit()
    await _assert_deferred(db_session, admin_user)


@pytest.mark.asyncio
async def test_skip_is_deferred_while_a_fetch_is_running(
    db_session, admin_user, no_fetch_running
):
    import os

    await _weekly_pref(db_session, admin_user)
    db_session.add(_this_weeks_fetch(ok=True))
    await db_session.commit()
    no_fetch_running.write_text(str(os.getpid()))  # a live holder: e.g. a recovery re-run
    await _assert_deferred(db_session, admin_user)


@pytest.mark.asyncio
async def test_stale_zero_preview_is_never_mailed_when_there_is_news(
    db_session, admin_user, tmp_path
):
    """The admin path mails the noon preview verbatim, but only if its headline
    count matches what is being delivered; a stale "0 new" placeholder is replaced
    by a fresh render (no '0 new opportunities' email with phantom deliveries)."""
    from web.config import get_settings

    get_settings().admin_email = admin_user.email
    await _weekly_pref(db_session, admin_user)
    opp = Opportunity(
        composite_id="nsf_LATE", source="nsf", source_id="LATE", title="Late Arrival Grant",
        description="d", url="https://e.com/late", source_type="government",
    )
    db_session.add(opp)
    await db_session.flush()
    db_session.add(
        UserOpportunityScore(user_id=admin_user.id, opportunity_id=opp.id, relevance_score=0.7)
    )
    await db_session.commit()

    stale = tmp_path / "digest_20261203_121118.html"
    stale.write_text("<div class='count'>0 new opportunities this week</div>")
    good = tmp_path / "digest_20261203_150000.html"
    good.write_text("<div class='count'>1 new opportunity this week</div> REVIEWED")

    for preview, expect_verbatim in ((stale, False), (good, True)):
        sent = []
        with patch("web.services.email_dispatcher.HistoryGenerator"), patch(
            "web.services.email_dispatcher._find_latest_admin_digest_for_today",
            return_value=preview,
        ), patch(
            "src.emailer.Emailer.send",
            new=lambda self, recipients, subject, html_body: sent.append(html_body) or True,
        ):
            await dispatch_one_user(admin_user.email, test_mode=True)
        [html] = sent
        assert (html == preview.read_text()) is expect_verbatim
        if not expect_verbatim:
            assert "Late Arrival Grant" in html and "0 new opportunities" not in html
