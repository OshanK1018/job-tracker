import base64
import json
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


def render_raw_message(*, to: str, subject: str, body: str) -> str:
    message = MimeEmail(policy=SMTP)
    if to.strip():
        message["To"] = to.strip()
    message["Subject"] = " ".join(subject.split())
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}


def is_retryable_google_error(exc: BaseException) -> bool:
    """403 rate limits, 429, and 5xx are retried. Other 403s are not."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        status = int(status)
    except (TypeError, ValueError):
        return False
    if status in _RETRYABLE_STATUSES:
        return True
    if status != 403:
        return False
    reason = _google_error_reason(exc)
    return reason in _RATE_LIMIT_REASONS


def _google_error_reason(exc: BaseException) -> str:
    content = getattr(exc, "content", b"") or b""
    if isinstance(content, str):
        content = content.encode()
    try:
        payload = json.loads(content.decode())
    except (UnicodeError, json.JSONDecodeError):
        return ""
    errors = (payload.get("error") or {}).get("errors") or []
    if errors and isinstance(errors[0], dict):
        return str(errors[0].get("reason") or "")
    return ""


def execute_with_retry(
    build_request: Callable[[], object],
    *,
    sleep: Callable[[float], None],
    attempts: int = 6,
    base_delay: float = 1.0,
):
    """Call execute(num_retries=...) and back off on rate limits and 5xx."""
    delay = base_delay
    for attempt in range(attempts):
        try:
            request = build_request()
            try:
                return request.execute(num_retries=3)
            except TypeError:
                return request.execute()
        except Exception as exc:
            if not is_retryable_google_error(exc) or attempt == attempts - 1:
                raise
            sleep(delay)
            delay = min(delay * 2, 60)
    raise RuntimeError("retry loop exited without a result")


class GmailClient:
    """Read mail and create drafts. This object has no send, trash, or modify method."""

    def __init__(
        self,
        service: object,
        *,
        sleep: Callable[[float], None] = time.sleep,
        throttle_seconds: float = 0.2,
        batch_size: int = 25,
        max_attempts: int = 6,
    ):
        self._service = service
        self._sleep = sleep
        self._throttle_seconds = throttle_seconds
        self._batch_size = batch_size
        self._max_attempts = max_attempts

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

            listed = execute_with_retry(build, sleep=self._sleep, attempts=self._max_attempts)
            for item in listed.get("messages", []):
                refs.append({"id": item["id"], "threadId": item.get("threadId", "")})
            page_token = listed.get("nextPageToken")
            if not page_token:
                return refs
            if self._throttle_seconds:
                self._sleep(self._throttle_seconds)

    def get_messages(
        self,
        message_ids: list[str],
        on_message: Callable[[EmailMessage], None] | None = None,
    ) -> list[EmailMessage]:
        found: dict[str, EmailMessage] = {}
        pending = list(dict.fromkeys(message_ids))
        attempts: dict[str, int] = {}
        while pending:
            chunk = pending[: self._batch_size]
            rest = pending[self._batch_size :]
            delivered, failed = self._fetch_chunk(chunk, on_message)
            for message in delivered:
                found[message.id] = message
            retry: list[str] = []
            worst = 0
            for message_id, exc in failed:
                if not is_retryable_google_error(exc):
                    raise exc
                attempts[message_id] = attempts.get(message_id, 0) + 1
                worst = max(worst, attempts[message_id])
                if attempts[message_id] >= self._max_attempts:
                    raise exc
                retry.append(message_id)
            if retry:
                self._sleep(min(2 ** (worst - 1), 60))
                pending = retry + rest
                continue
            pending = rest
            if pending and self._throttle_seconds:
                self._sleep(self._throttle_seconds)
        return [found[message_id] for message_id in message_ids if message_id in found]

    def _fetch_chunk(
        self,
        message_ids: list[str],
        on_message: Callable[[EmailMessage], None] | None,
    ) -> tuple[list[EmailMessage], list[tuple[str, Exception]]]:
        factory = getattr(self._service, "new_batch_http_request", None)
        if factory is None:
            return self._fetch_sequential(message_ids, on_message)
        return self._fetch_batch(message_ids, factory, on_message)

    def _fetch_sequential(
        self,
        message_ids: list[str],
        on_message: Callable[[EmailMessage], None] | None,
    ) -> tuple[list[EmailMessage], list[tuple[str, Exception]]]:
        delivered: list[EmailMessage] = []
        failed: list[tuple[str, Exception]] = []
        for index, message_id in enumerate(message_ids):
            try:
                payload = execute_with_retry(
                    lambda message_id=message_id: (
                        self._service.users().messages().get(userId="me", id=message_id, format="full")
                    ),
                    sleep=self._sleep,
                    attempts=1,
                )
            except Exception as exc:
                if not is_retryable_google_error(exc):
                    raise
                failed.append((message_id, exc))
                continue
            message = parse_gmail_message(payload)
            delivered.append(message)
            if on_message is not None:
                on_message(message)
            if self._throttle_seconds and index < len(message_ids) - 1:
                self._sleep(self._throttle_seconds)
        return delivered, failed

    def _fetch_batch(
        self,
        message_ids: list[str],
        factory,
        on_message: Callable[[EmailMessage], None] | None,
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
                self._service.users().messages().get(userId="me", id=message_id, format="full"),
                request_id=message_id,
            )
        try:
            try:
                batch.execute(num_retries=3)
            except TypeError:
                batch.execute()
        except Exception as exc:
            if not is_retryable_google_error(exc):
                raise
            done = {message.id for message in delivered}
            return delivered, [(message_id, exc) for message_id in message_ids if message_id not in done]
        return delivered, failed

    def create_draft(self, *, to: str, subject: str, body: str) -> str:
        if not body.strip():
            raise JobTrackerError("Refusing to create an empty draft.")
        raw = render_raw_message(to=to, subject=subject, body=body)
        created = self._service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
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
            .get(spreadsheetId=self._spreadsheet_id, range=f"{quote_sheet_tab(self._tab)}!A:J")
            .execute()
        )
        return [list(row) for row in result.get("values", [])]

    def write_rows(self, rows: list[list[str]]) -> None:
        existing = self.read_rows()
        height = max(len(existing), len(rows))
        grid = pad_grid(rows, height, width=10)
        self._service.spreadsheets().values().update(
            spreadsheetId=self._spreadsheet_id,
            range=f"{quote_sheet_tab(self._tab)}!A1",
            valueInputOption="RAW",
            body={"values": grid},
        ).execute()


def load_credentials(settings: Settings):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if settings.google_token_path.exists():
        creds = Credentials.from_authorized_user_file(str(settings.google_token_path), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if creds and creds.valid and _scopes_ok(creds):
        _write_token(settings, creds)
        return creds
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
    return GmailClient(service)


def build_sheets_client(settings: Settings) -> SheetsClient:
    from googleapiclient.discovery import build

    service = build("sheets", "v4", credentials=load_credentials(settings), cache_discovery=False)
    return SheetsClient(service, settings.sheet_id, settings.sheet_tab)


def build_llm(settings: Settings):
    from anthropic import Anthropic

    from job_tracker.classifier import AnthropicClassifier

    client = Anthropic(api_key=settings.anthropic_api_key)
    return AnthropicClassifier(client, settings.anthropic_model)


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
