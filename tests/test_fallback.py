from datetime import date

import httpx2
from anthropic import Anthropic
from job_tracker.classifier import AnthropicClassifier, classify_email
from job_tracker.cli import _print_stats
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION
from job_tracker.errors import JobTrackerError
from job_tracker.models import Status
from job_tracker.pipeline import SyncStats, build_sheet_update, run_backfill
from job_tracker.store import Store

from helpers import message


def _ambiguous(message_id: str):
    """Job mail with no phrase the rules can decide. It still has to go to the model."""
    return message(
        id=message_id,
        thread_id="t-" + message_id,
        from_addr="Riley Example <recruiting@kindling.example>",
        subject="Update on your application",
        body="Thank you for your interest in Kindling Health. We are still reviewing materials.",
    )


def _greenhouse(message_id: str):
    return message(
        id=message_id,
        thread_id="t-" + message_id,
        from_addr="no-reply@us.greenhouse-mail.io",
        subject="Thank you for applying",
        body=(
            "Thank you for applying to the role at Cedar & Pine. "
            "Unfortunately, we have decided to move forward with other candidates."
        ),
    )


def _text_only_client():
    def handler(request):
        body = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": "Thank you for applying."}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx2.Response(200, json=body, request=request)

    return Anthropic(
        api_key="test-key",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


class _SearchGmail:
    def __init__(self, emails):
        self._emails = emails

    def search(self, query):
        return self._emails


class _Sheets:
    def __init__(self):
        self.rows = []
        self.writes = 0

    def ensure_tab(self):
        return None

    def read_rows(self):
        return []

    def write_rows(self, rows):
        self.writes += 1
        self.rows = rows


def test_fallback_is_counted_separately_and_not_cached(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    email = _ambiguous("m1")
    llm = AnthropicClassifier(_text_only_client(), "claude-sonnet-5-5")
    result = classify_email(email, store=store, llm=llm)
    assert result is not None
    assert result.method == "fallback"
    assert result.is_application is False
    assert store.get_classification("m1", LOGIC_VERSION) is None

    _rows, stats = build_sheet_update(
        [email],
        [],
        store=store,
        llm=llm,
        today=date(2026, 12, 4),
    )
    assert stats.classified_fallback == 1
    assert stats.classified_llm == 0
    assert stats.classified_rules == 0
    assert stats.applications == 0
    assert store.get_classification("m1", LOGIC_VERSION) is None
    store.close()


def test_a_clear_greenhouse_rejection_is_rules_and_does_not_call_the_model(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    email = _greenhouse("m1")
    llm = AnthropicClassifier(_text_only_client(), "claude-sonnet-5-5")
    result = classify_email(email, store=store, llm=llm)
    assert result is not None
    assert result.method == "rules"
    assert result.status == Status.REJECTED
    assert result.company == "Cedar & Pine"
    assert store.get_classification("m1", LOGIC_VERSION) is not None
    store.close()


def test_next_run_retries_claude_after_a_fallback(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        body = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": "no tool"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx2.Response(200, json=body, request=request)

    llm = AnthropicClassifier(
        Anthropic(api_key="test-key", http_client=httpx2.Client(transport=httpx2.MockTransport(handler))),
        "claude-sonnet-5-5",
    )
    email = _ambiguous("m1")
    classify_email(email, store=store, llm=llm)
    classify_email(email, store=store, llm=llm)
    assert calls["n"] == 4
    store.close()


def test_three_consecutive_fallbacks_stop_the_run_and_keep_the_sheet(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    emails = [_ambiguous("m1"), _ambiguous("m2"), _ambiguous("m3")]
    sheets = _Sheets()
    try:
        run_backfill(
            Settings(fallback_abort_after=3),
            date(2026, 10, 20),
            today=date(2026, 12, 4),
            gmail=_SearchGmail(emails),
            sheets=sheets,
            llm=AnthropicClassifier(_text_only_client(), "claude-sonnet-5-5"),
            store=store,
        )
    except JobTrackerError as exc:
        text = str(exc)
    else:
        raise AssertionError("expected the run to stop")
    assert "3 emails in a row" in text
    assert "not cached" in text
    assert sheets.writes == 1
    assert not any(row and row[0] == "Kindling Health" for row in sheets.rows)
    for email in emails:
        assert store.get_classification(email.id, LOGIC_VERSION) is None
    assert store.get_meta("last_sync") is None
    store.close()


def test_a_real_rules_label_resets_the_fallback_streak(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    fallbacks = [_ambiguous("m1"), _ambiguous("m2")]
    rules_mail = message(
        id="rules",
        thread_id="t-rules",
        from_addr="no-reply@ziprecruiter.com",
        subject='Your "Web Developer" application is complete',
        body="Your application at Northwind Labs! is on its way.",
    )
    later = [_ambiguous("m3"), _ambiguous("m4")]
    sheets = _Sheets()
    stats = run_backfill(
        Settings(fallback_abort_after=3),
        date(2026, 10, 20),
        today=date(2026, 12, 4),
        gmail=_SearchGmail([*fallbacks, rules_mail, *later]),
        sheets=sheets,
        llm=AnthropicClassifier(_text_only_client(), "claude-sonnet-5-5"),
        store=store,
    )
    assert stats.classified_fallback == 4
    assert stats.classified_rules == 1
    assert sheets.writes == 1
    assert store.get_classification("rules", LOGIC_VERSION) is not None
    assert store.get_classification("m1", LOGIC_VERSION) is None
    store.close()


def test_summary_prints_the_fallback_count(capsys):
    _print_stats(SyncStats(classified_fallback=4, classified_rules=1, classified_llm=2))
    printed = capsys.readouterr().out
    assert "Fallbacks 4." in printed
    assert "Rules 1." in printed
    assert "Model 2." in printed
