import os
from pathlib import Path

from pydantic import BaseModel

from job_tracker.errors import JobTrackerError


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


class Settings(BaseModel):
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-5"
    google_credentials_path: Path = Path("credentials.json")
    google_token_path: Path = Path("token.json")
    sheet_id: str = ""
    sheet_tab: str = "Applications"
    owner_email: str = ""
    database_path: Path = Path("data/job_tracker.sqlite")
    followup_quiet_days: int = 10
    followup_redraft_days: int = 7
    sync_overlap_days: int = 1
    initial_sync_days: int = 14
    timezone: str = "America/New_York"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv_file(Path(".env"))
        return cls(
            anthropic_api_key=_env("ANTHROPIC_API_KEY"),
            anthropic_model=_env("ANTHROPIC_MODEL", "claude-sonnet-4-5") or "claude-sonnet-4-5",
            google_credentials_path=Path(_env("GOOGLE_CREDENTIALS_PATH", "credentials.json")),
            google_token_path=Path(_env("GOOGLE_TOKEN_PATH", "token.json")),
            sheet_id=_env("SHEET_ID"),
            sheet_tab=_env("SHEET_TAB", "Applications") or "Applications",
            owner_email=_env("OWNER_EMAIL"),
            database_path=Path(_env("DATABASE_PATH", "data/job_tracker.sqlite")),
            followup_quiet_days=_env_int("FOLLOWUP_QUIET_DAYS", 10),
            followup_redraft_days=_env_int("FOLLOWUP_REDRAFT_DAYS", 7),
            sync_overlap_days=_env_int("SYNC_OVERLAP_DAYS", 1),
            initial_sync_days=_env_int("INITIAL_SYNC_DAYS", 14),
            timezone=_env("TRACKER_TIMEZONE") or _env("TZ") or "America/New_York",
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
