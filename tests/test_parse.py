import base64
from email import message_from_bytes
from email.policy import default

from job_tracker.google_io import GmailClient, render_raw_message
from job_tracker.parsing import parse_gmail_message


def _encoded(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def test_plain_part_wins_over_html_and_headers_are_read():
    payload = {
        "id": "m1",
        "threadId": "t1",
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": "Acme <acme@myworkday.com>"},
                {"name": "To", "value": "Alex Example <alex@example.com>"},
                {"name": "Subject", "value": "Thank you for applying"},
                {"name": "Date", "value": "Tue, 20 Oct 2026 15:04:00 +0000"},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _encoded("Plain body")}},
                {
                    "mimeType": "text/html",
                    "body": {"data": _encoded("<p>HTML body</p>")},
                },
            ],
        },
    }
    email = parse_gmail_message(payload)
    assert email.body == "Plain body"
    assert email.subject == "Thank you for applying"
    assert email.from_addr.startswith("Acme")
    assert email.date.isoformat().startswith("2026-10-20")
    assert email.gmail_link.endswith("/t1")


def test_html_only_body_is_stripped():
    payload = {
        "id": "m2",
        "threadId": "t2",
        "payload": {
            "mimeType": "text/html",
            "headers": [
                {"name": "From", "value": "jobs@example.com"},
                {"name": "Subject", "value": "Hello"},
                {"name": "Date", "value": "Wed, 21 Oct 2026 00:00:00 +0000"},
            ],
            "body": {"data": _encoded("<p>Thank you<br>for applying</p>")},
        },
    }
    email = parse_gmail_message(payload)
    assert "Thank you" in email.body
    assert "for applying" in email.body
    assert "<p>" not in email.body


class _Exec:
    def __init__(self, payload):
        self.payload = payload

    def execute(self, num_retries: int = 0):
        return self.payload


class _Messages:
    def __init__(self, pages, full):
        self.pages = pages
        self.full = full
        self.listed = []

    def list(self, **kwargs):
        self.listed.append(kwargs)
        return _Exec(self.pages[kwargs.get("pageToken")])

    def get(self, **kwargs):
        return _Exec(self.full[kwargs["id"]])


class _Drafts:
    def __init__(self):
        self.created = []
        self.sent = []

    def create(self, **kwargs):
        self.created.append(kwargs)
        return _Exec({"id": "draft-1", "message": {"id": "m-draft"}})

    def send(self, **kwargs):
        self.sent.append(kwargs)
        return _Exec({"id": "should-not-send"})


class _Users:
    def __init__(self, messages):
        self._messages = messages
        self._drafts = _Drafts()

    def messages(self):
        return self._messages

    def drafts(self):
        return self._drafts


class _Service:
    def __init__(self, messages):
        self._users = _Users(messages)

    def users(self):
        return self._users


def _api_message(message_id: str, thread_id: str, subject: str) -> dict:
    return {
        "id": message_id,
        "threadId": thread_id,
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "jobs@example.com"},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": "Tue, 20 Oct 2026 15:04:00 +0000"},
            ],
            "body": {"data": _encoded(subject)},
        },
    }


def test_gmail_client_paginates_and_creates_a_draft_without_sending():
    pages = {
        None: {"messages": [{"id": "m1", "threadId": "t1"}], "nextPageToken": "page-2"},
        "page-2": {"messages": [{"id": "m2", "threadId": "t2"}]},
    }
    full = {
        "m1": _api_message("m1", "t1", "First"),
        "m2": _api_message("m2", "t2", "Second"),
    }
    service = _Service(_Messages(pages, full))
    client = GmailClient(service, throttle_seconds=0, sleep=lambda _seconds: None)
    found = client.search("after:2026/10/19 application")
    assert [email.id for email in found] == ["m1", "m2"]
    assert service.users().messages().listed[1]["pageToken"] == "page-2"
    draft_id = client.create_draft(to="", subject="Following up", body="Hello there.")
    assert draft_id == "draft-1"
    assert service.users().drafts().sent == []
    raw = service.users().drafts().created[0]["body"]["message"]["raw"]
    decoded = message_from_bytes(base64.urlsafe_b64decode(raw), policy=default)
    assert decoded["Subject"] == "Following up"
    assert decoded["To"] is None
    assert "Hello there." in decoded.get_content()


def test_render_raw_message_omits_an_empty_recipient():
    raw = render_raw_message(to="", subject="Hello", body="Hi there")
    decoded = message_from_bytes(base64.urlsafe_b64decode(raw), policy=default)
    assert decoded["To"] is None
    assert "Hi there" in decoded.get_content()
