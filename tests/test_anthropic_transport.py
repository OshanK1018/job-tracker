import json

import httpx2
from anthropic import Anthropic
from job_tracker.classifier import AnthropicClassifier
from job_tracker.models import RuleHints, Status

from helpers import message


def _response(request, name: str, payload: dict):
    body = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": [{"type": "tool_use", "id": "toolu_test", "name": name, "input": payload}],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 3},
    }
    return httpx2.Response(200, json=body, request=request)


def test_real_client_create_accepts_classifier_kwargs():
    """Call Messages.create on the installed SDK. A removed kwarg is a TypeError."""
    sent: list[dict] = []

    def handler(request):
        body = json.loads(request.content.decode())
        sent.append(body)
        tool = body["tool_choice"]["name"]
        if tool == "record_classification":
            payload = {
                "company": "Northwind Labs",
                "role": "Web Developer",
                "status": "applied",
                "confidence": 0.8,
                "reason": "The body confirms the application was received.",
            }
        else:
            payload = {"subject": "Following up", "body": "Hello from the draft."}
        return _response(request, tool, payload)

    sdk = Anthropic(
        api_key="test-key",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    classifier = AnthropicClassifier(sdk, "claude-sonnet-4-5")
    email = message(
        from_addr="jobs@example.com",
        subject="Application update",
        body="We have received your application for Web Developer at Northwind Labs.",
    )
    result = classifier.classify(email, RuleHints(source="Email"))
    subject, draft = classifier.write_followup("Write a short follow-up.")

    assert result.status == Status.APPLIED
    assert result.company == "Northwind Labs"
    assert subject == "Following up"
    assert draft == "Hello from the draft."
    assert len(sent) == 2
    for body in sent:
        assert "temperature" not in body
        assert "top_p" not in body
        assert "top_k" not in body
