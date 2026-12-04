import base64

from googleapiclient.errors import HttpError
from job_tracker.google_io import GmailClient, is_retryable_google_error


def _encoded(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def _payload(message_id: str) -> dict:
    return {
        "id": message_id,
        "threadId": "t-" + message_id,
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "jobs@example.com"},
                {"name": "Subject", "value": "Hello"},
                {"name": "Date", "value": "Tue, 20 Oct 2026 15:04:00 +0000"},
            ],
            "body": {"data": _encoded("We received your application.")},
        },
    }


class _Resp:
    status = 403
    reason = "Forbidden"


def _http_error(status: int, reason: str) -> HttpError:
    resp = _Resp()
    resp.status = status
    body = (
        '{"error":{"errors":[{"reason":"' + reason + '"}],"code":' + str(status) + ',"message":"limit"}}'
    ).encode()
    return HttpError(resp, body)


class _Flaky:
    def __init__(self, failures: int, payload, reason: str = "rateLimitExceeded", status: int = 403):
        self.failures = failures
        self.payload = payload
        self.reason = reason
        self.status = status
        self.calls = 0
        self.saw_num_retries = None

    def execute(self, num_retries: int = 0):
        self.calls += 1
        self.saw_num_retries = num_retries
        if self.calls <= self.failures:
            raise _http_error(self.status, self.reason)
        return self.payload


class _Messages:
    def __init__(self, list_request, gets):
        self.list_request = list_request
        self.gets = gets
        self.listed = []

    def list(self, **kwargs):
        self.listed.append(kwargs)
        return self.list_request

    def get(self, **kwargs):
        return self.gets.get(kwargs["id"], object())


class _Users:
    def __init__(self, messages):
        self._messages = messages

    def messages(self):
        return self._messages


class _Service:
    def __init__(self, messages, batch_factory=None):
        self._users = _Users(messages)
        if batch_factory is not None:
            self.new_batch_http_request = lambda callback: batch_factory(callback)

    def users(self):
        return self._users


def test_rate_limit_on_get_retries_with_backoff_and_num_retries():
    delays: list[float] = []
    getter = _Flaky(2, _payload("m1"))
    messages = _Messages(_Flaky(0, {"messages": [{"id": "m1", "threadId": "t1"}]}), {"m1": getter})
    client = GmailClient(
        _Service(messages),
        sleep=delays.append,
        throttle_seconds=0,
        max_attempts=5,
    )
    found = client.search("q")
    assert [email.id for email in found] == ["m1"]
    assert getter.calls == 3
    assert getter.saw_num_retries == 3
    assert delays == [1, 2]


def test_non_rate_limit_403_is_not_retried():
    delays: list[float] = []
    getter = _Flaky(1, _payload("m1"), reason="insufficientPermissions")
    messages = _Messages(_Flaky(0, {"messages": [{"id": "m1"}]}), {"m1": getter})
    client = GmailClient(_Service(messages), sleep=delays.append, throttle_seconds=0, max_attempts=4)
    try:
        client.get_messages(["m1"])
    except HttpError as exc:
        assert not is_retryable_google_error(exc)
    else:
        raise AssertionError("expected the permission error to propagate")
    assert getter.calls == 1
    assert delays == []


def test_list_retries_429():
    delays: list[float] = []
    page = {"messages": [{"id": "m1", "threadId": "t1"}]}
    listing = _Flaky(1, page, reason="rateLimitExceeded", status=429)
    messages = _Messages(listing, {"m1": _Flaky(0, _payload("m1"))})
    client = GmailClient(_Service(messages), sleep=delays.append, throttle_seconds=0)
    refs = client.list_message_refs("q")
    assert refs == [{"id": "m1", "threadId": "t1"}]
    assert listing.calls == 2
    assert delays == [1.0]


def test_batch_saves_successes_before_retrying_a_rate_limit(tmp_path):
    from job_tracker.store import Store

    state = {"attempts": {}}
    saved: list[str] = []

    class _Batch:
        def __init__(self, callback):
            self.callback = callback
            self.ids: list[str] = []

        def add(self, request, request_id=None):
            self.ids.append(request_id)

        def execute(self, num_retries: int = 0):
            for message_id in self.ids:
                state["attempts"][message_id] = state["attempts"].get(message_id, 0) + 1
                if message_id == "m2" and state["attempts"][message_id] == 1:
                    self.callback(message_id, None, _http_error(403, "rateLimitExceeded"))
                else:
                    self.callback(message_id, _payload(message_id), None)

    delays: list[float] = []
    messages = _Messages(_Flaky(0, {"messages": []}), {})
    client = GmailClient(
        _Service(messages, batch_factory=_Batch),
        sleep=delays.append,
        throttle_seconds=0,
        batch_size=10,
        max_attempts=4,
    )
    store = Store(tmp_path / "mail.sqlite")

    def remember(email):
        saved.append(email.id)
        store.save_message(email)

    found = client.get_messages(["m1", "m2"], on_message=remember)
    assert [email.id for email in found] == ["m1", "m2"]
    assert saved == ["m1", "m2"]
    assert store.get_message("m1") is not None
    assert delays == [1]
    store.close()
