from job_tracker.constants import LOGIC_VERSION
from job_tracker.models import Classification, Status
from job_tracker.pipeline import build_sheet_update, load_messages
from job_tracker.store import Store

from helpers import message


def _greenhouse(message_id: str):
    return message(
        id=message_id,
        thread_id="t-" + message_id,
        from_addr="no-reply@us.greenhouse-mail.io",
        subject="Thank you for applying",
        body=(
            "Thank you for applying to the role at Cedar & Pine. "
            "Unfortunately, we have decided to move forward with other candidates."
        ),
    )


class _CrashOnSecond:
    def __init__(self):
        self.calls = 0

    def classify(self, email, hints):
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("late crash")
        return Classification(
            company=hints.company or "Cedar & Pine",
            role=None,
            status=Status.REJECTED,
            confidence=0.9,
            reason="body rejection",
            method="llm",
            source="Greenhouse",
        )

    def write_followup(self, prompt: str):
        return ("Subject", "Body")


def test_classification_is_committed_before_the_next_message(tmp_path):
    store = Store(tmp_path / "cache.sqlite")
    first, second = _greenhouse("m1"), _greenhouse("m2")
    try:
        build_sheet_update(
            [first, second],
            [],
            store=store,
            llm=_CrashOnSecond(),
            today=first.date.date(),
        )
    except RuntimeError as exc:
        assert "late crash" in str(exc)
    else:
        raise AssertionError("the second classification should have crashed")
    saved = store.get_classification("m1", LOGIC_VERSION)
    assert saved is not None
    assert saved.status == Status.REJECTED
    assert store.get_classification("m2", LOGIC_VERSION) is None
    store.close()


class _Gmail:
    def __init__(self):
        self.gets: list[str] = []
        self.fail = True

    def list_message_refs(self, query: str):
        return [{"id": "m1", "threadId": "t1"}, {"id": "m2", "threadId": "t2"}]

    def get_messages(self, message_ids, on_message=None):
        found = []
        for message_id in message_ids:
            self.gets.append(message_id)
            if message_id == "m2" and self.fail:
                raise RuntimeError("stopped mid-fetch")
            email = message(
                id=message_id,
                thread_id="t-" + message_id,
                subject="Hello",
                body="We received your application.",
            )
            if on_message is not None:
                on_message(email)
            found.append(email)
        return found


def test_rerun_skips_messages_already_written_to_sqlite(tmp_path):
    store = Store(tmp_path / "mail.sqlite")
    gmail = _Gmail()
    try:
        load_messages(gmail, store, "q")
    except RuntimeError:
        pass
    else:
        raise AssertionError("fetch should have stopped")
    assert store.get_message("m1") is not None
    assert store.get_message("m2") is None
    assert gmail.gets == ["m1", "m2"]

    gmail.fail = False
    gmail.gets.clear()
    messages, cached, fetched = load_messages(gmail, store, "q")
    assert [email.id for email in messages] == ["m1", "m2"]
    assert cached == 1
    assert fetched == 1
    assert gmail.gets == ["m2"]
    store.close()
