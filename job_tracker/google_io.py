import base64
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


class GmailClient:
    """Read mail and create drafts. This object has no send, trash, or modify method."""

    def __init__(self, service: object):
        self._service = service

    def search(self, query: str) -> list[EmailMessage]:
        found: list[EmailMessage] = []
        page_token = None
        while True:
            kwargs: dict[str, object] = {"userId": "me", "q": query, "maxResults": 100}
            if page_token:
                kwargs["pageToken"] = page_token
            listed = self._service.users().messages().list(**kwargs).execute()
            for item in listed.get("messages", []):
                payload = (
                    self._service.users().messages().get(userId="me", id=item["id"], format="full").execute()
                )
                found.append(parse_gmail_message(payload))
            page_token = listed.get("nextPageToken")
            if not page_token:
                return found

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
