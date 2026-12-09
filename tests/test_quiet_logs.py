from pathlib import Path

from job_tracker.cli import app, quiet_logs
from job_tracker.followups import FollowupResult
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


def _sample() -> FollowupResult:
    return FollowupResult(
        company="Northwind Labs",
        role="Web Developer",
        days=12,
        subject="Following up on my Web Developer application",
        body="UNIQUE_DRAFT_BODY please keep this out of CI logs",
    )


def _clear_ci(monkeypatch) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def _stub(monkeypatch, results):
    def fake(settings, *, dry_run, **kwargs):
        return results

    monkeypatch.setattr("job_tracker.cli.run_followups", fake)


def test_quiet_flag_prints_counts_only(monkeypatch):
    _clear_ci(monkeypatch)
    _stub(monkeypatch, [_sample()])
    result = runner.invoke(app, ["followups", "--dry-run", "--quiet"])
    assert result.exit_code == 0, result.output
    assert "Follow-ups due: 1." in result.stdout
    assert "Dry run: no drafts were created." in result.stdout
    assert "Northwind Labs" not in result.stdout
    assert "Web Developer" not in result.stdout
    assert "Following up" not in result.stdout
    assert "UNIQUE_DRAFT_BODY" not in result.stdout


def test_verbose_followups_include_the_draft(monkeypatch):
    _clear_ci(monkeypatch)
    _stub(monkeypatch, [_sample()])
    listed = runner.invoke(app, ["followups", "--dry-run"])
    assert listed.exit_code == 0, listed.output
    assert "Northwind Labs" in listed.stdout
    assert "UNIQUE_DRAFT_BODY" not in listed.stdout
    result = runner.invoke(app, ["followups", "--dry-run", "--with-text"])
    assert result.exit_code == 0, result.output
    assert "Northwind Labs" in result.stdout
    assert "UNIQUE_DRAFT_BODY" in result.stdout
    assert "Follow-ups due:" not in result.stdout


def test_github_actions_and_ci_env_are_quiet_without_the_flag(monkeypatch):
    _stub(monkeypatch, [_sample()])
    for name in ("GITHUB_ACTIONS", "CI"):
        _clear_ci(monkeypatch)
        monkeypatch.setenv(name, "true")
        assert quiet_logs(False) is True
        result = runner.invoke(app, ["followups"])
        assert result.exit_code == 0, result.output
        assert "Follow-ups due: 1." in result.stdout
        assert "Created 1 draft(s). Nothing was sent." in result.stdout
        assert "UNIQUE_DRAFT_BODY" not in result.stdout
        assert "Northwind Labs" not in result.stdout


def test_quiet_logs_ignores_false_ci_values(monkeypatch):
    _clear_ci(monkeypatch)
    monkeypatch.setenv("CI", "false")
    monkeypatch.setenv("GITHUB_ACTIONS", "0")
    assert quiet_logs(False) is False
    assert quiet_logs(True) is True


def test_daily_workflow_passes_quiet():
    text = (ROOT / ".github" / "workflows" / "daily.yml").read_text(encoding="utf-8")
    assert "job-tracker daily" in text
    assert "0 13 * * *" in text
    assert "job-tracker-private-db-" in text
    assert "openssl enc -aes-256-cbc -pbkdf2 -iter 600000" in text
    assert "No cached database yet." in text
    assert "DB_ENCRYPTION_KEY" in text
    assert 'STORE_BODIES: "false"' in text
    assert "upload-artifact" not in text
    assert "not be cached" in text
    assert "holds full message bodies" not in text
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "contents: read" in ci
    assert "enable-cache: false" in ci
    assert "job-tracker-private-db-" not in ci
