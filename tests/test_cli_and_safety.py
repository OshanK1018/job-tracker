import os
from datetime import date
from pathlib import Path

from job_tracker.cli import app
from job_tracker.config import Settings, load_dotenv_file
from job_tracker.constants import SCOPES
from job_tracker.errors import JobTrackerError
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


def test_scopes_are_readonly_compose_and_sheets():
    assert SCOPES == [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/spreadsheets",
    ]
    joined = " ".join(SCOPES)
    assert "gmail.send" not in joined
    assert "gmail.modify" not in joined
    assert "/auth/mail.google.com" not in joined


def test_source_never_sends_or_mutates_mail():
    banned = (
        "messages().send",
        "drafts().send",
        ".send(",
        "messages().trash",
        "messages().delete",
        "messages().modify",
        "threads().modify",
        "threads().trash",
        "threads().delete",
    )
    chunks = [path.read_text(encoding="utf-8") for path in (ROOT / "job_tracker").rglob("*.py")]
    source = "\n".join(chunks)
    for snippet in banned:
        assert snippet not in source
    from job_tracker.google_io import GmailClient

    assert not hasattr(GmailClient, "send")


def test_gitignore_and_env_example():
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for line in (".env", "token*.json", "credentials*.json", "data/", "*.csv", "!.env.example"):
        assert line in ignore
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY=" in example
    assert "SHEET_ID=" in example
    assert "GOOGLE_CREDENTIALS_PATH=" in example
    assert ("sk-ant" + "-") not in example
    for line in example.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        allowed = {
            "ANTHROPIC_MODEL",
            "GOOGLE_CREDENTIALS_PATH",
            "GOOGLE_TOKEN_PATH",
            "SHEET_TAB",
            "DATABASE_PATH",
            "TRACKER_TIMEZONE",
            "GMAIL_BATCH_SIZE",
            "GMAIL_BATCH_PAUSE_SECONDS",
            "GMAIL_GET_PAUSE_SECONDS",
            "GMAIL_RATE_LIMIT_WAIT_SECONDS",
            "GMAIL_RATE_LIMIT_ATTEMPTS",
            "GMAIL_RATE_LIMIT_BUDGET_SECONDS",
        }
        if key in allowed:
            continue
        if key in {
            "FOLLOWUP_QUIET_DAYS",
            "FOLLOWUP_REDRAFT_DAYS",
            "FOLLOWUP_MAX_AGE_DAYS",
            "FALLBACK_ABORT_AFTER",
        }:
            assert value.strip().isdigit()
            continue
        if key in {
            "ANTHROPIC_INPUT_USD_PER_MILLION",
            "ANTHROPIC_OUTPUT_USD_PER_MILLION",
            "ANTHROPIC_MAX_USD_PER_RUN",
        }:
            if value.strip():
                float(value.strip())
            continue
        assert value.strip() == "", key


def test_repo_has_no_secret_material():
    from secret_scan import scan_secrets

    found = scan_secrets(ROOT)
    for item in found:
        path, _sep, line = item.rpartition(":")
        assert path
        assert line.isdigit()
        assert "\n" not in item
    assert found == []


def test_dotenv_does_not_override_existing_variables(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("ANTHROPIC_API_KEY=from-file\nSHEET_ID=sheet\n", encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "already")
    monkeypatch.delenv("SHEET_ID", raising=False)
    load_dotenv_file(env_file)
    assert os.environ["ANTHROPIC_API_KEY"] == "already"
    assert os.environ["SHEET_ID"] == "sheet"


def test_settings_require_names_missing_values(tmp_path):
    settings = Settings(
        anthropic_api_key="",
        sheet_id="",
        google_credentials_path=tmp_path / "missing.json",
        google_token_path=tmp_path / "missing-token.json",
    )
    try:
        settings.require_for_sync()
    except JobTrackerError as exc:
        text = str(exc)
    else:
        raise AssertionError("expected an error")
    assert "ANTHROPIC_API_KEY" in text
    assert "SHEET_ID" in text


def test_backfill_rejects_a_bad_date():
    result = runner.invoke(app, ["backfill", "--since", "yesterday"])
    assert result.exit_code == 1
    assert "YYYY-MM-DD" in result.stderr


def test_backfill_parses_since(monkeypatch):
    seen = {}

    def fake(settings, since, **kwargs):
        seen["since"] = since
        from job_tracker.pipeline import SyncStats

        return SyncStats(fetched=1, applications=1)

    monkeypatch.setattr("job_tracker.cli.run_backfill", fake)
    result = runner.invoke(app, ["backfill", "--since", "2026-10-20"])
    assert result.exit_code == 0, result.stderr
    assert seen["since"] == date(2026, 10, 20)
    assert "Fetched 1" in result.stdout


def test_followups_dry_run_flag(monkeypatch):
    seen = {}

    def fake(settings, *, dry_run, **kwargs):
        seen["dry_run"] = dry_run
        return []

    monkeypatch.setattr("job_tracker.cli.run_followups", fake)
    result = runner.invoke(app, ["followups", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert seen["dry_run"] is True
    assert "No follow-ups due." in result.stdout
