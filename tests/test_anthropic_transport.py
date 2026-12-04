import json

import httpx2
from anthropic import Anthropic
from job_tracker.classifier import AnthropicClassifier, ModelRequestError
from job_tracker.config import DEFAULT_ANTHROPIC_MODEL
from job_tracker.models import RuleHints, Status

from helpers import message

CLASSIFY_INPUT = {
    "company": "Northwind Labs",
    "role": "Web Developer",
    "status": "applied",
    "confidence": 0.8,
    "reason": "The body confirms the application was received.",
}


def _message(content: list, stop_reason: str = "tool_use"):
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": DEFAULT_ANTHROPIC_MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 3},
    }


def _tool_content(name: str, payload: dict) -> list:
    return [{"type": "tool_use", "id": "toolu_test", "name": name, "input": payload}]


def _client(handler):
    return Anthropic(
        api_key="test-key",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


def _email():
    return message(
        from_addr="jobs@example.com",
        subject="Application update",
        body="We have received your application for Web Developer at Northwind Labs.",
    )


def test_real_client_uses_sonnet_5_5_auto_tools_and_low_effort():
    """The installed SDK must accept this request. A bad kwarg is a TypeError."""
    sent: list[dict] = []

    def handler(request):
        body = json.loads(request.content.decode())
        sent.append(body)
        name = "record_followup" if "record_followup" in request.content.decode() else "record_classification"
        payload = (
            CLASSIFY_INPUT
            if name == "record_classification"
            else {"subject": "Following up", "body": "Hello from the draft."}
        )
        return httpx2.Response(200, json=_message(_tool_content(name, payload)), request=request)

    classifier = AnthropicClassifier(_client(handler), DEFAULT_ANTHROPIC_MODEL)
    result = classifier.classify(_email(), RuleHints(source="Email"))
    subject, draft = classifier.write_followup("Company: Northwind Labs\nRole: Web Developer\n")

    assert result.status == Status.APPLIED
    assert result.company == "Northwind Labs"
    assert subject == "Following up"
    assert draft == "Hello from the draft."
    assert len(sent) == 2
    for body in sent:
        assert body["model"] == "claude-sonnet-5-5"
        assert body["tool_choice"] == {"type": "auto"}
        assert body["thinking"] == {"type": "between_tools"}
        assert body["output_config"]["effort"] == "low"
        assert body["max_tokens"] >= 1024
        assert body["tools"][0]["strict"] is True
        assert body["tools"][0]["input_schema"]["additionalProperties"] is False
        assert "temperature" not in body
        assert body["tool_choice"]["type"] not in {"tool", "any"}


def test_missing_tool_call_is_retried_once_then_uses_the_rules_label():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            content = [{"type": "text", "text": "Thanks for applying."}]
            return httpx2.Response(200, json=_message(content, "end_turn"), request=request)
        return httpx2.Response(
            200,
            json=_message(_tool_content("record_classification", {**CLASSIFY_INPUT, "status": "interview"})),
            request=request,
        )

    classifier = AnthropicClassifier(_client(handler), DEFAULT_ANTHROPIC_MODEL)
    result = classifier.classify(_email(), RuleHints(body_status=Status.APPLIED))
    assert calls["n"] == 2
    assert result.status == Status.INTERVIEW
    assert result.method == "llm"


def test_two_missing_tool_calls_fall_back_to_the_body_status():
    def handler(request):
        content = [{"type": "text", "text": "Thank you for applying."}]
        return httpx2.Response(200, json=_message(content, "end_turn"), request=request)

    email = message(
        subject="Thank you for applying",
        body="We regret to inform you that the position has been filled.",
    )
    result = AnthropicClassifier(_client(handler), DEFAULT_ANTHROPIC_MODEL).classify(email, RuleHints())
    assert result.method == "fallback"
    assert result.status == Status.REJECTED


def test_model_not_found_fails_fast():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        body = {
            "type": "error",
            "error": {"type": "not_found_error", "message": "model: claude-sonnet-4-5 was not found"},
        }
        return httpx2.Response(404, json=body, request=request)

    classifier = AnthropicClassifier(_client(handler), "claude-sonnet-4-5")
    try:
        classifier.classify(_email(), RuleHints())
    except ModelRequestError as exc:
        text = str(exc)
    else:
        raise AssertionError("expected a model error")
    assert calls["n"] == 1
    assert "claude-sonnet-4-5" in text
    assert "404" in text
    assert "models/overview" in text
