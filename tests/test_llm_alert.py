"""Admin alert when the LLM API fails (user rule, 2026-12-03: "tell me about it").

From Nov 5 to Dec 3 2026 the OpenAI account had no credits and nobody knew: the
LLM steps fell back silently. ``web.cli fetch`` now emails the admin, and only the
admin, whenever a run had failed OpenAI calls.
"""

from __future__ import annotations

from unittest.mock import patch

from src import llm_health
from web.services.alerts import compose_llm_outage_alert, llm_outage_hint, send_llm_outage_alert

_QUOTA = (
    "RateLimitError: Error code: 429 - {'error': {'message': 'You have no credits remaining.', "
    "'type': 'insufficient_quota', 'code': 'credit_balance_exhausted'}}"
)


def test_hint_names_the_out_of_credits_cause_and_billing_page():
    hint = llm_outage_hint(_QUOTA)
    assert "out of credits" in hint and "platform.openai.com/settings/organization/billing" in hint


def test_hint_for_bad_key_and_missing_client():
    assert "rejected" in llm_outage_hint("AuthenticationError: Error code: 401 invalid_api_key")
    assert "OPENAI_API_KEY" in llm_outage_hint(llm_health.NO_CLIENT)


def test_alert_body_counts_each_component_and_escapes_the_error():
    subject, body = compose_llm_outage_alert(
        {"llm_filter": 27, "validator": 55, "summarizer": 4}, _QUOTA + " <script>"
    )
    assert "86 failed calls" in subject
    assert "<b>27</b>" in body and "NOT reviewed" in body and "SKIPPED" in body
    assert "accepted without checking" in body  # NSF/NIH item checks fail OPEN
    assert "out of credits" in body
    assert "<script>" not in body  # error text is HTML-escaped
    assert "web.cli fetch" in body and "before 20:00" in body  # recovery for tonight
    assert "next Thursday" in body  # honest about a digest that already went out


def test_alert_goes_to_admin_only():
    from web.config import get_settings

    get_settings().admin_email = "admin@test"
    with patch("src.emailer.Emailer.send", return_value=True) as send:
        assert send_llm_outage_alert({"llm_filter": 1}, _QUOTA) is True
    assert send.call_args.kwargs["recipients"] == ["admin@test"]


def test_alert_never_raises():
    with patch("src.emailer.Emailer.send", side_effect=OSError("smtp down")):
        assert send_llm_outage_alert({"llm_filter": 1}, _QUOTA) is False


def test_tally_keeps_the_latest_error_text():
    llm_health.reset()
    llm_health.record_failure("llm_filter", RuntimeError("first"))
    llm_health.record_failure("summarizer", RuntimeError("second"))
    assert llm_health.last_error() == "RuntimeError: second"
    llm_health.reset()
    assert llm_health.last_error() is None and llm_health.failures() == {}
