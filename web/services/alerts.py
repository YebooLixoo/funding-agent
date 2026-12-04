"""Operator alerts: emailed to the admin ONLY, never to the broadcast list.

User rule (2026-12-03): if the LLM API fails, tell the operator. The pipeline's
LLM steps degrade silently (``src.llm_health``), and from Nov 5 to Dec 3 2026 an
OpenAI account with no credits went unnoticed for five weeks. ``web.cli fetch``
runs Thursday at noon, and it calls :func:`send_llm_outage_alert` as soon as a run
had any failed OpenAI call. That leaves time to fix the cause before the 20:00
digest.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime

from src.emailer import Emailer
from web.config import get_settings

logger = logging.getLogger(__name__)

_BILLING_URL = "https://platform.openai.com/settings/organization/billing"

_COMPONENT_LABELS = {
    "llm_filter": (
        "relevance checks on borderline grants (NOT reviewed: kept only if the keyword "
        "score alone was >= 0.5, otherwise dropped)"
    ),
    "validator": (
        "funding web-page / listing checks (web pages SKIPPED as irrelevant; "
        "NSF/NIH items accepted without checking)"
    ),
    "summarizer": "AI summaries (plain template summaries used instead)",
}


def llm_outage_hint(last_error: str | None) -> str:
    """Best guess at the cause, phrased as what the operator should do."""
    e = (last_error or "").lower()
    if "insufficient_quota" in e or "credit" in e:
        return f"The OpenAI account is out of credits. Add credits at {_BILLING_URL}"
    if "invalid_api_key" in e or "authentication" in e or "401" in e:
        return "The OpenAI API key was rejected. Check OPENAI_API_KEY in .env."
    if "openai_api_key" in e or "client unavailable" in e:
        return "No usable OpenAI API key. Set OPENAI_API_KEY in .env."
    if "rate_limit" in e or "429" in e:
        return "OpenAI rate-limited the requests. Check the account's usage limits."
    return "Check the OpenAI account status and outputs/logs/cli-fetch.err.log."


def compose_llm_outage_alert(
    llm_failures: dict[str, int], last_error: str | None
) -> tuple[str, str]:
    """Return ``(subject, html_body)`` for the admin alert."""
    total = sum(llm_failures.values())
    when = datetime.now().strftime("%B %d, %Y %H:%M")
    rows = "".join(
        f"<li><b>{n}</b> {html.escape(_COMPONENT_LABELS.get(k, k))}</li>"
        for k, n in sorted(llm_failures.items())
    )
    subject = f"⚠ Funding Agent: OpenAI API failing ({total} failed calls), results incomplete"
    body = f"""<html><body style="font-family:Arial,sans-serif;max-width:640px">
<h2 style="color:#b45309">⚠ The funding fetch could not use the OpenAI API</h2>
<p>Fetch run: {when}. <b>{total}</b> OpenAI calls failed:</p>
<ul>{rows}</ul>
<p><b>Likely cause:</b> {html.escape(llm_outage_hint(last_error))}</p>
<p><b>Last error:</b> <code>{html.escape((last_error or "unknown")[:300])}</code></p>
<p><b>What this means:</b> this week's results are incomplete. The 20:00 digest will only include
what passed the keyword filter on its own. If nothing new got through, no digest is sent.</p>
<p><b>What happens next:</b> this run is recorded as unsuccessful, and the next fetch that can
reach OpenAI automatically re-collects everything posted since the last good run (by default next
Thursday). To include the missed grants in <b>tonight's</b> 20:00 digest, fix the cause and run
<code>uv run python -m web.cli fetch</code> before 20:00. If tonight's digest has already gone out,
anything a later re-run finds goes out with next Thursday's digest. If no digest went out tonight
because nothing new got through, a successful re-run any time through Sunday sends it at the next
hourly check.</p>
<p style="color:#666;font-size:12px">Sent only to you (admin). Recipients on the broadcast list
never get this alert.</p>
</body></html>"""
    return subject, body


def send_llm_outage_alert(llm_failures: dict[str, int], last_error: str | None) -> bool:
    """Email the admin about failed OpenAI calls. Best-effort: never raises."""
    try:
        admin = get_settings().admin_email
        if not admin:
            logger.error("LLM outage alert not sent: settings.admin_email is empty")
            return False
        subject, body = compose_llm_outage_alert(llm_failures, last_error)
        ok = Emailer(smtp_host="smtp.gmail.com", smtp_port=587, use_tls=True).send(
            recipients=[admin], subject=subject, html_body=body
        )
        if not ok:
            logger.error("LLM outage alert: SMTP send to %s failed", admin)
        return bool(ok)
    except Exception:  # noqa: BLE001 — an alert must never break the fetch job
        logger.exception("LLM outage alert: unexpected error")
        return False
