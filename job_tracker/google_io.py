import base64
import json
import os
import time
from collections.abc import Callable
from email.message import EmailMessage as MimeEmail
from email.policy import SMTP

from job_tracker.config import Settings
from job_tracker.constants import SCOPES
from job_tracker.errors import JobTrackerError
from job_tracker.models import EmailMessage
from job_tracker.parsing import parse_gmail_message
from job_tracker.sheets import pad_grid, quote_sheet_tab


def render_raw_message(
    *,
    to: str,
    subject: str,
    body: str,
    message_id: str = "",
) -> str:
    message = MimeEmail(policy=SMTP)
    if to.strip():
        message["To"] = to.strip()
    message["Subject"] = " ".join(subject.split())
    if message_id and "@" in message_id:
        reference = message_id if message_id.startswith("<") else f"<{message_id}>"
        message["In-Reply-To"] = reference
        message["References"] = reference
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


_SERVER_STATUSES = {500, 502, 503, 504}
_RATE_LIMIT_REASONS = {"ratelimitexceeded", "userratelimitexceeded", "quotaexceeded"}
_RATE_LIMIT_TEXT = (
    "ratelimitexceeded",
    "userratelimitexceeded",
    "quotaexceeded",
    "quota exceeded",
    "rate limit",
    "too many requests",
    "total query cost",
    "units per minute",
)


def http_status(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status)
    except (TypeError, ValueError):
        return None


def google_error_text(exc: BaseException) -> str:
    """Join every place Gmail stashes a quota reason, including batch callbacks."""
    parts = [str(exc)]
    content = getattr(exc, "content", b"") or b""
    if isinstance(content, bytes):
        parts.append(content.decode(errors="ignore"))
    elif isinstance(content, str):
        parts.append(content)
    details = getattr(exc, "error_details", None)
    if details:
        parts.append(str(details))
    reason = getattr(getattr(exc, "resp", None), "reason", None)
    if reason:
        parts.append(str(reason))
    try:
        payload = json.loads(content.decode() if isinstance(content, bytes) else content or "{}")
    except (UnicodeError, json.JSONDecodeError, AttributeError):
        payload = {}
    if isinstance(payload, dict):
        error = payload.get("error") or {}
        if isinstance(error, dict):
            parts.append(str(error.get("message") or ""))
            parts.append(str(error.get("status") or ""))
            for item in error.get("errors") or []:
                if isinstance(item, dict):
                    parts.append(str(item.get("reason") or ""))
                    parts.append(str(item.get("message") or ""))
    return "\n".join(parts).lower()


def is_rate_limit_error(exc: BaseException) -> bool:
    status = http_status(exc)
    if status == 429:
        return True
    if status != 403:
        return False
    text = google_error_text(exc)
    compact = text.replace(" ", "").replace("_", "")
    if any(reason in compact for reason in _RATE_LIMIT_REASONS):
        return True
    return any(marker in text for marker in _RATE_LIMIT_TEXT)


def is_retryable_google_error(exc: BaseException) -> bool:
    """Rate-limit 403s, every 429, and 5xx. Auth 403s fail immediately."""
    status = http_status(exc)
    if status in _SERVER_STATUSES or status == 429:
        return True
    return is_rate_limit_error(exc)


def retry_after_seconds(exc: BaseException) -> float | None:
    resp = getattr(exc, "resp", None)
    if resp is None:
        return None
    headers: list[dict] = []
    if isinstance(resp, dict):
        headers.append(resp)
    for attr in ("headers",):
        value = getattr(resp, attr, None)
        if isinstance(value, dict):
            headers.append(value)
    for header in headers:
        for key, value in header.items():
            if str(key).lower() != "retry-after":
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
    return None


def rate_limit_delay(exc: BaseException, *, minimum: float) -> float:
    hinted = retry_after_seconds(exc)
    if hinted is None:
        return minimum
    return max(minimum, hinted)


class GmailClient:
    """Read mail and create drafts. This object has no send, trash, or modify method."""

    def __init__(
        self,
        service: object,
        *,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.monotonic,
        batch_size: int = 10,
        batch_pause_seconds: float = 1.0,
        get_pause_seconds: float = 0.25,
        rate_limit_wait_seconds: float = 60.0,
        max_rate_limit_attempts: int = 20,
        rate_limit_budget_seconds: float = 3600.0,
        throttle_seconds: float | None = None,
        max_attempts: int | None = None,
    ):
        self._service = service
        self._sleep = sleep
        self._now = now
        self._started = now()
        self._batch_size = batch_size
        self._batch_pause_seconds = batch_pause_seconds
        self._get_pause_seconds = get_pause_seconds
        if throttle_seconds is not None:
            self._batch_pause_seconds = throttle_seconds
            self._get_pause_seconds = throttle_seconds
        self._rate_limit_wait = max(60.0, rate_limit_wait_seconds)
        self._max_rate_limit_attempts = max_attempts if max_attempts is not None else max_rate_limit_attempts
        self._rate_limit_budget = rate_limit_budget_seconds
        self._rate_limit_hits = 0
        self._server_hits = 0

    def get_profile(self) -> dict:
        return self._execute(lambda: self._service.users().getProfile(userId="me"))

    def search(self, query: str) -> list[EmailMessage]:
        refs = self.list_message_refs(query)
        return self.get_messages([ref["id"] for ref in refs])

    def list_message_refs(self, query: str) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        page_token: str | None = None
        while True:
            token = page_token

            def build(token: str | None = token):
                kwargs: dict[str, object] = {"userId": "me", "q": query, "maxResults": 100}
                if token:
                    kwargs["pageToken"] = token
                return self._service.users().messages().list(**kwargs)

            listed = self._execute(build)
            for item in listed.get("messages", []):
                refs.append({"id": item["id"], "threadId": item.get("threadId", "")})
            page_token = listed.get("nextPageToken")
            if not page_token:
                return refs
            if self._batch_pause_seconds:
                self._sleep(self._batch_pause_seconds)

    def get_messages(
        self,
        message_ids: list[str],
        on_message: Callable[[EmailMessage], None] | None = None,
        message_format: str = "full",
    ) -> list[EmailMessage]:
        found: dict[str, EmailMessage] = {}
        pending = list(dict.fromkeys(message_ids))
        while pending:
            chunk = pending[: self._batch_size]
            rest = pending[self._batch_size :]
            delivered, failed = self._fetch_chunk(chunk, on_message, message_format)
            for message in delivered:
                found[message.id] = message
            if not failed:
                self._rate_limit_hits = 0
                self._server_hits = 0
                pending = rest
                if pending and self._pause_between_chunks():
                    self._sleep(self._pause_between_chunks())
                continue
            for _message_id, exc in failed:
                if not is_retryable_google_error(exc):
                    raise exc
            self._wait_for_retry(failed)
            pending = [message_id for message_id, _exc in failed] + rest
        return [found[message_id] for message_id in message_ids if message_id in found]

    def _pause_between_chunks(self) -> float:
        if getattr(self._service, "new_batch_http_request", None):
            return self._batch_pause_seconds
        return self._get_pause_seconds

    def _execute(self, build_request: Callable[[], object]):
        while True:
            try:
                return build_request().execute(num_retries=3)
            except Exception as exc:
                if not is_retryable_google_error(exc):
                    raise
                self._wait_for_retry([("", exc)])

    def _wait_for_retry(self, failed: list[tuple[str, Exception]]) -> None:
        rate_limits = [exc for _mid, exc in failed if is_rate_limit_error(exc)]
        if rate_limits:
            self._rate_limit_hits += 1
            if self._rate_limit_hits > self._max_rate_limit_attempts:
                raise rate_limits[0]
            delay = max(rate_limit_delay(exc, minimum=self._rate_limit_wait) for exc in rate_limits)
            if self._now() + delay - self._started > self._rate_limit_budget:
                raise rate_limits[0]
            self._sleep(delay)
            return
        self._server_hits += 1
        if self._server_hits > 5:
            raise failed[0][1]
        self._sleep(min(float(2 ** (self._server_hits - 1)), 30.0))

    def _fetch_chunk(
        self,
        message_ids: list[str],
        on_message: Callable[[EmailMessage], None] | None,
        message_format: str,
    ) -> tuple[list[EmailMessage], list[tuple[str, Exception]]]:
        factory = getattr(self._service, "new_batch_http_request", None)
        if factory is None:
            return self._fetch_sequential(message_ids, on_message, message_format)
        return self._fetch_batch(message_ids, factory, on_message, message_format)

    def _fetch_sequential(
        self,
        message_ids: list[str],
        on_message: Callable[[EmailMessage], None] | None,
        message_format: str,
    ) -> tuple[list[EmailMessage], list[tuple[str, Exception]]]:
        delivered: list[EmailMessage] = []
        failed: list[tuple[str, Exception]] = []
        for index, message_id in enumerate(message_ids):
            try:
                payload = self._execute(
                    lambda message_id=message_id: (
                        self._service.users()
                        .messages()
                        .get(userId="me", id=message_id, format=message_format)
                    )
                )
            except Exception as exc:
                if not is_retryable_google_error(exc):
                    raise
                failed.append((message_id, exc))
                if is_rate_limit_error(exc):
                    failed.extend((rest, exc) for rest in message_ids[index + 1 :])
                    break
                continue
            message = parse_gmail_message(payload)
            delivered.append(message)
            if on_message is not None:
                on_message(message)
            if self._get_pause_seconds and index < len(message_ids) - 1:
                self._sleep(self._get_pause_seconds)
        return delivered, failed

    def _fetch_batch(
        self,
        message_ids: list[str],
        factory,
        on_message: Callable[[EmailMessage], None] | None,
        message_format: str,
    ) -> tuple[list[EmailMessage], list[tuple[str, Exception]]]:
        delivered: list[EmailMessage] = []
        failed: list[tuple[str, Exception]] = []

        def callback(request_id, response, exception) -> None:
            if exception is not None:
                failed.append((str(request_id), exception))
                return
            message = parse_gmail_message(response)
            delivered.append(message)
            if on_message is not None:
                on_message(message)

        batch = factory(callback=callback)
        for message_id in message_ids:
            batch.add(
                self._service.users().messages().get(userId="me", id=message_id, format=message_format),
                request_id=message_id,
            )
        try:
            batch.execute()
        except Exception as exc:
            if not is_retryable_google_error(exc):
                raise
            done = {message.id for message in delivered}
            return delivered, [(message_id, exc) for message_id in message_ids if message_id not in done]
        return delivered, failed

    def thread_reply_target(
        self,
        thread_id: str,
        owner_email: str = "",
        relay_domains: str = "",
    ) -> tuple[str, str]:
        """Metadata only: a usable recipient and the latest RFC Message-ID."""
        from job_tracker.followups import choose_reply_target

        thread = self._execute(
            lambda: (
                self._service.users()
                .threads()
                .get(
                    userId="me",
                    id=thread_id,
                    format="metadata",
                    metadataHeaders=["From", "Reply-To", "To", "Cc", "Message-ID"],
                )
            )
        )
        return choose_reply_target(thread.get("messages") or [], owner_email, relay_domains)

    def create_draft(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        thread_id: str = "",
        message_id: str = "",
    ) -> str:
        """Create a draft. This is the only Gmail write. It never sends."""
        if not body.strip():
            raise JobTrackerError("Refusing to create an empty draft.")
        raw = render_raw_message(to=to, subject=subject, body=body, message_id=message_id)
        message: dict[str, object] = {"raw": raw}
        if thread_id:
            message["threadId"] = thread_id
        created = self._service.users().drafts().create(userId="me", body={"message": message}).execute()
        return str(created["id"])


class SheetsClient:
    def __init__(self, service: object, spreadsheet_id: str, tab: str):
        self._service = service
        self._spreadsheet_id = spreadsheet_id
        self._tab = tab

    def ensure_tab(self) -> None:
        meta = self._service.spreadsheets().get(spreadsheetId=self._spreadsheet_id).execute()
        titles = [sheet["properties"]["title"] for sheet in meta.get("sheets", [])]
        if self._tab in titles:
            return
        self._service.spreadsheets().batchUpdate(
            spreadsheetId=self._spreadsheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": self._tab}}}]},
        ).execute()

    def read_rows(self) -> list[list[str]]:
        result = (
            self._service.spreadsheets()
            .values()
            .get(spreadsheetId=self._spreadsheet_id, range=f"{quote_sheet_tab(self._tab)}!A:K")
            .execute()
        )
        return [list(row) for row in result.get("values", [])]

    def write_rows(self, rows: list[list[str]]) -> None:
        existing = self.read_rows()
        height = max(len(existing), len(rows))
        width = max([10, *(len(row) for row in rows)])
        grid = pad_grid(rows, height, width=width)
        self._service.spreadsheets().values().update(
            spreadsheetId=self._spreadsheet_id,
            range=f"{quote_sheet_tab(self._tab)}!A1",
            valueInputOption="RAW",
            body={"values": grid},
        ).execute()

    def write_tab(self, title: str, rows: list[list[str]]) -> None:
        previous = self._tab
        self._tab = title
        try:
            self.ensure_tab()
            self.write_rows(rows)
        finally:
            self._tab = previous

    def read_meta(self) -> dict[str, str]:
        try:
            result = (
                self._service.spreadsheets()
                .values()
                .get(spreadsheetId=self._spreadsheet_id, range="'Meta'!A:B")
                .execute()
            )
        except Exception:
            return {}
        data: dict[str, str] = {}
        for row in result.get("values", []):
            if len(row) >= 2 and str(row[0]).strip():
                data[str(row[0]).strip()] = str(row[1])
        return data

    def write_meta(self, values: dict[str, str]) -> None:
        current = self.read_meta()
        current.update({key: str(value) for key, value in values.items()})
        self._ensure_hidden_tab("Meta")
        rows = [[key, current[key]] for key in sorted(current)]
        self._service.spreadsheets().values().update(
            spreadsheetId=self._spreadsheet_id,
            range="'Meta'!A1",
            valueInputOption="RAW",
            body={"values": rows},
        ).execute()

    def _ensure_hidden_tab(self, title: str) -> None:
        meta = self._service.spreadsheets().get(spreadsheetId=self._spreadsheet_id).execute()
        for sheet in meta.get("sheets", []):
            props = sheet.get("properties", {})
            if props.get("title") == title:
                if not props.get("hidden"):
                    self._hide_sheet(props.get("sheetId"))
                return
        created = (
            self._service.spreadsheets()
            .batchUpdate(
                spreadsheetId=self._spreadsheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": title, "hidden": True}}}]},
            )
            .execute()
        )
        replies = created.get("replies") or []
        if replies and not replies[0].get("addSheet", {}).get("properties", {}).get("hidden"):
            self._hide_sheet(replies[0]["addSheet"]["properties"]["sheetId"])

    def _hide_sheet(self, sheet_id: int | None) -> None:
        if sheet_id is None:
            return
        self._service.spreadsheets().batchUpdate(
            spreadsheetId=self._spreadsheet_id,
            body={
                "requests": [
                    {
                        "updateSheetProperties": {
                            "properties": {"sheetId": sheet_id, "hidden": True},
                            "fields": "hidden",
                        }
                    }
                ]
            },
        ).execute()


def google_auth_failure(exc: BaseException) -> JobTrackerError:
    """Auth failures must not echo tokens. Testing-mode refresh tokens last 7 days."""
    return JobTrackerError(
        "Google authentication failed "
        f"({type(exc).__name__}). "
        "If the Cloud OAuth app is in Testing, refresh tokens expire after 7 days. "
        "Sign in locally again and update GOOGLE_TOKEN_JSON. "
        "Publishing the app to Production stops that 7-day expiry."
    )


def load_credentials(settings: Settings):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if settings.google_token_path.exists():
        creds = Credentials.from_authorized_user_file(str(settings.google_token_path), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as exc:
            raise google_auth_failure(exc) from exc
    if creds and creds.valid and _scopes_ok(creds):
        _write_token(settings, creds)
        return creds
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        raise JobTrackerError(
            "Google authentication failed. "
            "If the Cloud OAuth app is in Testing, refresh tokens expire after 7 days. "
            "Sign in locally again and update GOOGLE_TOKEN_JSON. "
            "Publishing the app to Production stops that 7-day expiry."
        )
    if not settings.google_credentials_path.exists():
        raise JobTrackerError(
            "The saved Google token cannot be used, and the OAuth client file "
            f"was not found at {settings.google_credentials_path}."
        )
    flow = InstalledAppFlow.from_client_secrets_file(
        str(settings.google_credentials_path),
        SCOPES,
    )
    creds = flow.run_local_server(port=0)
    _write_token(settings, creds)
    return creds


def build_gmail_client(settings: Settings) -> GmailClient:
    from googleapiclient.discovery import build

    service = build("gmail", "v1", credentials=load_credentials(settings), cache_discovery=False)
    return GmailClient(
        service,
        batch_size=settings.gmail_batch_size,
        batch_pause_seconds=settings.gmail_batch_pause_seconds,
        get_pause_seconds=settings.gmail_get_pause_seconds,
        rate_limit_wait_seconds=settings.gmail_rate_limit_wait_seconds,
        max_rate_limit_attempts=settings.gmail_rate_limit_attempts,
        rate_limit_budget_seconds=settings.gmail_rate_limit_budget_seconds,
    )


def build_sheets_client(settings: Settings) -> SheetsClient:
    from googleapiclient.discovery import build

    service = build("sheets", "v4", credentials=load_credentials(settings), cache_discovery=False)
    return SheetsClient(service, settings.sheet_id, settings.sheet_tab)


def build_llm(settings: Settings, budget: object | None = None):
    from anthropic import Anthropic

    from job_tracker.classifier import AnthropicClassifier

    client = Anthropic(api_key=settings.anthropic_api_key)
    return AnthropicClassifier(client, settings.anthropic_model, budget=budget)


def _scopes_ok(creds: object) -> bool:
    """Every required scope must be present. An empty list is not valid."""
    granted = set(getattr(creds, "scopes", None) or [])
    return set(SCOPES).issubset(granted)


def _write_token(settings: Settings, creds: object) -> None:
    settings.google_token_path.parent.mkdir(parents=True, exist_ok=True)
    settings.google_token_path.write_text(creds.to_json())
    try:
        settings.google_token_path.chmod(0o600)
    except OSError:
        return
