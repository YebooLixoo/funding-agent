"""Per-user digest dispatch (Task 12).

Orchestrates one round of due-user digest sends. Per user we:
  1. Pull scored, undismissed opportunities above their min_relevance_score.
  2. Filter out anything already in ``user_email_deliveries`` for that user.
  3. Expand recipients to ``user.email`` plus the user's *active* broadcast
     list. The owner's own copy gets no unsubscribe link; broadcast copies
     each carry their personal token.
  4. Send via SMTP, write ``UserEmailDelivery`` + ``UserEmailHistory``,
     update ``UserEmailPref.last_sent_at``.

Multi-session boundary contract (mirrors ``fetch_runner``):
  * One short async session for "fetch users due".
  * One short async session per user for the dispatch + writes.
  * One short async session for the static history regeneration query
    (admin-only, runs after all users are processed).

This contract is what makes ``tests/conftest.py``'s ``async_session``
monkeypatch work — every session opens via the patched factory and shares
the in-memory engine with the test's ``db_session`` fixture.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from src.emailer import Emailer
from src.history_generator import HistoryGenerator
from web.config import get_settings
from web.database import async_session
from web.models.broadcast import BroadcastRecipient
from web.models.email_pref import UserEmailHistory, UserEmailPref
from web.models.fetch_history import FetchHistory
from web.models.opportunity import Opportunity, UserOpportunityScore
from web.models.user import User
from web.models.user_email_delivery import UserEmailDelivery
from web.services.email_compose_adapter import group_by_source_type
from web.services.email_scheduler import (
    _to_local,
    get_undelivered_opportunity_ids,
    get_users_due_for_email,
    snap_last_sent_to_slot,
)
from web.services.history_data_source import (
    PlatformDBSource,
    fetch_admin_emailed_opportunities,
)

logger = logging.getLogger(__name__)


def _find_latest_admin_digest_for_today():
    """Locate today's most-recent admin preview file in outputs/digests/.

    Returns ``Path`` or ``None``. The 8 PM admin dispatch prefers to send
    this file verbatim (matching what the operator reviewed at noon) instead
    of re-rendering against the DB at send time. Only invoked for the admin
    user; non-admin users fall through to fresh render.

    Naming convention: ``outputs/digests/digest_YYYYMMDD_HHMMSS.html``.
    Lexicographic sort works because the timestamp is zero-padded.
    """
    from pathlib import Path
    today = date.today().strftime("%Y%m%d")
    files = sorted(Path("outputs/digests").glob(f"digest_{today}_*.html"))
    return files[-1] if files else None


def _drop_expired(rows):
    """Filter out opportunities whose deadline is strictly before today.

    Opportunities with no deadline (rolling submissions, BAAs) are kept.
    ``deadline`` is stored as an ISO-prefixed string (e.g.
    ``'2026-04-15T00:00:00+00:00'``); slicing the leading 10 chars gives a
    lexicographically-sortable date.
    """
    today = date.today().isoformat()
    keep = []
    for opp, score in rows:
        d = (opp.deadline or "").strip()
        if not d or d[:10] >= today:
            keep.append((opp, score))
    return keep


_UPCOMING_DAYS = 30


def _due_within(opp, days: int = _UPCOMING_DAYS) -> bool:
    """True if ``opp``'s deadline lands between today and ``days`` days from now."""
    from datetime import timedelta
    d = (opp.deadline or "").strip()
    today = date.today()
    return bool(d) and today.isoformat() <= d[:10] <= (today + timedelta(days=days)).isoformat()


def _listed_rows(rows):
    """Rows for the main digest sections: everything NOT due within the upcoming window.

    Less than a month is too little time to write a proposal, so those
    opportunities appear only under "Upcoming Deadlines" as a reminder. They
    are still delivered (marked sent), so they never resurface as new leads.
    """
    return [(opp, score) for opp, score in rows if not _due_within(opp)]


def _build_upcoming_deadlines(rows, *, days: int = _UPCOMING_DAYS):
    """Surface opportunities whose deadline lands within the next ``days`` days.

    Used by the digest's "Upcoming Deadlines" sidebar section. Returns a list
    of dicts shaped for the Jinja template (the keys mirror what the template
    pulls from each opportunity row).
    """
    upcoming = []
    for opp, _score in rows:
        if _due_within(opp, days):
            upcoming.append({
                "title": opp.title,
                "deadline": opp.deadline,
                "url": opp.url,
                "source": opp.source,
                "funding_amount": opp.funding_amount,
            })
    upcoming.sort(key=lambda r: r["deadline"][:10])
    return upcoming


@dataclass
class DispatchResult:
    user_id: Any
    sent: int
    success: bool
    # Due, but 0 new opportunities -> intentionally NOT emailed (see _skip_empty_digest).
    skipped: bool = False


# --- Public entry points ---------------------------------------------------


async def dispatch_due_users(now: datetime | None = None) -> list[DispatchResult]:
    """Dispatch a digest to every user whose schedule slot has fired.

    After all users are processed, regenerate the static history page IFF the
    admin user was among them (the static page mirrors the admin's delivery
    log, so other users' sends don't change it).
    """
    settings = get_settings()
    now_dt = now or datetime.now(timezone.utc)

    async with async_session() as s:
        users = await get_users_due_for_email(s, now=now_dt)

    results: list[DispatchResult] = []
    admin_success = False
    for user in users:
        async with async_session() as s:
            # _dispatch_one owns its commit (outbox-before-send pattern).
            res = await _dispatch_one(
                s, user, settings, test_mode=False, now=now_dt, scheduled=True
            )
        results.append(res)
        # Only re-render the static admin history if the admin's own send
        # actually succeeded. A failed admin send must NOT cause us to publish
        # a stale-page; the deliveries table is the source of truth for the
        # "what got emailed" log. A skipped (empty) digest changes nothing.
        if user.email == settings.admin_email and res.success and res.sent:
            admin_success = True

    if admin_success:
        await _regenerate_admin_history(settings)

    return results


async def dispatch_one_user(
    user_email: str, *, test_mode: bool = False
) -> list[DispatchResult]:
    """Dispatch to a single user (manual CLI/API trigger).

    In ``test_mode`` we skip the broadcast list and roll back instead of
    committing — useful for "preview my next digest" flows that should not
    permanently mark opportunities as delivered.
    """
    settings = get_settings()
    async with async_session() as s:
        user = (
            await s.execute(
                select(User).where(
                    User.email == user_email, User.is_active.is_(True)
                )
            )
        ).scalar_one()
        # _dispatch_one owns its own commit in real mode (outbox-before-send).
        # In test_mode it writes nothing and we roll back for safety.
        res = await _dispatch_one(s, user, settings, test_mode=test_mode)
        if test_mode:
            await s.rollback()

    if not test_mode and user.email == settings.admin_email and res.success and res.sent:
        await _regenerate_admin_history(settings)
    return [res]


# --- Internal helpers ------------------------------------------------------


async def _dispatch_one(
    s, user, settings, *, test_mode: bool, now: datetime | None = None,
    scheduled: bool = False,
) -> DispatchResult:
    """Outbox-pattern dispatch: persist deliveries BEFORE sending.

    The previous order (send → commit) had a hole: if commit failed after a
    successful SMTP send, no delivery rows persisted and the next hourly run
    re-sent the same opportunities. We now write ``UserEmailDelivery`` +
    ``UserEmailHistory`` + advance ``pref.last_sent_at`` and commit FIRST,
    then send. If send fails we log it; the trade-off is "miss a notification
    once" rather than "spam every hour after a transient SMTP blip".
    """
    pref = (
        await s.execute(
            select(UserEmailPref).where(UserEmailPref.user_id == user.id)
        )
    ).scalar_one_or_none()
    if pref is None or not pref.is_subscribed:
        return DispatchResult(user.id, 0, True)

    rows = (
        await s.execute(
            select(Opportunity, UserOpportunityScore)
            .join(
                UserOpportunityScore,
                UserOpportunityScore.opportunity_id == Opportunity.id,
            )
            .where(
                UserOpportunityScore.user_id == user.id,
                UserOpportunityScore.relevance_score >= pref.min_relevance_score,
                UserOpportunityScore.is_dismissed.is_(False),
            )
        )
    ).all()
    candidate_ids = [opp.id for opp, _score in rows]
    new_ids = set(
        await get_undelivered_opportunity_ids(s, user.id, candidate_ids)
    )
    rows_to_send = [(opp, score) for opp, score in rows if opp.id in new_ids]
    rows_to_send = _drop_expired(rows_to_send)
    new_ids = {opp.id for opp, _ in rows_to_send}

    listed = _listed_rows(rows_to_send)
    if not listed:
        return await _skip_empty_digest(
            s, user, pref, test_mode=test_mode, now=now, scheduled=scheduled,
            held_reminders=len(rows_to_send),
        )
    grouped = group_by_source_type(listed)

    # In test mode we deliberately omit the broadcast list — it's a "preview
    # what I'd get" flow, not a real broadcast.
    bcasts = (
        []
        if test_mode
        else (
            await s.execute(
                select(BroadcastRecipient).where(
                    BroadcastRecipient.owner_user_id == user.id,
                    BroadcastRecipient.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )

    # --- OUTBOX: persist intent BEFORE sending. -----------------------------
    # If commit fails here, send is never attempted and the next run will
    # naturally retry. If commit succeeds and the subsequent send fails, the
    # user misses one notification — accepted as the lesser evil vs. hourly
    # re-spam after a transient SMTP error.
    if not test_mode:
        for opp_id in new_ids:
            s.add(UserEmailDelivery(user_id=user.id, opportunity_id=opp_id))
        s.add(
            UserEmailHistory(
                user_id=user.id,
                sent_at=datetime.now(timezone.utc),
                opportunity_count=len(new_ids),
                opportunity_ids=[str(i) for i in new_ids],
                success=True,  # optimistic; failure is logged below
            )
        )
        pref.last_sent_at = snap_last_sent_to_slot(pref, now)
        await s.commit()

    # --- NOW send. Failures are logged but do NOT roll back the outbox. -----
    emailer = Emailer(
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        use_tls=True,
        archive_dir="outputs/digests",
    )
    date_str = datetime.now().strftime("%B %d, %Y")
    history_url = settings.history_url or None

    compose_kwargs = dict(
        government_opps=grouped.get("government_opps", []),
        industry_opps=grouped.get("industry_opps", []),
        university_opps=grouped.get("university_opps", []),
        compute_opps=grouped.get("compute_opps", []),
        upcoming_deadlines=_build_upcoming_deadlines(rows_to_send),
        date_str=date_str,
        history_url=history_url,
        app_base_url=settings.app_base_url or None,
    )

    n = len(listed)  # matches the body's "N new opportunities this week"
    subject = (
        f"Funding Digest: {date_str} "
        f"({n} opportunit{'y' if n == 1 else 'ies'})"
    )

    owner_success: bool | None = None
    broadcast_success_count = 0
    broadcast_failure_count = 0

    # If this is the admin user and a noon preview file exists for today,
    # send THAT file verbatim — the operator reviewed it after the noon
    # fetch and expects byte-identical content at 20:00. Otherwise (no
    # file, or non-admin user) fall through to a fresh DB-rendered HTML.
    canonical_html: str | None = None
    if user.email == settings.admin_email:
        preview_path = _find_latest_admin_digest_for_today()
        if preview_path is not None:
            try:
                canonical_html = preview_path.read_text(encoding="utf-8")
                shown = _preview_listed_count(canonical_html)
                if shown is not None and shown != len(listed):
                    # Stale preview (e.g. a "0 new opportunities" placeholder from
                    # noon, then a recovery re-fetch whose preview step failed):
                    # never mail a body that disagrees with what gets delivered.
                    logger.warning(
                        "_dispatch_one: preview %s shows %d opportunities but %d are "
                        "being delivered; rendering fresh instead",
                        preview_path, shown, len(listed),
                    )
                    canonical_html = None
                else:
                    logger.info(
                        "_dispatch_one: using noon preview file %s (%d bytes)",
                        preview_path, len(canonical_html),
                    )
            except OSError:
                logger.exception(
                    "Failed to read preview file %s; falling back to fresh render",
                    preview_path,
                )
                canonical_html = None

    if canonical_html is None:
        try:
            canonical_html = emailer.compose(unsubscribe_token=None, **compose_kwargs)
        except TypeError:
            canonical_html = emailer.compose(**compose_kwargs)

    # Owner copy: separate send, no unsubscribe link.
    try:
        owner_ok = emailer.send(
            recipients=[user.email],
            subject=subject,
            html_body=canonical_html,
        )
    except Exception:  # noqa: BLE001 — surfaced as a logged failure
        logger.exception("send raised for owner %s", user.email)
        owner_ok = False
    owner_success = bool(owner_ok)

    # Broadcast copy: SINGLE email with all recipients in To: header.
    # Matches the legacy ``src/emailer.py`` pattern the operator expects so
    # they can verify everyone received it from the To: line in their inbox.
    # Trade-off: no per-recipient unsubscribe token (token-per-recipient
    # required N separate emails). Operator removes recipients manually from
    # the broadcast_recipients table when they want to unsubscribe.
    if bcasts:
        bcast_emails = [b.email for b in bcasts]
        try:
            bcast_ok = emailer.send(
                recipients=bcast_emails,
                subject=subject,
                html_body=canonical_html,
            )
        except Exception:  # noqa: BLE001 — surfaced as a logged failure
            logger.exception(
                "broadcast send raised for %d recipients (%s)",
                len(bcast_emails), ", ".join(bcast_emails),
            )
            bcast_ok = False
        if bcast_ok:
            broadcast_success_count = len(bcast_emails)
        else:
            broadcast_failure_count = len(bcast_emails)

    if not test_mode and owner_success is False:
        logger.error(
            "owner send failed for %s; deliveries already persisted "
            "(%d opps). User will not see this digest. "
            "Broadcast: %d ok, %d failed.",
            user.email,
            len(new_ids),
            broadcast_success_count,
            broadcast_failure_count,
        )
        # Annotate the audit trail with a follow-up failure row in a fresh
        # session so the optimistic success row above stays intact and the
        # error is visible to admins.
        async with async_session() as s2:
            s2.add(
                UserEmailHistory(
                    user_id=user.id,
                    sent_at=datetime.now(timezone.utc),
                    opportunity_count=0,
                    opportunity_ids=[],
                    success=False,
                    error_msg=(
                        f"owner SMTP failed; {len(new_ids)} opps marked "
                        f"delivered without send"
                    ),
                )
            )
            await s2.commit()

    sent_count = len(new_ids) if owner_success else 0
    return DispatchResult(user.id, sent_count, bool(owner_success))


def _preview_listed_count(html_text: str) -> int | None:
    """The "N new opportunities this week" headline count of a rendered digest."""
    m = re.search(r"(\d+) new opportunit", html_text)
    return int(m.group(1)) if m else None


# launchd/com.boyu.funding-agent.fetch.plist: the weekly fetch runs Thursday 12:00 MT.
_WEEKLY_FETCH_DOW, _WEEKLY_FETCH_HOUR = 3, 12


async def _this_weeks_fetch_succeeded(s, now: datetime | None) -> bool:
    """Did the latest fetch run started since this week's scheduled fetch succeed?

    ``fetch_window_end`` is the run's start time, stored as Mountain wall clock
    (SQLite drops tzinfo), and the row is written when the run finishes; so "a
    row at/after Thursday 12:00" means this week's fetch has completed.
    """
    now_local = _to_local(now or datetime.now(timezone.utc))
    back = (now_local.weekday() - _WEEKLY_FETCH_DOW) % 7
    slot = (now_local - timedelta(days=back)).replace(
        hour=_WEEKLY_FETCH_HOUR, minute=0, second=0, microsecond=0
    )
    if slot > now_local:
        slot -= timedelta(days=7)
    latest_ok = (
        await s.execute(
            select(FetchHistory.success)
            .where(FetchHistory.fetch_window_end >= slot.replace(tzinfo=None))
            .order_by(FetchHistory.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return bool(latest_ok)


async def _skip_empty_digest(
    s, user, pref, *, test_mode: bool, now: datetime | None, scheduled: bool,
    held_reminders: int,
) -> DispatchResult:
    """Never email a digest that lists 0 new opportunities (user rule, 2026-12-03).

    "0 new opportunities this week" is awkward for the broadcast list and tells
    nobody anything, so nothing is sent: no SMTP, no delivery rows. That holds
    even when closing-soon reminders exist; they stay undelivered and go out
    with the next non-empty digest (or expire). The operator still gets the
    noon preview to review (``render_admin_preview(always_emit=True)``).

    The week's slot is CLOSED (``last_sent_at`` snapped + one audit row) only
    when "nothing new" is trustworthy: a scheduled dispatch, this week's fetch
    finished successfully, and no fetch is running. Otherwise (fetch still
    running, crashed, or LLM unavailable) the skip is DEFERRED with no writes, so
    the hourly job re-checks and a late or recovery fetch still gets this week's
    digest out instead of waiting 7 days.
    """
    from web.cli import fetch_lock_held

    note = "skipped: no new opportunities, digest not emailed"
    if held_reminders:
        note += f" ({held_reminders} closing-soon reminder(s) held for the next digest)"
    if test_mode or not scheduled:
        logger.info("digest for %s %s (manual run; schedule untouched)", user.email, note)
        return DispatchResult(user.id, 0, True, skipped=True)
    if fetch_lock_held() or not await _this_weeks_fetch_succeeded(s, now):
        logger.warning(
            "digest for %s deferred: 0 new opportunities, but this week's fetch is "
            "still running or did not succeed; re-checking next hour", user.email,
        )
        return DispatchResult(user.id, 0, True, skipped=True)
    logger.info("digest for %s %s", user.email, note)
    s.add(
        UserEmailHistory(
            user_id=user.id,
            sent_at=datetime.now(timezone.utc),
            opportunity_count=0,
            opportunity_ids=[],
            success=True,
            error_msg=note,
        )
    )
    pref.last_sent_at = snap_last_sent_to_slot(pref, now)
    await s.commit()
    return DispatchResult(user.id, 0, True, skipped=True)


async def _regenerate_admin_history(settings) -> None:
    """Re-render the static admin history page from the platform DB, then
    publish it so the digest's "View Full History" link reflects this send.

    The render writes ``docs/index.html`` locally; GitHub Pages only serves
    what is committed on ``master``, so the publish step below pushes the file.
    """
    async with async_session() as s:
        rows = await fetch_admin_emailed_opportunities(s, settings.admin_email)
    HistoryGenerator(output_dir="docs").generate(PlatformDBSource(rows))
    # Runs at the tail of a one-shot CLI dispatch — a brief blocking git push
    # here is fine, and it must never raise (see _publish_history_page).
    _publish_history_page()


def _publish_history_page() -> None:
    """Commit & push ``docs/index.html`` so GitHub Pages serves the fresh page.

    The static history page is published from the ``docs/`` folder on the
    ``master`` branch via GitHub Pages, so the file regenerated by
    :func:`_regenerate_admin_history` only goes live once pushed. We commit
    ONLY ``docs/index.html`` (a pathspec commit — never the rest of the working
    tree) and push to ``origin``. Strictly best-effort: no changes to publish,
    a git/SSH error, or a non-fast-forward remote is logged and swallowed so
    publishing can never block or fail the digest dispatch.
    """
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    rel = "docs/index.html"

    def _git(*args: str, timeout: int = 120):
        return subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    try:
        status = _git("status", "--porcelain", "--", rel, timeout=30)
        if status.returncode != 0:
            logger.warning(
                "publish_history: `git status` failed: %s", status.stderr.strip()
            )
            return
        if not status.stdout.strip():
            logger.info("publish_history: %s unchanged; nothing to publish", rel)
            return

        date_str = datetime.now().strftime("%B %d, %Y")
        steps = (
            ("add", "--", rel),
            ("commit", "-m", f"chore: update funding history page ({date_str})", "--", rel),
            ("push", "origin", "HEAD"),
        )
        for step in steps:
            r = _git(*step)
            if r.returncode != 0:
                logger.error(
                    "publish_history: `git %s` failed (rc=%d): %s",
                    " ".join(step),
                    r.returncode,
                    (r.stderr or r.stdout).strip(),
                )
                return
        logger.info("publish_history: pushed updated %s to origin", rel)
    except Exception:  # noqa: BLE001 — publishing must never break dispatch
        logger.exception("publish_history: unexpected error; skipping publish")


async def render_admin_preview(*, always_emit: bool = False) -> str | None:
    """Render the admin's *next* digest to outputs/digests/ WITHOUT sending.

    Mirrors the candidate selection and template-render path of
    ``_dispatch_one`` but skips: the broadcast list, every DB write
    (UserEmailDelivery, UserEmailHistory, last_sent_at), and SMTP. Used by
    the noon Thursday plist so the operator can review the digest before
    the 8 PM dispatch.

    With ``always_emit=True`` (used by the noon plist), a placeholder
    digest file is written even when there are no new opportunities, so the
    operator gets a visible signal each Thursday that the pipeline ran.

    Returns the path of the written HTML file, or None if the admin user /
    pref isn't configured (in which case the function can't render anything).
    """
    settings = get_settings()
    async with async_session() as s:
        admin = (
            await s.execute(
                select(User).where(
                    User.email == settings.admin_email,
                    User.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if admin is None:
            logger.warning(
                "render_admin_preview: no active admin user matches "
                "settings.admin_email=%r",
                settings.admin_email,
            )
            return None
        pref = (
            await s.execute(
                select(UserEmailPref).where(UserEmailPref.user_id == admin.id)
            )
        ).scalar_one_or_none()
        if pref is None:
            logger.warning("render_admin_preview: admin has no email pref row")
            return None

        rows = (
            await s.execute(
                select(Opportunity, UserOpportunityScore)
                .join(
                    UserOpportunityScore,
                    UserOpportunityScore.opportunity_id == Opportunity.id,
                )
                .where(
                    UserOpportunityScore.user_id == admin.id,
                    UserOpportunityScore.relevance_score
                    >= pref.min_relevance_score,
                    UserOpportunityScore.is_dismissed.is_(False),
                )
            )
        ).all()
        candidate_ids = [opp.id for opp, _ in rows]
        rows_to_send: list = []
        if candidate_ids:
            new_ids = set(
                await get_undelivered_opportunity_ids(s, admin.id, candidate_ids)
            )
            rows_to_send = [
                (opp, score) for opp, score in rows if opp.id in new_ids
            ]
            rows_to_send = _drop_expired(rows_to_send)

        if not rows_to_send and not always_emit:
            logger.info(
                "render_admin_preview: no undelivered opportunities (skip_emit)"
            )
            return None

        listed = _listed_rows(rows_to_send)
        grouped = group_by_source_type(listed)

    emailer = Emailer(
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        use_tls=True,
        archive_dir="outputs/digests",
    )
    date_str = datetime.now().strftime("%B %d, %Y")
    html = emailer.compose(
        government_opps=grouped.get("government_opps", []),
        industry_opps=grouped.get("industry_opps", []),
        university_opps=grouped.get("university_opps", []),
        compute_opps=grouped.get("compute_opps", []),
        upcoming_deadlines=_build_upcoming_deadlines(rows_to_send),
        date_str=date_str,
        history_url=settings.history_url or None,
        app_base_url=settings.app_base_url or None,
    )
    path = emailer.archive_digest(html)
    if listed:
        logger.info(
            "preview digest written to %s (%d new opportunities, %d closing-soon reminders)",
            path, len(listed), len(rows_to_send) - len(listed),
        )
    else:
        logger.info(
            "preview digest written to %s: 0 new opportunities, so it is for review "
            "only and will NOT be emailed", path,
        )
    return str(path)
