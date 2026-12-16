from datetime import date

from job_tracker.config import Settings
from job_tracker.constants import SHEET_HEADERS
from job_tracker.models import Application, Status
from job_tracker.pipeline import (
    _recipient_for_draft,
    build_sheet_update,
    resolve_since,
    run_backfill,
    run_followups,
    run_sync,
)
from job_tracker.sheets import application_to_row
from job_tracker.store import Store

from helpers import StubLLM, dt, message

TODAY = date(2026, 12, 3)


class FakeGmail:
    def __init__(self, messages):
        self._messages = messages
        self.queries = []
        self.drafts = []

    def search(self, query):
        self.queries.append(query)
        return self._messages

    def create_draft(self, *, to, subject, body, thread_id="", message_id=""):
        self.drafts.append(
            {"to": to, "subject": subject, "body": body, "thread_id": thread_id, "message_id": message_id}
        )
        return f"draft-{len(self.drafts)}"


class FakeSheets:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.ensured = 0

    def ensure_tab(self):
        self.ensured += 1

    def read_rows(self):
        return self.rows

    def write_rows(self, rows):
        self.rows = rows


def _settings() -> Settings:
    return Settings(
        anthropic_api_key="",
        sheet_id="sheet-id",
        followup_quiet_days=10,
        followup_redraft_days=7,
    )


def test_batch_keeps_notes_skips_alerts_and_marks_a_friendly_rejection(tmp_path):
    existing = Application(
        company="Northwind Labs",
        role="Web Developer",
        source="ZipRecruiter",
        date_applied=date(2026, 10, 20),
        last_update=date(2026, 10, 20),
        status=Status.APPLIED,
        gmail_link="https://mail.google.com/mail/u/0/#all/t-zip",
        notes="referred by a classmate",
        thread_id="t-zip",
        thread_ids=["t-zip"],
    )
    messages = [
        message(
            id="zip-1",
            thread_id="t-zip",
            from_addr="no-reply@ziprecruiter.com",
            subject='Your "Web Developer" application is complete',
            body="Your application at Northwind Labs! is on its way.",
            date=dt("2026-10-20"),
        ),
        message(
            id="alert-1",
            thread_id="t-alert",
            from_addr="LinkedIn <jobalerts-noreply@linkedin.com>",
            subject="Jobs you may be interested in",
            body="New jobs for you.",
        ),
        message(
            id="gh-1",
            thread_id="t-gh",
            from_addr="no-reply@us.greenhouse-mail.io",
            subject="Thank you for applying",
            body=(
                "Thank you for applying to the role at Cedar & Pine. "
                "Unfortunately, we have decided to move forward with other candidates."
            ),
            date=dt("2026-11-02"),
        ),
    ]
    store = Store(tmp_path / "db.sqlite")
    rows, stats = build_sheet_update(
        messages,
        [list(SHEET_HEADERS), application_to_row(existing, TODAY)],
        store=store,
        llm=StubLLM(),
        today=TODAY,
    )
    assert stats.excluded == 1
    assert stats.classified_rules == 1
    assert stats.classified_llm == 1
    body = {row[0]: row for row in rows[1:]}
    assert body["Northwind Labs"][9] == "referred by a classmate"
    assert body["Northwind Labs"][5] == "applied"
    assert body["Cedar & Pine"][5] == "rejected"
    assert "Thank you" not in " ".join(body["Cedar & Pine"])
    store.close()


def test_run_backfill_writes_the_sheet_and_records_sync(tmp_path):
    gmail = FakeGmail(
        [
            message(
                id="zip-1",
                thread_id="t-zip",
                from_addr="no-reply@ziprecruiter.com",
                subject='Your "Web Developer" application is complete',
                body="Your application at Northwind Labs! is on its way.",
            )
        ]
    )
    sheets = FakeSheets()
    store = Store(tmp_path / "db.sqlite")
    stats = run_backfill(
        _settings(),
        date(2026, 10, 20),
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=StubLLM(),
        store=store,
    )
    assert stats.applications == 1
    assert sheets.ensured == 1
    assert sheets.rows[0] == list(SHEET_HEADERS)
    assert sheets.rows[1][0] == "Northwind Labs"
    assert store.get_meta("last_sync") == TODAY.isoformat()
    assert "after:2026/10/19" in gmail.queries[0]
    store.close()


def test_sync_overlaps_the_previous_run(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.set_meta("last_sync", "2026-12-01")
    gmail = FakeGmail([])
    run_sync(
        _settings(),
        today=TODAY,
        gmail=gmail,
        sheets=FakeSheets(),
        llm=StubLLM(),
        store=store,
    )
    assert "after:2026/11/29" in gmail.queries[0]
    store.close()


def test_resolve_since_uses_the_initial_window_once(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    assert resolve_since(store, TODAY, 14, 1) == date(2026, 11, 19)
    store.close()


def test_dry_run_uses_cached_headers_when_gmail_is_absent(tmp_path):
    from helpers import message as make_message

    tracked = Application(
        company="Cedar Labs",
        role="Web Developer",
        status=Status.APPLIED,
        date_applied=date(2026, 11, 1),
        last_update=date(2026, 11, 20),
        gmail_link="https://mail.google.com/mail/u/0/#all/t-sent",
        thread_id="t-sent",
        thread_ids=["t-sent"],
        key="cedar labs||web developer",
    )
    store = Store(tmp_path / "headers.sqlite")
    store.save_message(
        make_message(
            id="sent1",
            thread_id="t-sent",
            from_addr="Alex Example <alex@example.com>",
            to_addr="Hiring <jobs@cedar.example>",
            date=dt("2026-11-20"),
            label_ids=["SENT"],
        )
    )
    preview = run_followups(
        Settings(owner_email="alex@example.com", sheet_id="sheet", followup_quiet_days=10),
        dry_run=True,
        today=TODAY,
        gmail=None,
        sheets=FakeSheets([list(SHEET_HEADERS), application_to_row(tracked, TODAY)]),
        llm=StubLLM(),
        store=store,
    )
    assert len(preview) == 1
    assert preview[0].skipped == ""
    assert preview[0].dry_run is True
    store.close()


def test_unusable_stored_contact_falls_back_to_the_thread(tmp_path):
    tracked = Application(
        company="Cedar Labs",
        role="Web Developer",
        status=Status.APPLIED,
        date_applied=date(2026, 11, 1),
        last_update=date(2026, 11, 20),
        gmail_link="https://mail.google.com/mail/u/0/#all/t-sent",
        thread_id="t-sent",
        thread_ids=["t-sent"],
        key="cedar labs||web developer",
    )
    store = Store(tmp_path / "fallback.sqlite")
    store.save_contact(tracked.key, "no-reply@greenhouse.io")
    store.save_message(
        message(
            id="sent1",
            thread_id="t-sent",
            from_addr="Alex Example <alex@example.com>",
            to_addr="Hiring <jobs@cedar.example>",
            date=dt("2026-11-20"),
            label_ids=["SENT"],
        )
    )

    class LiveThread:
        def thread_reply_target(self, thread_id, owner_email="", relay_domains=""):
            return "person@cedar.example", "<live@cedar.example>"

    found, rfc = _recipient_for_draft(
        tracked,
        "no-reply@greenhouse.io",
        LiveThread(),
        "alex@example.com",
        store,
        "",
    )
    assert found == "person@cedar.example"
    assert rfc == "<live@cedar.example>"
    kept, _rfc = _recipient_for_draft(
        tracked,
        "riley@cedar.example",
        LiveThread(),
        "alex@example.com",
        store,
        "",
    )
    assert kept == "riley@cedar.example"

    gmail = FakeGmail([])
    created = run_followups(
        Settings(owner_email="alex@example.com", sheet_id="sheet", followup_quiet_days=10),
        dry_run=False,
        today=TODAY,
        gmail=gmail,
        sheets=FakeSheets([list(SHEET_HEADERS), application_to_row(tracked, TODAY)]),
        llm=StubLLM(),
        store=store,
    )
    assert created[0].skipped == ""
    assert gmail.drafts[0]["to"] == "jobs@cedar.example"
    store.close()


def test_secure_delete_is_on_before_bodies_are_scrubbed(tmp_path):
    store = Store(tmp_path / "scrub.sqlite", store_bodies=False)
    row = store._conn.execute("PRAGMA secure_delete").fetchone()
    assert row[0] == 1
    store.close()


def test_followups_are_idempotent_and_dry_run_creates_nothing(tmp_path):
    tracked = Application(
        company="Northwind Labs",
        role="Web Developer",
        source="ZipRecruiter",
        date_applied=date(2026, 11, 1),
        last_update=date(2026, 11, 23),
        status=Status.APPLIED,
        gmail_link="https://mail.google.com/mail/u/0/#all/t-zip",
        thread_id="t-zip",
        thread_ids=["t-zip"],
        key="northwind labs||web developer",
    )
    sheets = FakeSheets([list(SHEET_HEADERS), application_to_row(tracked, TODAY)])
    gmail = FakeGmail([])
    store = Store(tmp_path / "db.sqlite")
    store.save_contact(tracked.key, "riley.example@kindling.example")
    llm = StubLLM()
    preview = run_followups(
        _settings(),
        dry_run=True,
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=llm,
        store=store,
    )
    assert len(preview) == 1
    assert preview[0].dry_run is True
    assert gmail.drafts == []
    assert store.followup_dates() == {}
    assert llm.followup_calls == 0

    created = run_followups(
        _settings(),
        dry_run=False,
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=llm,
        store=store,
    )
    assert len(created) == 1
    assert created[0].draft_id == "draft-1"
    assert gmail.drafts[0]["to"] == "riley.example@kindling.example"
    assert gmail.drafts[0]["thread_id"] == "t-zip"
    assert "Model draft" in gmail.drafts[0]["body"]

    again = run_followups(
        _settings(),
        dry_run=False,
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=llm,
        store=store,
    )
    assert again == []
    assert len(gmail.drafts) == 1
    store.close()
