"""Budget stops must not orphan mail or invent sheet statuses."""

from datetime import date, timedelta

from job_tracker.budget import SpendLedger
from job_tracker.classifier import AnthropicClassifier, request_sampling
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION, SHEET_HEADERS
from job_tracker.followups import _usable_address
from job_tracker.mail import split_address
from job_tracker.models import Status
from job_tracker.pipeline import ambiguous_messages, run_classify_ambiguous, run_daily, run_sync
from job_tracker.quality import (
    DEFAULT_DENY_DOMAINS,
    is_relay_domain,
    pre_claude_skip,
    sanitize_company,
    sanitize_role,
)
from job_tracker.store import Store
from job_tracker.tracker import merge_applications

from helpers import classification, dt, message

TODAY = date(2026, 12, 16)


class _Boom:
    class messages:
        @staticmethod
        def create(**kwargs):
            raise AssertionError("Claude was called")


class _Sheets:
    def __init__(self, rows):
        self.rows = rows
        self.tabs = {}

    def ensure_tab(self):
        return None

    def read_rows(self):
        return self.rows

    def write_rows(self, rows):
        self.rows = rows

    def write_tab(self, title, rows):
        self.tabs[title] = rows


class _Gmail:
    def __init__(self):
        self.queries = []
        self.drafts = []

    def search(self, query):
        self.queries.append(query)
        return []

    def create_draft(self, *, to, subject, body, thread_id="", message_id=""):
        self.drafts.append({"to": to})
        return "draft-1"


def _settings(tmp_path, **kwargs):
    base = dict(
        sheet_id="sheet",
        database_path=tmp_path / "db.sqlite",
        anthropic_model="claude-sonnet-5-5",
        anthropic_max_usd_per_run=0,
        followup_quiet_days=10,
        owner_email="alex@example.com",
    )
    base.update(kwargs)
    return Settings(**base)


def test_budget_stop_keeps_last_sync_and_retries_unlabeled(tmp_path):
    email = message(
        id="orphan",
        subject="Update on your application",
        body="We are still reviewing candidates for the role.",
        from_addr="Jobs <jobs@northwind.example>",
        date=dt("2026-12-01"),
    )
    store = Store(tmp_path / "db.sqlite")
    store.save_message(email)
    store.set_meta("last_sync", (TODAY - timedelta(days=5)).isoformat())
    gmail = _Gmail()
    sheets = _Sheets([list(SHEET_HEADERS)])
    settings = _settings(tmp_path)
    ledger = SpendLedger(store, settings, command="sync", today=TODAY)
    llm = AnthropicClassifier(_Boom(), settings.anthropic_model, budget=ledger)
    stats = run_sync(settings, today=TODAY, gmail=gmail, sheets=sheets, llm=llm, store=store)
    assert stats.budget_stopped is True
    assert store.get_meta("last_sync") == (TODAY - timedelta(days=5)).isoformat()
    assert store.get_classification(email.id, LOGIC_VERSION) is None
    assert all(row[0] != "Northwind" for row in sheets.rows)

    class _Answer:
        class messages:
            @staticmethod
            def create(**kwargs):
                return type(
                    "Resp",
                    (),
                    {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "record_classification",
                                "input": {
                                    "company": "Northwind Labs",
                                    "role": "Nurse",
                                    "status": "applied",
                                    "confidence": 0.8,
                                    "reason": "reviewing",
                                    "is_application": True,
                                },
                            }
                        ],
                        "usage": type("U", (), {"input_tokens": 10, "output_tokens": 5})(),
                    },
                )()

    open_settings = _settings(tmp_path, anthropic_max_usd_per_run=1)
    again = run_sync(
        open_settings,
        today=TODAY,
        gmail=_Gmail(),
        sheets=_Sheets([list(SHEET_HEADERS)]),
        llm=AnthropicClassifier(_Answer(), "claude-sonnet-5-5"),
        store=store,
    )
    assert again.budget_stopped is False
    assert store.get_classification(email.id, LOGIC_VERSION) is not None
    assert store.get_meta("last_sync") == TODAY.isoformat()
    store.close()


def test_classify_ambiguous_includes_unlabeled_and_estimate_is_free(tmp_path):
    email = message(
        id="need-model",
        subject="Update on your application",
        body="Please review the attached materials for the role.",
        from_addr="Jobs <jobs@northwind.example>",
    )
    retail = message(
        id="course",
        thread_id="t-course",
        from_addr="Educative <news@educative.io>",
        subject="New course",
        body="Unsubscribe from these lessons.",
    )
    store = Store(tmp_path / "amb.sqlite")
    store.save_message(email)
    store.save_message(retail)
    pending = ambiguous_messages(store, set(DEFAULT_DENY_DOMAINS))
    assert [item[0].id for item in pending] == ["need-model"]
    stats = run_classify_ambiguous(_settings(tmp_path, anthropic_api_key=""), yes=False, store=store)
    assert stats.claude_calls == 0
    store.close()


def test_denylist_runs_before_claude_and_keeps_ats_and_gmail(tmp_path):
    assert "gmail.com" not in DEFAULT_DENY_DOMAINS
    promo = message(from_addr="News <a@jobalert.indeed.com>", subject="Jobs you may like", body="Unsubscribe")
    course = message(from_addr="Owl <a@scholarshipowl.com>", subject="Aid", body="Apply today")
    ats = message(
        from_addr="Greenhouse <no-reply@greenhouse.io>",
        subject="Thank you for applying",
        body="We received your application.",
    )
    gmail = message(from_addr="Sam <sam@gmail.com>", subject="Hello", body="Resume attached.")
    deny = set(DEFAULT_DENY_DOMAINS)
    assert pre_claude_skip(promo, deny) == "denylist"
    assert pre_claude_skip(course, deny) == "denylist"
    assert pre_claude_skip(ats, deny) == ""
    assert pre_claude_skip(gmail, deny) == ""


def test_model_price_table_and_haiku_thinking(tmp_path):
    assert request_sampling("claude-haiku-5-5")["thinking"] == {"type": "adaptive"}
    assert request_sampling("claude-sonnet-5-5")["thinking"] == {"type": "between_tools"}
    haiku = Settings(anthropic_model="claude-haiku-5-5", database_path=tmp_path / "p.sqlite")
    store = Store(tmp_path / "p.sqlite")
    ledger = SpendLedger(store, haiku, command="sync", today=TODAY)
    assert ledger.input_rate == 0.10
    assert ledger.output_rate == 0.50
    override = Settings(
        anthropic_model="claude-haiku-5-5",
        anthropic_input_usd_per_mtok=3,
        database_path=tmp_path / "p.sqlite",
    )
    forced = SpendLedger(store, override, command="sync", today=TODAY)
    assert forced.input_rate == 3
    store.close()


def test_company_and_role_cleanup_and_unknown_board_fold():
    assert sanitize_company("Columbia Bank using ADP services") == "Columbia Bank"
    assert sanitize_company("Hiring Team") is None
    assert sanitize_company("this time") is None
    assert sanitize_company("Cambium Learning Workday") == "Cambium Learning"
    assert sanitize_company("HRIS Flagstar") == "Flagstar"
    assert sanitize_company("Canonical and our products") == "Canonical"
    assert sanitize_company("affirm.com Recruiting") == "affirm"
    assert sanitize_company("Constructive Dialogue Institute and") == "Constructive Dialogue Institute"
    assert sanitize_company("Wilson, Michelle") is None
    from job_tracker.quality import resolve_company_and_source

    person, _source = resolve_company_and_source(
        message(from_addr="Alissa Nial <alissa.nial@northwind.example>"),
        "Alissa Nial",
        "Email",
    )
    assert person == "Northwind"
    assert sanitize_role("position ofTechnician") == "Technician"
    assert sanitize_role("position of Logistics Coordinator") == "Logistics Coordinator"
    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Northwind Labs", role="Nurse", status=Status.APPLIED),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-10-02")),
                classification(company="Unknown (Indeed)", role="Nurse", status=Status.REJECTED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-03")),
                classification(company="MTA Headquarters", role=""),
            ),
            (
                message(id="m4", thread_id="t4", date=dt("2026-10-04")),
                classification(company="MTA", role="Operator", status=Status.APPLIED),
            ),
        ]
    )
    by_company = {app.company: app for app in apps}
    assert "Unknown (Indeed)" not in by_company
    assert by_company["Northwind Labs"].status == Status.REJECTED
    assert len([app for app in apps if "mta" in app.company.lower()]) == 1


def test_notification_address_is_not_a_followup_recipient():
    assert (
        _usable_address(
            "alerts@notification.capitalone.com",
            "",
            split_address,
            is_relay_domain,
        )
        == ""
    )


def test_daily_skips_drafts_when_the_budget_stops(tmp_path):
    email = message(
        id="need",
        subject="Update on your application",
        body="We are still reviewing candidates for the role.",
        from_addr="Jobs <jobs@northwind.example>",
    )
    from job_tracker.models import Application
    from job_tracker.sheets import application_to_row

    tracked = Application(
        company="Cedar Labs",
        role="Web Developer",
        status=Status.APPLIED,
        date_applied=date(2026, 11, 1),
        last_update=date(2026, 11, 1),
        gmail_link="https://mail.google.com/mail/u/0/#all/t9",
        thread_id="t9",
        key="cedar labs||web developer",
    )
    store = Store(tmp_path / "daily.sqlite")
    store.save_message(email)
    store.save_contact(tracked.key, "jobs@cedar.example")
    gmail = _Gmail()
    sheets = _Sheets([list(SHEET_HEADERS), application_to_row(tracked, TODAY)])
    settings = _settings(tmp_path)
    ledger = SpendLedger(store, settings, command="sync", today=TODAY)
    stats, results = run_daily(
        settings,
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=AnthropicClassifier(_Boom(), "claude-sonnet-5-5", budget=ledger),
        store=store,
    )
    assert stats.budget_stopped is True
    assert results == []
    assert gmail.drafts == []
    store.close()
