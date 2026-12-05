import os
from datetime import date

import typer

from job_tracker.config import Settings
from job_tracker.errors import JobTrackerError
from job_tracker.followups import FollowupResult
from job_tracker.pipeline import (
    SyncStats,
    ambiguous_messages,
    estimate_ambiguous_spend,
    run_backfill,
    run_classify_ambiguous,
    run_followups,
    run_rebuild,
    run_sync,
)
from job_tracker.quality import parse_deny_domains
from job_tracker.store import Store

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


@app.command("rebuild-sheet")
def rebuild_sheet(
    since: str = typer.Option("", "--since", help="Optional YYYY-MM-DD clamp for Date applied."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print counts only. Do not write the sheet."),
) -> None:
    """Rewrite the sheet from the local cache. Does not call Claude."""
    _guard(lambda: _rebuild(since, dry_run))


@app.command("classify-ambiguous")
def classify_ambiguous(
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Spend Claude calls. Without this, only print the estimate.",
    ),
) -> None:
    """Estimate, and optionally run, Claude calls for mail the filters could not decide."""
    _guard(lambda: _classify_ambiguous(yes))


def _rebuild(since: str, dry_run: bool) -> None:
    parsed = parse_since(since) if since else None
    stats = run_rebuild(Settings.from_env(), since=parsed, dry_run=dry_run)
    counts = stats.status_counts or {}
    typer.echo(f"Rows: {stats.applications}")
    typer.echo(f"Applied: {counts.get('applied', 0)}")
    typer.echo(f"Rejected: {counts.get('rejected', 0)}")
    typer.echo(f"Interview: {counts.get('interview', 0)}")
    typer.echo(f"Needs action: {counts.get('needs_action', 0)}")
    typer.echo(f"Follow-ups due: {stats.followups_due}")
    typer.echo("Drops:")
    for reason, count in sorted((stats.drops or {}).items()):
        typer.echo(f"  {reason}: {count}")
    typer.echo("Claude calls: 0")
    if dry_run:
        typer.echo("Dry run: the sheet was not written.")


def _classify_ambiguous(yes: bool) -> None:
    settings = Settings.from_env()
    store = Store(settings.database_path)
    try:
        pending = ambiguous_messages(store, parse_deny_domains(settings.deny_domains))
    finally:
        store.close()
    input_tokens, output_tokens, usd = estimate_ambiguous_spend(len(pending))
    typer.echo(
        f"Ambiguous messages: {len(pending)}. Estimated Claude calls: {len(pending)}. "
        f"Estimated input tokens {input_tokens}. Estimated output tokens {output_tokens}. "
        f"Estimated spend ${usd:.4f}."
    )
    if not yes:
        typer.echo("No Claude calls were made. Re-run with --yes to classify them.")
        return
    _print_stats(run_classify_ambiguous(settings, yes=True))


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
        f"Applications in this batch {stats.applications}. "
        f"Claude calls {stats.claude_calls}. "
        f"Input tokens {stats.input_tokens}. Output tokens {stats.output_tokens}. "
        f"Estimated spend ${stats.estimated_usd():.4f}."
    )


def _guard(fn) -> None:
    try:
        fn()
    except JobTrackerError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from None
