import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from job_tracker.constants import FETCH_CACHE_VERSION
from job_tracker.models import Classification, EmailMessage


def open_store(settings) -> "Store":
    return Store(settings.database_path, store_bodies=settings.store_bodies)


class Store:
    """Local cache. Message ids and classifications stay on disk, never in git."""

    def __init__(self, path: Path, *, store_bodies: bool = True):
        self.path = Path(path)
        self.store_bodies = store_bodies
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._init()
        if not store_bodies:
            self.scrub_message_bodies()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _init(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS classifications (
                message_id TEXT PRIMARY KEY,
                version TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS followup_drafts (
                app_key TEXT PRIMARY KEY,
                drafted_on TEXT NOT NULL,
                gmail_draft_id TEXT
            );
            CREATE TABLE IF NOT EXISTS contacts (
                app_key TEXT PRIMARY KEY,
                email TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fetched_messages (
                message_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS spend (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                command TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL,
                estimated_usd REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()
        self._migrate_fetch_cache()

    def _migrate_fetch_cache(self) -> None:
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(fetched_messages)")}
        if "cache_version" not in columns:
            self._conn.execute(
                "ALTER TABLE fetched_messages ADD COLUMN cache_version TEXT NOT NULL DEFAULT '1'"
            )
        self._conn.commit()

    def get_message(self, message_id: str) -> EmailMessage | None:
        row = self._conn.execute(
            "SELECT payload, cache_version FROM fetched_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if row is None or row["cache_version"] != FETCH_CACHE_VERSION:
            return None
        return EmailMessage.model_validate_json(row["payload"])

    def save_message(self, email: EmailMessage, *, cache_version: str | None = None) -> None:
        """Persist one fetched message immediately so a later crash can resume."""
        version = FETCH_CACHE_VERSION if cache_version is None else cache_version
        payload = email if self.store_bodies else email.model_copy(update={"body": "", "subject": ""})
        self._conn.execute(
            """
            INSERT INTO fetched_messages (message_id, payload, fetched_at, cache_version)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                payload = excluded.payload,
                fetched_at = excluded.fetched_at,
                cache_version = excluded.cache_version
            """,
            (email.id, payload.model_dump_json(), datetime.now(UTC).isoformat(), version),
        )
        self._conn.commit()

    def messages_for_thread(self, thread_id: str) -> list[EmailMessage]:
        if not thread_id:
            return []
        return [email for email in self.list_messages() if email.thread_id == thread_id]

    def scrub_message_bodies(self) -> None:
        """Drop subjects and bodies already on disk. Ids, addresses, and dates stay."""
        self._conn.execute("PRAGMA secure_delete=ON")
        rows = self._conn.execute("SELECT message_id, payload FROM fetched_messages").fetchall()
        for row in rows:
            email = EmailMessage.model_validate_json(row["payload"])
            if not email.body and not email.subject:
                continue
            stripped = email.model_copy(update={"body": "", "subject": ""})
            self._conn.execute(
                "UPDATE fetched_messages SET payload = ? WHERE message_id = ?",
                (stripped.model_dump_json(), row["message_id"]),
            )
        self._conn.commit()
        self._conn.execute("VACUUM")

    def get_classification(self, message_id: str, version: str) -> Classification | None:
        row = self._conn.execute(
            "SELECT version, payload FROM classifications WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        if row is None or row["version"] != version:
            return None
        return Classification.model_validate_json(row["payload"])

    def save_classification(self, message_id: str, classification: Classification, version: str) -> None:
        self._conn.execute(
            """
            INSERT INTO classifications (message_id, version, payload, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                version = excluded.version,
                payload = excluded.payload,
                created_at = excluded.created_at
            """,
            (message_id, version, classification.model_dump_json(), datetime.now(UTC).isoformat()),
        )
        self._conn.commit()

    def followup_dates(self) -> dict[str, date]:
        rows = self._conn.execute("SELECT app_key, drafted_on FROM followup_drafts").fetchall()
        return {row["app_key"]: date.fromisoformat(row["drafted_on"]) for row in rows}

    def save_followup(self, app_key: str, drafted_on: date, draft_id: str) -> None:
        self._conn.execute(
            """
            INSERT INTO followup_drafts (app_key, drafted_on, gmail_draft_id)
            VALUES (?, ?, ?)
            ON CONFLICT(app_key) DO UPDATE SET
                drafted_on = excluded.drafted_on,
                gmail_draft_id = excluded.gmail_draft_id
            """,
            (app_key, drafted_on.isoformat(), draft_id),
        )
        self._conn.commit()

    def save_contact(self, app_key: str, email: str) -> None:
        if not app_key or not email:
            return
        self._conn.execute(
            """
            INSERT INTO contacts (app_key, email) VALUES (?, ?)
            ON CONFLICT(app_key) DO UPDATE SET email = excluded.email
            """,
            (app_key, email),
        )
        self._conn.commit()

    def get_contact(self, app_key: str) -> str:
        row = self._conn.execute("SELECT email FROM contacts WHERE app_key = ?", (app_key,)).fetchone()
        if row is None:
            return ""
        return row["email"]

    def list_messages(self) -> list[EmailMessage]:
        rows = self._conn.execute(
            "SELECT payload, cache_version FROM fetched_messages ORDER BY fetched_at"
        ).fetchall()
        messages: list[EmailMessage] = []
        for row in rows:
            if row["cache_version"] != FETCH_CACHE_VERSION:
                continue
            messages.append(EmailMessage.model_validate_json(row["payload"]))
        return messages

    def list_classifications(self, version: str) -> dict[str, Classification]:
        rows = self._conn.execute(
            "SELECT message_id, payload FROM classifications WHERE version = ?",
            (version,),
        ).fetchall()
        return {row["message_id"]: Classification.model_validate_json(row["payload"]) for row in rows}

    def record_spend(
        self,
        *,
        day: str,
        command: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        estimated_usd: float,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO spend (day, command, model, input_tokens, output_tokens, estimated_usd, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (day, command, model, input_tokens, output_tokens, estimated_usd, datetime.now(UTC).isoformat()),
        )
        self._conn.commit()

    def total_spend_usd(self) -> float:
        row = self._conn.execute("SELECT COALESCE(SUM(estimated_usd), 0) AS total FROM spend").fetchone()
        return float(row["total"])

    def spend_summary(self) -> list[dict[str, object]]:
        rows = self._conn.execute(
            """
            SELECT day, command,
                   COUNT(*) AS calls,
                   SUM(input_tokens) AS input_tokens,
                   SUM(output_tokens) AS output_tokens,
                   SUM(estimated_usd) AS estimated_usd
            FROM spend
            GROUP BY day, command
            ORDER BY day, command
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        return row["value"]

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        self._conn.commit()
