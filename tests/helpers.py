from datetime import datetime

from job_tracker.models import Classification, EmailMessage, Status


def dt(day: str, hour: int = 15) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00")


def message(**kwargs) -> EmailMessage:
    base = {
        "id": "m1",
        "thread_id": "t1",
        "from_addr": "Recruiter <jobs@example.com>",
        "to_addr": "",
        "subject": "Hello",
        "body": "Hello",
        "date": dt("2026-11-01"),
        "label_ids": [],
    }
    base.update(kwargs)
    return EmailMessage(**base)


def classification(**kwargs) -> Classification:
    base = {
        "company": "Northwind Labs",
        "role": "Web Developer",
        "status": Status.APPLIED,
        "confidence": 0.9,
        "reason": "Synthetic fixture.",
        "method": "rules",
        "source": "Email",
    }
    base.update(kwargs)
    return Classification(**base)


class StubLLM:
    def __init__(self, status: Status = Status.APPLIED):
        self.calls = 0
        self.status = status
        self.followup_calls = 0

    def classify(self, email: EmailMessage, hints):
        self.calls += 1
        return Classification(
            company=hints.company,
            role=hints.role,
            status=self.status,
            confidence=0.4,
            reason="stub echoed a friendly subject",
            method="llm",
            source=hints.source or "Email",
        )

    def write_followup(self, prompt: str) -> tuple[str, str]:
        self.followup_calls += 1
        return ("Following up", f"Model draft.\n\n{prompt}")
