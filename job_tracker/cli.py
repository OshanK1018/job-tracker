import os
from datetime import date

import typer

from job_tracker.config import Settings
from job_tracker.errors import JobTrackerError
from job_tracker.followups import FollowupResult
from job_tracker.pipeline import SyncStats, run_backfill, run_followups, run_sync

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help=(
        "Track job-application email in a Google Sheet. "
        "Reads mail and creates Gmail drafts. Never sends, deletes, archives, or relabels mail."
    ),
)


@app.command()
def backfill(
    since: str = typer.Option(..., "--since", help="Include mail on or after this date (YYYY-MM-DD)."),
) -> None:
    """Fetch job mail on or after a date, classify it, and update the sheet."""
    _guard(lambda: _backfill(since))


@app.command()
def sync() -> None:
    """Fetch mail since the last sync and update the sheet."""
    _guard(_sync)


@app.command()
def followups(dry_run: bool = False, quiet: bool = False) -> None:
    """Draft follow-ups for applications with no update in 10 or more days."""
    _guard(lambda: _followups(dry_run, quiet=quiet))


def _backfill(since: str) -> None:
    stats = run_backfill(Settings.from_env(), parse_since(since))
    _print_stats(stats)


def _sync() -> None:
    _print_stats(run_sync(Settings.from_env()))


def _followups(dry_run: bool, quiet: bool = False) -> None:
    results = run_followups(Settings.from_env(), dry_run=dry_run)
    _print_followups(results, dry_run=dry_run, quiet=quiet_logs(quiet))


def quiet_logs(explicit: bool) -> bool:
    """Public CI logs must not contain mail. `--quiet` or CI forces counts only."""
    if explicit:
        return True
    return _env_flag("CI") or _env_flag("GITHUB_ACTIONS")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def _print_followups(results: list[FollowupResult], *, dry_run: bool, quiet: bool) -> None:
    if not results:
        typer.echo("No follow-ups due.")
        return
    if quiet:
        typer.echo(f"Follow-ups due: {len(results)}.")
        _print_followup_footer(len(results), dry_run=dry_run)
        return
    for item in results:
        role = item.role or "(role not listed)"
        typer.echo(f"- {item.company} — {role} ({item.days} days)")
        typer.echo(f"  Subject: {item.subject}")
        typer.echo(item.body)
        typer.echo("")
    _print_followup_footer(len(results), dry_run=dry_run)


def _print_followup_footer(count: int, *, dry_run: bool) -> None:
    if dry_run:
        typer.echo("Dry run: no drafts were created.")
    else:
        typer.echo(f"Created {count} draft(s). Nothing was sent.")


def parse_since(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise JobTrackerError(f"Invalid date {value!r}. Use YYYY-MM-DD.") from exc


def _print_stats(stats: SyncStats) -> None:
    typer.echo(
        f"Fetched {stats.fetched}. Mail cache {stats.messages_cached}. "
        f"Gmail gets {stats.messages_fetched}. Excluded {stats.excluded}. "
        f"Cached classifications {stats.cached}. "
        f"Rules {stats.classified_rules}. Model {stats.classified_llm}. "
        f"Fallbacks {stats.classified_fallback}. "
        f"Dropped without a company {stats.dropped_without_company}. "
        f"Applications in this batch {stats.applications}."
    )


def _guard(fn) -> None:
    try:
        fn()
    except JobTrackerError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from None
