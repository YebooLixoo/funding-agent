"""Funding Agent administrative CLI (Task 13).

Single Click entry point with subcommands ``fetch``, ``email-digest``,
``regenerate-history``, and ``migrate-state-db``. Designed to be invoked
by ``launchd`` (or a human operator).

The ``fetch`` subcommand acquires an advisory file lock at
``data/.fetch.lock`` so concurrent invocations don't race. The lock stores
the holder's PID; if the holder is no longer alive the lock is reclaimed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

import click
from dotenv import load_dotenv

LOCK_PATH = Path("data/.fetch.lock")
FETCH_TIMEOUT_SECONDS = 25 * 60  # 25 min — OpenAI rate limits can stall fetch indefinitely


@click.group()
def cli() -> None:
    """Funding Agent administrative CLI."""
    load_dotenv()


@cli.command()
@click.option(
    "--api-only",
    is_flag=True,
    default=False,
    help="Skip web scrapers (DOE/USDOT/industry/etc.); fetch only NSF/NIH/grants.gov APIs. Fast (~30s).",
)
def fetch(api_only: bool) -> None:
    """Run the fetch pipeline once. Acquires data/.fetch.lock; refuses if held.

    After fetch completes, also writes a preview of the admin's next digest
    to ``outputs/digests/`` so an operator can review it before the dispatch
    plist fires (typically Thursday 20:00). Preview failure is logged but
    does NOT change the fetch exit status.
    """
    _configure_logging()
    if not _acquire_lock():
        click.echo("Another fetch is already running. Exiting.", err=True)
        sys.exit(1)
    fetch_timed_out = False
    fetch_errors = 0
    llm_failures: dict[str, int] = {}
    llm_last_error: str | None = None
    try:
        from src import llm_health
        from web.services.fetch_runner import run_fetch

        async def _bounded_run():
            return await asyncio.wait_for(
                run_fetch(api_only=api_only), timeout=FETCH_TIMEOUT_SECONDS
            )

        try:
            result = asyncio.run(_bounded_run())
            fetch_errors = len(result.errors)
            llm_failures, llm_last_error = result.llm_failures, result.llm_last_error
            click.echo(
                f"stored={result.stored_count} errors={fetch_errors}"
                + (f" llm_failed_calls={sum(llm_failures.values())}" if llm_failures else "")
            )
        except asyncio.TimeoutError:
            fetch_timed_out = True
            # The tally lives in this process, so failures before the timeout still count.
            llm_failures, llm_last_error = llm_health.failures(), llm_health.last_error()
            click.echo(
                f"fetch=timeout after {FETCH_TIMEOUT_SECONDS}s — "
                "partial data may be persisted; preview will use whatever is in DB",
                err=True,
            )

        try:
            from web.services.email_dispatcher import render_admin_preview

            preview_path = asyncio.run(render_admin_preview(always_emit=True))
            if preview_path:
                click.echo(f"preview={preview_path}")
            else:
                click.echo("preview=skipped (no admin user / pref configured)", err=True)
        except Exception as e:  # noqa: BLE001 — preview must not affect fetch exit
            click.echo(f"preview=failed ({e})", err=True)

        # OpenAI down (e.g. out of credits): the LLM steps degrade silently, so
        # email the operator now (admin only), at noon, well before the 20:00 send.
        if llm_failures:
            from web.services.alerts import send_llm_outage_alert

            sent = send_llm_outage_alert(llm_failures, llm_last_error)
            click.echo(f"llm_alert={'sent' if sent else 'FAILED'}", err=not sent)

        sys.exit(0 if not (fetch_errors or fetch_timed_out or llm_failures) else 1)
    finally:
        _release_lock()


@cli.command("preview-digest")
@click.option(
    "--always-emit/--skip-when-empty",
    default=True,
    help="Always write a digest file (default), even when no new opportunities.",
)
def preview_digest(always_emit: bool) -> None:
    """Render the admin's next digest to outputs/digests/ without sending."""
    from web.services.email_dispatcher import render_admin_preview

    path = asyncio.run(render_admin_preview(always_emit=always_emit))
    if path:
        click.echo(f"preview={path}")
    else:
        click.echo("preview=skipped (no admin user / pref configured)")


@cli.command("email-digest")
@click.option(
    "--due",
    "mode",
    flag_value="due",
    default=True,
    help="Dispatch to all due users (default).",
)
@click.option(
    "--user-email",
    "user_email",
    default=None,
    help="Dispatch to a single user identified by email.",
)
@click.option(
    "--test",
    "test_mode",
    is_flag=True,
    default=False,
    help="Test mode: skip broadcast list, do not write deliveries.",
)
def email_digest(mode: str, user_email: str | None, test_mode: bool) -> None:
    """Send digest emails to due users (or a specific user via --user-email)."""
    from web.services.email_dispatcher import (
        dispatch_due_users,
        dispatch_one_user,
    )

    if user_email:
        results = asyncio.run(
            dispatch_one_user(user_email, test_mode=test_mode)
        )
    else:
        results = asyncio.run(dispatch_due_users())
    # A due user with 0 new opportunities gets no email (empty digests are never sent).
    skipped = sum(1 for r in results if r.skipped)
    click.echo(
        f"dispatched={len(results)}" + (f" skipped_no_new={skipped}" if skipped else "")
    )


@cli.command("regenerate-history")
def regenerate_history() -> None:
    """Regenerate the static docs/index.html history page from platform DB."""
    from src.history_generator import HistoryGenerator
    from web.config import get_settings
    from web.database import async_session
    from web.services.history_data_source import (
        PlatformDBSource,
        fetch_admin_emailed_opportunities,
    )

    settings = get_settings()

    async def _run() -> None:
        async with async_session() as s:
            rows = await fetch_admin_emailed_opportunities(
                s, settings.admin_email
            )
        HistoryGenerator(output_dir="docs").generate(PlatformDBSource(rows))

    asyncio.run(_run())
    click.echo(f"history regenerated for {settings.admin_email}")


@cli.command("migrate-state-db")
def migrate_state_db() -> None:
    """One-time import of legacy data/state.db into platform DB."""
    from scripts.migrate_state_db import main as run_migration

    run_migration()


def _configure_logging() -> None:
    """Send INFO logs, timestamped, to stderr (launchd: cli-fetch.err.log).

    Without this only Python's last-resort WARNING handler ran, so the
    pipeline's per-run funnel counts were never written anywhere.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _acquire_lock() -> bool:
    """Acquire the fetch lock.

    Returns ``False`` if held by an alive process. Reclaims stale locks
    (PID no longer running).
    """
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    if LOCK_PATH.exists():
        try:
            pid = int(LOCK_PATH.read_text().strip())
        except ValueError:
            LOCK_PATH.unlink(missing_ok=True)  # garbage contents; treat as stale
        else:
            try:
                os.kill(pid, 0)  # signal 0 = liveness probe
                return False  # alive process holds the lock
            except ProcessLookupError:
                LOCK_PATH.unlink(missing_ok=True)  # stale; clear it
            except PermissionError:
                # EPERM: process exists but we can't signal it. Still alive.
                return False
    LOCK_PATH.write_text(str(os.getpid()))
    return True


def _release_lock() -> None:
    LOCK_PATH.unlink(missing_ok=True)


def fetch_lock_held() -> bool:
    """True if a live process holds the fetch lock. Read-only: never clears it.

    Used by the dispatcher so an empty-digest skip doesn't close the week while a
    fetch (scheduled, or an operator's recovery re-run) is still adding data.
    """
    try:
        pid = int(LOCK_PATH.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone we can't signal
    return True


if __name__ == "__main__":
    cli()
