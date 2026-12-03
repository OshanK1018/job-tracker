from datetime import UTC, date, datetime

import pytest
from job_tracker.clock import local_today
from job_tracker.config import Settings
from job_tracker.errors import JobTrackerError
from job_tracker.pipeline import run_backfill, run_followups, run_sync
from job_tracker.store import Store

from helpers import StubLLM


def test_default_timezone_is_new_york(monkeypatch):
    monkeypatch.delenv("TRACKER_TIMEZONE", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    assert Settings.from_env().timezone == "America/New_York"


def test_tracker_timezone_wins_over_tz(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("TRACKER_TIMEZONE", "America/Chicago")
    assert Settings.from_env().timezone == "America/Chicago"


def test_tz_is_used_when_tracker_timezone_is_unset(monkeypatch):
    monkeypatch.delenv("TRACKER_TIMEZONE", raising=False)
    monkeypatch.setenv("TZ", "America/Chicago")
    assert Settings.from_env().timezone == "America/Chicago"


def test_local_today_is_not_utc():
    # 03:30 UTC is still the previous evening in New York (EST, UTC-5).
    moment = datetime(2026, 12, 4, 3, 30, tzinfo=UTC)
    new_york = Settings(timezone="America/New_York")
    utc = Settings(timezone="UTC")
    assert local_today(new_york, now=moment) == date(2026, 12, 3)
    assert local_today(utc, now=moment) == date(2026, 12, 4)


def test_unknown_timezone_is_rejected():
    with pytest.raises(JobTrackerError, match="Unknown timezone"):
        local_today(Settings(timezone="Not/AZone"))


class _Gmail:
    def search(self, query):
        return []

    def create_draft(self, **kwargs):
        return "draft-1"


class _Sheets:
    def __init__(self):
        self.rows = []

    def ensure_tab(self):
        return None

    def read_rows(self):
        return self.rows

    def write_rows(self, rows):
        self.rows = rows


def test_sync_backfill_and_followups_use_the_configured_timezone(monkeypatch, tmp_path):
    seen = []

    def spy(settings, now=None):
        seen.append(settings.timezone)
        return date(2026, 12, 3)

    monkeypatch.setattr("job_tracker.pipeline.local_today", spy)
    settings = Settings(timezone="America/New_York")
    store = Store(tmp_path / "clock.sqlite")
    gmail = _Gmail()
    sheets = _Sheets()
    llm = StubLLM()
    run_sync(settings, gmail=gmail, sheets=sheets, llm=llm, store=store)
    run_followups(settings, dry_run=True, gmail=gmail, sheets=sheets, llm=llm, store=store)
    run_backfill(settings, date(2026, 10, 20), gmail=gmail, sheets=sheets, llm=llm, store=store)
    assert seen == ["America/New_York", "America/New_York", "America/New_York"]
    store.close()
