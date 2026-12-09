from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class Status(StrEnum):
    APPLIED = "applied"
    REJECTED = "rejected"
    INTERVIEW = "interview"
    NEEDS_ACTION = "needs_action"


class EmailMessage(BaseModel):
    id: str
    thread_id: str
    from_addr: str
    to_addr: str = ""
    subject: str
    body: str
    date: datetime
    label_ids: list[str] = Field(default_factory=list)
    list_unsubscribe: bool = False

    @property
    def gmail_link(self) -> str:
        thread = self.thread_id or self.id
        return f"https://mail.google.com/mail/u/0/#all/{thread}"


class Classification(BaseModel):
    company: str | None = None
    role: str | None = None
    status: Status
    confidence: float = 0.0
    reason: str
    method: Literal["rules", "llm", "fallback"]
    source: str = "Email"
    # None means an older cached label that never answered this question.
    is_application: bool | None = None
    # Rebuild-only. A sent reply updates last activity and does not change status.
    activity_only: bool = False


class RuleHints(BaseModel):
    company: str | None = None
    role: str | None = None
    source: str | None = None
    body_status: Status | None = None
    body_reason: str = ""
    template_reason: str = ""
    high_confidence: bool = False
    requires_llm: bool = False


class Application(BaseModel):
    company: str
    role: str = ""
    source: str = "Email"
    date_applied: date | None = None
    last_update: date | None = None
    last_update_ts: datetime | None = None
    status: Status
    gmail_link: str = ""
    notes: str = ""
    thread_id: str = ""
    thread_ids: list[str] = Field(default_factory=list)
    contact_email: str = ""
    key: str = ""
    earliest_message_day: date | None = None
    manual: str = ""
