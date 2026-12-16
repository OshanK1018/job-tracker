import os
from pathlib import Path

from pydantic import BaseModel

from job_tracker.errors import JobTrackerError

# claude-sonnet-4-5 was retired on 2026-11-30. The replacement is Claude Sonnet 5.5.
# https://platform.claude.com/docs/en/models/overview
# https://platform.claude.com/docs/en/about-claude/model-deprecations
# https://platform.claude.com/docs/en/models/sonnet-5-5/migration-guide
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"


def load_dotenv_file(path: Path = Path(".env")) -> None:
    """Load KEY=VALUE lines. Existing environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise JobTrackerError(f"{name} must be an integer, got {raw!r}.") from exc


def _store_bodies_from_env() -> bool:
    """Actions defaults to headers only. A local run keeps bodies unless told not to."""
    raw = _env("STORE_BODIES")
    if raw:
        return raw.lower() in {"1", "true", "yes"}
    actions = os.environ.get("GITHUB_ACTIONS", "").strip().lower()
    if actions in {"1", "true", "yes"}:
        return False
    return True


def _optional_float(name: str) -> float | None:
    raw = _env(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise JobTrackerError(f"{name} must be a number, got {raw!r}.") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env(name, str(default))
    try:
        return float(raw)
    except ValueError as exc:
        raise JobTrackerError(f"{name} must be a number, got {raw!r}.") from exc


class Settings(BaseModel):
    anthropic_api_key: str = ""
    anthropic_model: str = DEFAULT_ANTHROPIC_MODEL
    google_credentials_path: Path = Path("credentials.json")
    google_token_path: Path = Path("token.json")
    sheet_id: str = ""
    sheet_tab: str = "Applications"
    owner_email: str = ""
    database_path: Path = Path("data/job_tracker.sqlite")
    followup_quiet_days: int = 10
    followup_redraft_days: int = 7
    followup_max_age_days: int = 60
    store_bodies: bool = True
    sync_overlap_days: int = 1
    initial_sync_days: int = 14
    timezone: str = "America/New_York"
    gmail_batch_size: int = 10
    gmail_batch_pause_seconds: float = 1.0
    gmail_get_pause_seconds: float = 0.25
    gmail_rate_limit_wait_seconds: float = 60.0
    gmail_rate_limit_attempts: int = 20
    gmail_rate_limit_budget_seconds: float = 3600.0
    fallback_abort_after: int = 3
    deny_domains: str = ""
    relay_domains: str = ""
    user_name: str = ""
    # None means "use the price table for anthropic_model".
    anthropic_input_usd_per_mtok: float | None = None
    anthropic_output_usd_per_mtok: float | None = None
    anthropic_max_usd_per_run: float = 0.25
    anthropic_max_usd_total: float | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv_file(Path(".env"))
        return cls(
            anthropic_api_key=_env("ANTHROPIC_API_KEY"),
            anthropic_model=_env("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL) or DEFAULT_ANTHROPIC_MODEL,
            google_credentials_path=Path(_env("GOOGLE_CREDENTIALS_PATH", "credentials.json")),
            google_token_path=Path(_env("GOOGLE_TOKEN_PATH", "token.json")),
            sheet_id=_env("SHEET_ID"),
            sheet_tab=_env("SHEET_TAB", "Applications") or "Applications",
            owner_email=_env("OWNER_EMAIL"),
            database_path=Path(_env("DATABASE_PATH", "data/job_tracker.sqlite")),
            followup_quiet_days=_env_int("FOLLOWUP_QUIET_DAYS", 10),
            followup_redraft_days=_env_int("FOLLOWUP_REDRAFT_DAYS", 7),
            followup_max_age_days=_env_int("FOLLOWUP_MAX_AGE_DAYS", 60),
            store_bodies=_store_bodies_from_env(),
            sync_overlap_days=_env_int("SYNC_OVERLAP_DAYS", 1),
            initial_sync_days=_env_int("INITIAL_SYNC_DAYS", 14),
            timezone=_env("TRACKER_TIMEZONE") or _env("TZ") or "America/New_York",
            gmail_batch_size=_env_int("GMAIL_BATCH_SIZE", 10),
            gmail_batch_pause_seconds=_env_float("GMAIL_BATCH_PAUSE_SECONDS", 1.0),
            gmail_get_pause_seconds=_env_float("GMAIL_GET_PAUSE_SECONDS", 0.25),
            gmail_rate_limit_wait_seconds=_env_float("GMAIL_RATE_LIMIT_WAIT_SECONDS", 60.0),
            gmail_rate_limit_attempts=_env_int("GMAIL_RATE_LIMIT_ATTEMPTS", 20),
            gmail_rate_limit_budget_seconds=_env_float("GMAIL_RATE_LIMIT_BUDGET_SECONDS", 3600.0),
            fallback_abort_after=_env_int("FALLBACK_ABORT_AFTER", 3),
            deny_domains=_env("JOB_DENY_DOMAINS"),
            relay_domains=_env("JOB_RELAY_DOMAINS"),
            user_name=_env("USER_NAME"),
            anthropic_input_usd_per_mtok=_optional_float("ANTHROPIC_INPUT_USD_PER_MILLION"),
            anthropic_output_usd_per_mtok=_optional_float("ANTHROPIC_OUTPUT_USD_PER_MILLION"),
            anthropic_max_usd_per_run=_env_float("ANTHROPIC_MAX_USD_PER_RUN", 0.25),
            anthropic_max_usd_total=_optional_float("ANTHROPIC_MAX_USD_TOTAL"),
        )

    def require_google_files(self) -> None:
        if self.google_token_path.exists() or self.google_credentials_path.exists():
            return
        raise JobTrackerError(
            "Google OAuth client file was not found at "
            f"{self.google_credentials_path}. Download a Desktop app client "
            "from Google Cloud Console and see the README setup steps."
        )

    def require_for_sync(self) -> None:
        missing = []
        if not self.anthropic_api_key:
            missing.append("ANTHROPIC_API_KEY")
        if not self.sheet_id:
            missing.append("SHEET_ID")
        if missing:
            raise JobTrackerError("Missing environment variables: " + ", ".join(missing))
        self.require_google_files()

    def require_for_followups(self, *, dry_run: bool) -> None:
        if not self.sheet_id:
            raise JobTrackerError("Missing environment variable: SHEET_ID")
        if not dry_run and not self.anthropic_api_key:
            raise JobTrackerError("Missing environment variable: ANTHROPIC_API_KEY")
        self.require_google_files()
