from datetime import date

from job_tracker.budget import SpendLedger
from job_tracker.classifier import AnthropicClassifier
from job_tracker.cli import app
from job_tracker.config import Settings
from job_tracker.constants import SHEET_HEADERS
from job_tracker.google_io import google_auth_failure
from job_tracker.models import Application, RuleHints, Status
from job_tracker.pipeline import SyncStats, run_daily, run_rebuild
from job_tracker.sheets import application_to_row
from job_tracker.store import Store
from typer.testing import CliRunner

from helpers import StubLLM, message

TODAY = date(2026, 12, 3)
runner = CliRunner()


class _BoomMessages:
    @staticmethod
    def create(**kwargs):
        raise AssertionError("Claude was called")


class _BoomClient:
    messages = _BoomMessages()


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
        self.drafts = []

    def search(self, query):
        return []

    def create_draft(self, *, to, subject, body, thread_id="", message_id=""):
        self.drafts.append({"to": to, "subject": subject, "body": body, "thread_id": thread_id})
        return "draft-1"


def test_budget_stops_before_a_call_and_records_actual_tokens(tmp_path):
    settings = Settings(
        anthropic_model="claude-sonnet-5-5",
        anthropic_input_usd_per_mtok=2,
        anthropic_output_usd_per_mtok=10,
        anthropic_max_usd_per_run=0,
        database_path=tmp_path / "db.sqlite",
    )
    store = Store(tmp_path / "db.sqlite")
    ledger = SpendLedger(store, settings, command="sync", today=TODAY)
    classifier = AnthropicClassifier(_BoomClient(), settings.anthropic_model, budget=ledger)
    result = classifier.classify(
        message(body="We received your application."),
        RuleHints(company="Northwind Labs", role="Web Developer"),
    )
    assert result.method == "budget"
    assert ledger.stopped is True
    assert store.get_classification("m1", "1") is None
    assert store.total_spend_usd() == 0

    open_ledger = SpendLedger(
        store,
        settings.model_copy(update={"anthropic_max_usd_per_run": 1, "anthropic_max_usd_total": 1}),
        command="followups",
        today=TODAY,
    )
    usage = type("Usage", (), {"input_tokens": 1000, "output_tokens": 100})()
    open_ledger.record_message(type("Message", (), {"usage": usage})())
    summary = store.spend_summary()
    assert summary[0]["command"] == "followups"
    assert summary[0]["input_tokens"] == 1000
    assert abs(float(summary[0]["estimated_usd"]) - 0.003) < 1e-9

    capped = SpendLedger(
        store,
        settings.model_copy(update={"anthropic_max_usd_per_run": 1, "anthropic_max_usd_total": 0.003}),
        command="sync",
        today=TODAY,
    )
    assert capped.allow() is False
    store.close()


def test_spend_command_prints_totals_without_message_text(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    store.record_spend(
        day="2026-12-03",
        command="sync",
        model="claude-sonnet-5-5",
        input_tokens=10,
        output_tokens=2,
        estimated_usd=0.00004,
    )
    store.close()
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db.sqlite"))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    result = runner.invoke(app, ["spend"])
    assert result.exit_code == 0, result.output
    assert "2026-12-03 sync calls 1 in 10 out 2 usd 0.0000" in result.stdout
    assert "Total usd" in result.stdout
    assert "subject" not in result.stdout.lower()


def test_replace_drops_unmarked_rows_and_keeps_notes_and_manual(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    sheets = _Sheets(
        [
            [*SHEET_HEADERS, "Manual"],
            ["Junk Co", "", "", "", "", "applied", "", "", "", "", ""],
            ["Kept Notes", "Teacher", "", "", "", "applied", "", "", "", "call Friday", ""],
            ["Kept Manual", "Nurse", "", "", "", "applied", "", "", "", "", "yes"],
        ]
    )
    run_rebuild(
        Settings(database_path=tmp_path / "db.sqlite"),
        today=TODAY,
        sheets=sheets,
        store=store,
        replace=True,
    )
    assert sheets.rows[0][-1] == "Manual"
    companies = [row[0] for row in sheets.rows[1:]]
    assert "Junk Co" not in companies
    assert "Kept Notes" in companies
    assert "Kept Manual" in companies
    kept = run_rebuild(
        Settings(database_path=tmp_path / "db.sqlite"),
        today=TODAY,
        sheets=_Sheets(sheets.rows),
        store=store,
        replace=False,
    )
    assert kept.claude_calls == 0
    store.close()


def test_daily_drafts_in_thread_and_the_command_prints_counts_only(tmp_path, monkeypatch):
    tracked = Application(
        company="Northwind Labs",
        role="Web Developer",
        status=Status.APPLIED,
        date_applied=date(2026, 11, 1),
        last_update=date(2026, 11, 23),
        gmail_link="https://mail.google.com/mail/u/0/#all/t-zip",
        thread_id="t-zip",
        thread_ids=["t-zip"],
        key="northwind labs||web developer",
    )
    sheets = _Sheets([list(SHEET_HEADERS), application_to_row(tracked, TODAY)])
    gmail = _Gmail()
    store = Store(tmp_path / "db.sqlite")
    store.save_contact(tracked.key, "jobs@northwind.example")
    stats, results = run_daily(
        Settings(database_path=store.path, user_name="Alex Example", followup_quiet_days=10),
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=StubLLM(),
        store=store,
        limit=10,
    )
    assert stats.claude_calls == 0
    assert gmail.drafts[0]["thread_id"] == "t-zip"
    assert gmail.drafts[0]["to"] == "jobs@northwind.example"
    assert "Alex Example" in gmail.drafts[0]["body"]
    assert results[0].draft_id == "draft-1"
    tab = sheets.tabs["Follow-ups"]
    assert tab[0] == ["Company", "Role", "Date applied", "Days quiet", "Draft created"]
    assert tab[1][0] == "Northwind Labs"
    assert tab[1][4] == "y"
    store.close()

    def fake(settings, *, limit):
        return SyncStats(fetched=2, claude_calls=0), results

    monkeypatch.setattr("job_tracker.cli.run_daily", fake)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    printed = runner.invoke(app, ["daily"])
    assert printed.exit_code == 0, printed.output
    assert "Follow-ups drafted: 1" in printed.stdout
    assert "Northwind" not in printed.stdout
    assert "Web Developer" not in printed.stdout
    assert "Nothing was sent." in printed.stdout


def test_actions_store_keeps_headers_and_drops_bodies(tmp_path):
    from helpers import message as make_message

    full = Store(tmp_path / "full.sqlite", store_bodies=True)
    email = make_message(
        body="SECRET_BODY please do not persist",
        subject="SECRET_SUBJECT about the role",
        from_addr="Jobs <jobs@northwind.example>",
        to_addr="Alex Example <alex@example.com>",
    )
    full.save_message(email)
    full.close()
    stripped = Store(tmp_path / "full.sqlite", store_bodies=False)
    loaded = stripped.get_message(email.id)
    assert loaded is not None
    assert loaded.body == ""
    assert loaded.subject == ""
    assert loaded.from_addr == email.from_addr
    assert loaded.to_addr == email.to_addr
    assert loaded.thread_id == email.thread_id
    assert "SECRET_BODY" not in stripped.path.read_bytes().decode("utf-8", errors="ignore")
    stripped.close()


def test_long_prompt_is_estimated_higher_and_sheet_total_wins(tmp_path):
    from job_tracker.budget import estimate_input_tokens
    from job_tracker.pipeline import _make_ledger

    short = estimate_input_tokens("Hello")
    long = estimate_input_tokens("x" * 200_000)
    assert long > short
    settings = Settings(
        anthropic_model="claude-sonnet-5-5",
        anthropic_input_usd_per_mtok=2,
        anthropic_output_usd_per_mtok=10,
        anthropic_max_usd_per_run=0.01,
        database_path=tmp_path / "db.sqlite",
    )
    store = Store(tmp_path / "db.sqlite")
    ledger = SpendLedger(store, settings, command="sync", today=TODAY)
    assert ledger.allow(short) is True
    assert ledger.allow(long) is False

    class Meta:
        def __init__(self):
            self.values = {"total_usd": "1.250000", "last_sync": "2026-01-01"}

        def read_meta(self):
            return dict(self.values)

        def write_meta(self, values):
            self.values.update(values)

    sheets = Meta()
    priced = settings.model_copy(update={"anthropic_max_usd_per_run": 5})
    seeded = _make_ledger(store, priced, "sync", TODAY, sheets)
    assert seeded.total_usd == 1.25
    usage = type("Usage", (), {"input_tokens": 1000, "output_tokens": 0})()
    seeded.record_message(type("Message", (), {"usage": usage})())
    assert float(sheets.values["total_usd"]) > 1.25
    store.close()


def test_auth_failure_message_omits_token_text_and_daily_exits_nonzero(monkeypatch):
    token = "ya29" + ".secret-token-value"
    err = google_auth_failure(RuntimeError(token))
    assert token not in str(err)
    assert "secret-token" not in str(err)
    assert "7 days" in str(err)

    def boom(settings, *, limit):
        raise err

    monkeypatch.setattr("job_tracker.cli.run_daily", boom)
    result = runner.invoke(app, ["daily"])
    assert result.exit_code == 1
    assert "ya29" not in result.output
    assert "Google authentication failed" in result.output
