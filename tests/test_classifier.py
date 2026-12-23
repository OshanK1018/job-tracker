from job_tracker.classifier import (
    AnthropicClassifier,
    apply_body_guard,
    build_user_prompt,
    classification_from_payload,
    classify_email,
)
from job_tracker.constants import LOGIC_VERSION, MAX_BODY_CHARS
from job_tracker.models import Classification, RuleHints, Status
from job_tracker.store import Store

from helpers import StubLLM, message


def test_body_guard_overrides_a_friendly_model_status():
    email = message(
        subject="Thank you for applying",
        body="Thank you for applying. We have decided to move forward with other candidates.",
    )
    original = Classification(
        company="Cedar & Pine",
        role=None,
        status=Status.APPLIED,
        confidence=0.4,
        reason="subject looked friendly",
        method="llm",
        source="Greenhouse",
    )
    guarded = apply_body_guard(email, original)
    assert guarded.status == Status.REJECTED
    assert "Body" in guarded.reason


def test_classify_email_uses_rules_without_calling_the_model(tmp_path):
    llm = StubLLM()
    store = Store(tmp_path / "cache.sqlite")
    email = message(
        from_addr="no-reply@ziprecruiter.com",
        subject='Your "Web Developer" application is complete',
        body="Your application at Northwind Labs! is on its way.",
    )
    result = classify_email(email, store=store, llm=llm)
    assert result is not None
    assert result.method == "rules"
    assert result.status == Status.APPLIED
    assert llm.calls == 0
    again = classify_email(email, store=store, llm=llm)
    assert again is not None
    assert llm.calls == 0
    store.close()


def test_thank_you_subject_rejection_body_is_rejected_and_cached(tmp_path):
    llm = StubLLM(status=Status.APPLIED)
    store = Store(tmp_path / "cache.sqlite")
    email = message(
        id="gh-1",
        from_addr="Cedar & Pine <no-reply@us.greenhouse-mail.io>",
        subject="Thank you for applying",
        body=(
            "Thank you for applying to the role at Cedar & Pine. "
            "Unfortunately, we have decided to move forward with other candidates."
        ),
    )
    result = classify_email(email, store=store, llm=llm)
    assert result is not None
    assert result.status == Status.REJECTED
    assert result.company == "Cedar & Pine"
    assert result.method == "rules"
    assert llm.calls == 0
    classify_email(email, store=store, llm=llm)
    assert llm.calls == 0
    assert store.get_classification("gh-1", "not-this-version") is None
    assert store.get_classification("gh-1", LOGIC_VERSION) is not None
    store.close()


def test_prompt_warns_about_subjects_and_truncates_the_body():
    body = "A" * MAX_BODY_CHARS + "UNIQUE_TAIL_MARKER"
    email = message(subject="Thank you for applying", body=body)
    prompt = build_user_prompt(email, RuleHints(company="Cedar & Pine", body_status=Status.REJECTED))
    assert "Thank you for applying" in prompt
    assert "Do not take status from the subject" in prompt
    assert "[truncated]" in prompt
    assert "UNIQUE_TAIL_MARKER" not in prompt


def test_payload_parser_fills_hints_and_clamps_confidence():
    parsed = classification_from_payload(
        {
            "company": "",
            "role": "unknown",
            "status": "interview",
            "confidence": 80,
            "reason": "They asked to schedule a call.",
        },
        RuleHints(company="Lumen Forge", role="Web Developer", source="Ashby"),
    )
    assert parsed.company == "Lumen Forge"
    assert parsed.role == "Web Developer"
    assert parsed.status == Status.INTERVIEW
    assert parsed.confidence == 0.8
    assert parsed.method == "llm"
    assert parsed.source == "Ashby"


class _Block:
    def __init__(self, name, payload):
        self.type = "tool_use"
        self.name = name
        self.input = payload


class _Messages:
    def __init__(self, payload, name):
        self.payload = payload
        self.name = name
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs

        class _Result:
            content = [_Block(self.name, self.payload)]

        return _Result()


class _Client:
    def __init__(self, payload, name):
        self.messages = _Messages(payload, name)


def test_anthropic_classifier_reads_tool_output_and_guards_rejections():
    client = _Client(
        {
            "company": "Cedar & Pine",
            "role": "",
            "status": "applied",
            "confidence": 0.2,
            "reason": "subject says thank you",
        },
        "record_classification",
    )
    classifier = AnthropicClassifier(client, "claude-sonnet-5-5")
    email = message(
        subject="Thank you for your interest",
        body="We regret to inform you that the position has been filled.",
    )
    result = classifier.classify(email, RuleHints(source="Ashby"))
    assert result.status == Status.REJECTED
    assert client.messages.kwargs["model"] == "claude-sonnet-5-5"
    assert client.messages.kwargs["tool_choice"] == {"type": "auto"}
    assert client.messages.kwargs["thinking"] == {"type": "between_tools"}
    assert client.messages.kwargs["output_config"] == {"effort": "low"}
    assert client.messages.kwargs["tools"][0]["strict"] is True
    assert "position has been filled" in client.messages.kwargs["messages"][0]["content"]


def test_anthropic_followup_parser():
    client = _Client({"subject": "Checking in", "body": "Hello there."}, "record_followup")
    classifier = AnthropicClassifier(client, "claude-sonnet-5-5")
    subject, body = classifier.write_followup("write a draft")
    assert subject == "Checking in"
    assert body == "Hello there."
