import os
from datetime import date

import typer

from job_tracker.budget import rates_for_model
from job_tracker.config import Settings
from job_tracker.errors import JobTrackerError
from job_tracker.followups import FollowupResult
from job_tracker.pipeline import (
    SyncStats,
    ambiguous_messages,
    estimate_ambiguous_spend,
    run_backfill,
    run_classify_ambiguous,
    run_daily,
    run_followups,
    run_rebuild,
    run_sync,
)
from job_tracker.quality import parse_deny_domains
from job_tracker.store import open_store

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
def followups(
    dry_run: bool = typer.Option(False, "--dry-run", help="List drafts. Do not create them or call Claude."),
    quiet: bool = typer.Option(False, "--quiet", help="Print counts only."),
    limit: int = typer.Option(10, "--limit", help="Most recent applied rows to draft this run."),
    with_text: bool = typer.Option(
        False,
        "--with-text",
        help="With --dry-run, call Claude and print the draft text.",
    ),
) -> None:
    """Draft follow-ups for applications with no update in 10 or more days."""
    _guard(lambda: _followups(dry_run, quiet=quiet, limit=limit, with_text=with_text))


def _backfill(since: str) -> None:
    stats = run_backfill(Settings.from_env(), parse_since(since))
    _print_stats(stats)


def _sync() -> None:
    _print_stats(run_sync(Settings.from_env()))


@app.command("rebuild-sheet")
def rebuild_sheet(
    since: str = typer.Option("", "--since", help="Optional YYYY-MM-DD clamp for Date applied."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print counts only. Do not write the sheet."),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Drop sheet rows that are not in the rebuild, unless Notes or Manual is set.",
    ),
) -> None:
    """Rewrite the sheet from the local cache. Does not call Claude."""
    _guard(lambda: _rebuild(since, dry_run, replace))


@app.command("classify-ambiguous")
def classify_ambiguous(
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Spend Claude calls. Without this, only print the estimate.",
    ),
    rules_only: bool = typer.Option(
        False,
        "--rules-only",
        help="Decide with local rules. Do not call Claude. Uncertain messages stay out of the sheet.",
    ),
) -> None:
    """Estimate, and optionally run, Claude calls for mail the filters could not decide."""
    _guard(lambda: _classify_ambiguous(yes, rules_only))


def _rebuild(since: str, dry_run: bool, replace: bool) -> None:
    parsed = parse_since(since) if since else None
    stats = run_rebuild(Settings.from_env(), since=parsed, dry_run=dry_run, replace=replace)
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


def _classify_ambiguous(yes: bool, rules_only: bool = False) -> None:
    settings = Settings.from_env()
    store = open_store(settings)
    try:
        pending = ambiguous_messages(
            store,
            parse_deny_domains(settings.deny_domains),
            owner_email=settings.owner_email,
        )
    finally:
        store.close()
    input_rate, output_rate = rates_for_model(
        settings.anthropic_model,
        settings.anthropic_input_usd_per_mtok,
        settings.anthropic_output_usd_per_mtok,
    )
    input_tokens, output_tokens, usd = estimate_ambiguous_spend(
        len(pending),
        model=settings.anthropic_model,
        input_rate=input_rate,
        output_rate=output_rate,
    )
    typer.echo(
        f"Ambiguous messages: {len(pending)}. Model: {settings.anthropic_model}. "
        f"Estimated Claude calls: {len(pending)}. "
        f"Estimated input tokens {input_tokens}. Estimated output tokens {output_tokens}. "
        f"Estimated spend ${usd:.4f}."
    )
    if rules_only:
        _print_stats(run_classify_ambiguous(settings, yes=False, rules_only=True))
        typer.echo("Rules only: Claude was not called.")
        return
    if not yes:
        typer.echo("No Claude calls were made. Re-run with --yes to classify them, or --rules-only.")
        return
    _print_stats(run_classify_ambiguous(settings, yes=True))


def _followups(dry_run: bool, quiet: bool = False, limit: int = 10, with_text: bool = False) -> None:
    results = run_followups(Settings.from_env(), dry_run=dry_run, limit=limit, with_text=with_text)
    _print_followups(results, dry_run=dry_run, quiet=quiet_logs(quiet), with_text=with_text)


@app.command()
def spend() -> None:
    """Print recorded Claude spend by day and command. Counts only."""
    _guard(_spend)


@app.command()
def daily(
    limit: int = typer.Option(10, "--limit", help="Follow-up drafts to create."),
) -> None:
    """Sync, update the sheet, draft a limited set of follow-ups, and list them."""
    _guard(lambda: _daily(limit))


def _spend() -> None:
    settings = Settings.from_env()
    store = open_store(settings)
    try:
        rows = store.spend_summary()
    finally:
        store.close()
    if not rows:
        typer.echo("Spend: no Claude calls recorded.")
        return
    total = 0.0
    for row in rows:
        usd = float(row["estimated_usd"] or 0)
        total += usd
        typer.echo(
            f"{row['day']} {row['command']} calls {row['calls']} "
            f"in {row['input_tokens']} out {row['output_tokens']} usd {usd:.4f}"
        )
    typer.echo(f"Total usd {total:.4f}")


def _daily(limit: int) -> None:
    stats, results = run_daily(Settings.from_env(), limit=limit)
    _print_stats(stats)
    drafted = sum(1 for item in results if item.draft_id)
    skipped = sum(1 for item in results if item.skipped)
    typer.echo(f"Follow-ups drafted: {drafted}. Skipped without an address: {skipped}.")
    typer.echo("Created drafts only. Nothing was sent.")


def quiet_logs(explicit: bool) -> bool:
    """Public CI logs must not contain mail. `--quiet` or CI forces counts only."""
    if explicit:
        return True
    return _env_flag("CI") or _env_flag("GITHUB_ACTIONS")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def _print_followups(
    results: list[FollowupResult],
    *,
    dry_run: bool,
    quiet: bool,
    with_text: bool = False,
) -> None:
    skipped = sum(1 for item in results if item.skipped)
    drafted = [item for item in results if not item.skipped]
    if not results:
        typer.echo("No follow-ups due.")
        return
    if quiet:
        typer.echo(f"Follow-ups due: {len(drafted)}. Skipped without an address: {skipped}.")
        _print_followup_footer(len(drafted), dry_run=dry_run)
        return
    for item in results:
        role = item.role or "(role not listed)"
        typer.echo(f"- {item.company} — {role} ({item.days} days)")
        if item.skipped:
            typer.echo("  Skipped: no address and no thread.")
            continue
        if with_text or not dry_run:
            typer.echo(f"  Subject: {item.subject}")
            typer.echo(item.body)
            typer.echo("")
    _print_followup_footer(len(drafted), dry_run=dry_run)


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
    if stats.claude_unavailable:
        typer.echo(stats.claude_unavailable, err=True)
    if stats.budget_stopped:
        typer.echo(
            "Warning: Claude budget cap reached. Unlabeled messages the rules could not decide "
            "stay queued for the next sync. Uncertain guesses were not written to the sheet.",
            err=True,
        )


def _guard(fn) -> None:
    try:
        fn()
    except JobTrackerError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from None
