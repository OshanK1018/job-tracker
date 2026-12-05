import sqlite3
from datetime import date

from googleapiclient.errors import HttpError
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION
from job_tracker.models import Classification, Status
from job_tracker.pipeline import build_sheet_update, load_messages, run_backfill
from job_tracker.store import Store

from helpers import message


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


class _CrashOnSecond:
    def __init__(self):
        self.calls = 0

    def classify(self, email, hints):
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("late crash")
        return Classification(
            company=hints.company or "Cedar & Pine",
            role=None,
            status=Status.REJECTED,
            confidence=0.9,
            reason="body rejection",
            method="llm",
            source="Greenhouse",
        )

    def write_followup(self, prompt: str):
        return ("Subject", "Body")


def test_classification_is_committed_before_the_next_message(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    first, second = _greenhouse("m1"), _greenhouse("m2")
    try:
        build_sheet_update(
            [first, second],
            [],
            store=store,
            llm=_CrashOnSecond(),
            today=first.date.date(),
        )
    except RuntimeError as exc:
        assert "late crash" in str(exc)
    else:
        raise AssertionError("the second classification should have crashed")
    saved = store.get_classification("m1", LOGIC_VERSION)
    assert saved is not None
    assert saved.status == Status.REJECTED
    assert store.get_classification("m2", LOGIC_VERSION) is None
    store.close()


class _Gmail:
    def __init__(self):
        self.gets: list[str] = []
        self.fail = True

    def list_message_refs(self, query: str):
        return [{"id": "m1", "threadId": "t1"}, {"id": "m2", "threadId": "t2"}]

    def get_messages(self, message_ids, on_message=None):
        found = []
        for message_id in message_ids:
            self.gets.append(message_id)
            if message_id == "m2" and self.fail:
                raise RuntimeError("stopped mid-fetch")
            email = message(
                id=message_id,
                thread_id="t-" + message_id,
                subject="Hello",
                body="We received your application.",
            )
            if on_message is not None:
                on_message(email)
            found.append(email)
        return found


def test_rerun_skips_messages_already_written_to_sqlite(tmp_path):
    store = Store(tmp_path / "mail.sqlite")
    gmail = _Gmail()
    try:
        load_messages(gmail, store, "q")
    except RuntimeError:
        pass
    else:
        raise AssertionError("fetch should have stopped")
    assert store.get_message("m1") is not None
    assert store.get_message("m2") is None
    assert gmail.gets == ["m1", "m2"]

    gmail.fail = False
    gmail.gets.clear()
    messages, cached, fetched = load_messages(gmail, store, "q")
    assert [email.id for email in messages] == ["m1", "m2"]
    assert cached == 1
    assert fetched == 1
    assert gmail.gets == ["m2"]
    store.close()


def test_stale_fetch_cache_version_is_ignored(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    email = message(id="m1", body="We received your application.")
    store.save_message(email, cache_version="0")
    assert store.get_message("m1") is None
    store.save_message(email)
    loaded = store.get_message("m1")
    assert loaded is not None
    assert loaded.id == "m1"
    store.close()


def test_rows_saved_before_cache_version_column_still_load(tmp_path):
    path = tmp_path / "old.sqlite"
    email = message(id="old", body="We received your application.")
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE fetched_messages (
            message_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO fetched_messages VALUES (?, ?, ?)",
        (email.id, email.model_dump_json(), "2026-12-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    store = Store(path)
    loaded = store.get_message("old")
    assert loaded is not None
    assert loaded.id == "old"
    store.close()


def _quota() -> HttpError:
    class _Resp:
        status = 403
        reason = "Forbidden"

    return HttpError(
        _Resp(),
        b"Quota exceeded for quota metric 'Total Query Cost' and limit 'Units per minute per user'",
    )


class _Sheets:
    def __init__(self):
        self.rows: list[list[str]] = []
        self.writes = 0

    def ensure_tab(self):
        return None

    def read_rows(self):
        return []

    def write_rows(self, rows):
        self.writes += 1
        self.rows = rows


class _StopAfterCache:
    def list_message_refs(self, query):
        return [
            {"id": "cached-1", "threadId": "t-cached"},
            {"id": "new-1", "threadId": "t-new"},
        ]

    def get_messages(self, message_ids, on_message=None, message_format="full"):
        raise _quota()


def test_cached_messages_are_classified_before_a_quota_failure(tmp_path):
    store = Store(tmp_path / "mail.sqlite")
    cached = message(
        id="cached-1",
        thread_id="t-cached",
        from_addr="no-reply@ziprecruiter.com",
        subject='Your "Web Developer" application is complete',
        body="Your application at Northwind Labs! is on its way.",
    )
    store.save_message(cached)
    sheets = _Sheets()
    try:
        run_backfill(
            Settings(),
            date(2026, 10, 20),
            today=date(2026, 12, 4),
            gmail=_StopAfterCache(),
            sheets=sheets,
            llm=_CrashOnSecond(),
            store=store,
        )
    except HttpError:
        pass
    else:
        raise AssertionError("the new fetch should still fail")
    assert sheets.writes == 1
    assert any(row and row[0] == "Northwind Labs" for row in sheets.rows)
    saved = store.get_classification("cached-1", LOGIC_VERSION)
    assert saved is not None
    assert saved.status == Status.APPLIED
    assert store.get_meta("last_sync") is None
    store.close()


class _SheetsExplode(_Sheets):
    def write_rows(self, rows):
        raise RuntimeError("sheet tab is missing")


def test_sheet_write_failure_keeps_the_gmail_error(tmp_path):
    store = Store(tmp_path / "mail.sqlite")
    cached = message(
        id="cached-1",
        thread_id="t-cached",
        from_addr="no-reply@ziprecruiter.com",
        subject='Your "Web Developer" application is complete',
        body="Your application at Northwind Labs! is on its way.",
    )
    store.save_message(cached)
    try:
        run_backfill(
            Settings(),
            date(2026, 10, 20),
            today=date(2026, 12, 4),
            gmail=_StopAfterCache(),
            sheets=_SheetsExplode(),
            llm=_CrashOnSecond(),
            store=store,
        )
    except HttpError as exc:
        notes = getattr(exc, "__notes__", [])
    else:
        raise AssertionError("expected the Gmail error")
    assert any("sheet" in note for note in notes)
    assert store.get_classification("cached-1", LOGIC_VERSION) is not None
    store.close()
