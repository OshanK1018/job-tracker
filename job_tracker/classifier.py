from typing import Protocol

from job_tracker.config import DEFAULT_ANTHROPIC_MODEL
from job_tracker.constants import LOGIC_VERSION, MAX_BODY_CHARS
from job_tracker.errors import ClassificationError, JobTrackerError
from job_tracker.models import Classification, EmailMessage, RuleHints, Status
from job_tracker.rules import route_email
from job_tracker.store import Store

_EMPTY = {"", "unknown", "n/a", "na", "none", "null"}

# Sonnet 5.5 thinks unless asked not to, and max_tokens includes that thinking.
# between_tools is the lowest setting; pair it with low effort. 1024 leaves room
# for a short thinking update plus the tool JSON. See the Sonnet 5.5 migration guide.
MAX_OUTPUT_TOKENS = 1024

CLASSIFY_TOOL = {
    "name": "record_classification",
    "description": "Record the classification for one job-application email.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "company": {"type": "string", "description": "Employer. Empty if the body does not state it."},
            "role": {"type": "string", "description": "Job title. Empty if the body does not state it."},
            "status": {
                "type": "string",
                "enum": ["applied", "rejected", "interview", "needs_action"],
            },
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
            "is_application": {
                "type": "boolean",
                "description": "False for retail, marketing, or other mail that is not a job application.",
            },
        },
        "required": ["company", "role", "status", "confidence", "reason", "is_application"],
    },
}

FOLLOWUP_TOOL = {
    "name": "record_followup",
    "description": "Record a follow-up email draft. Do not send it.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "subject": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["subject", "body"],
    },
}

# Sonnet 5.5 rejects tool_choice type "tool" and "any". auto + strict is the documented path.
TOOL_CHOICE_AUTO = {"type": "auto"}


def request_sampling(model: str) -> dict:
    """Sonnet 5.5 uses between_tools. Haiku 5.5 rejects that and wants adaptive.

    https://platform.claude.com/docs/en/models/haiku-5-5/migration-guide
    """
    if "haiku" in (model or "").lower():
        thinking = {"type": "adaptive"}
    else:
        thinking = {"type": "between_tools"}
    return {
        "max_tokens": MAX_OUTPUT_TOKENS,
        "thinking": thinking,
        "output_config": {"effort": "low"},
        "tool_choice": TOOL_CHOICE_AUTO,
    }


REQUEST_SAMPLING = request_sampling("claude-sonnet-5-5")

SYSTEM_PROMPT = """You classify one job-application email for a personal tracker.
The subject line is not evidence of status. These subjects are often rejections:
"Thank you for applying", "Important information about your application",
"Update on your application", and "Thank you for your interest".
Greenhouse, Ashby, and Workday use those subjects for rejections. Read the body.
status must be applied, rejected, interview, or needs_action.
applied: the application was submitted or receipt was confirmed, and the body is not a rejection.
rejected: the employer declined, filled the role, or moved on with other people.
interview: they invite the person to a screen, call, or interview.
needs_action: they ask for a form, assessment, document, or reply.
Leave company and role empty when the body does not state them. Do not invent them.
confidence is from 0 to 1. reason is one short sentence about the body.
Set is_application false for retail, marketing, rewards, and other non-job mail.
Call the record_classification tool exactly once. Do not answer with only prose."""


class LLMClient(Protocol):
    def classify(self, email: EmailMessage, hints: RuleHints) -> Classification:
        """Return a classification for one message."""

    def write_followup(self, prompt: str) -> tuple[str, str]:
        """Return (subject, body) for a draft. Do not send mail."""


def build_user_prompt(email: EmailMessage, hints: RuleHints) -> str:
    body = email.body[:MAX_BODY_CHARS]
    if len(email.body) > MAX_BODY_CHARS:
        body += "\n[truncated]"
    guess = hints.body_status.value if hints.body_status else ""
    return (
        f"From: {email.from_addr}\n"
        f"Subject: {email.subject}\n"
        f"Date: {email.date.isoformat()}\n\n"
        "Rule hints can be wrong. Do not take status from the subject.\n"
        f"company hint: {hints.company or ''}\n"
        f"role hint: {hints.role or ''}\n"
        f"source hint: {hints.source or ''}\n"
        f"body status guess: {guess}\n"
        f"body status reason: {hints.body_reason}\n\n"
        f"Body:\n{body}\n"
    )


def apply_body_guard(email: EmailMessage, classification: Classification) -> Classification:
    """A clear rejection in the body wins over a friendly subject or a model miss."""
    from job_tracker.rules import detect_body_status

    body_status, body_reason = detect_body_status(email.body)
    if body_status != Status.REJECTED or classification.status == Status.REJECTED:
        return classification
    return classification.model_copy(
        update={
            "status": Status.REJECTED,
            "confidence": max(classification.confidence, 0.85),
            "reason": (f"{body_reason} Body rejection language overrides a positive subject."),
        }
    )


def classification_from_payload(payload: dict, hints: RuleHints) -> Classification:
    try:
        status = Status(str(payload.get("status", "")).strip().lower())
    except ValueError as exc:
        raise ClassificationError(f"Model returned an unknown status: {payload.get('status')!r}.") from exc
    confidence = _confidence(payload.get("confidence", 0))
    company = _blank_to_none(payload.get("company")) or hints.company
    role = _blank_to_none(payload.get("role")) or hints.role
    reason = str(payload.get("reason") or "").strip() or "Classified from the email body."
    is_application = payload.get("is_application")
    if not isinstance(is_application, bool):
        is_application = None
    return Classification(
        company=company,
        role=role,
        status=status,
        confidence=confidence,
        reason=reason,
        method="llm",
        source=hints.source or "Email",
        is_application=is_application,
    )


def tool_input(message: object, name: str) -> dict:
    content = getattr(message, "content", None)
    if content is None and isinstance(message, dict):
        content = message.get("content", [])
    for block in content or []:
        if isinstance(block, dict):
            block_type = block.get("type")
            block_name = block.get("name")
            data = block.get("input")
        else:
            block_type = getattr(block, "type", None)
            block_name = getattr(block, "name", None)
            data = getattr(block, "input", None)
        if block_type == "tool_use" and block_name == name and isinstance(data, dict):
            return data
    raise ClassificationError("Model response did not include the expected tool output.")


class ModelRequestError(ClassificationError):
    """The model id or request shape was rejected. Do not fall back or retry."""


class ClaudeUnavailable(JobTrackerError):
    """Credit or credentials failed. Do not call Claude again this run."""


class BudgetStopped(Exception):
    """The next Claude call would cross a configured USD cap."""


class TokenUsage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, message: object) -> None:
        self.calls += 1
        usage = getattr(message, "usage", None)
        self.input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
        self.output_tokens += int(getattr(usage, "output_tokens", 0) or 0)

    def estimated_usd(self) -> float:
        # Claude Sonnet 5.5 list price. Counts only; no message text.
        # https://platform.claude.com/docs/en/models/overview
        return (self.input_tokens / 1_000_000) * 2 + (self.output_tokens / 1_000_000) * 10


class AnthropicClassifier:
    def __init__(self, client: object, model: str, budget: object | None = None):
        self._client = client
        self._model = model
        self.usage = TokenUsage()
        self.budget = budget
        self.unavailable = False
        self.unavailable_reason = ""

    def classify(self, email: EmailMessage, hints: RuleHints) -> Classification:
        # No temperature/top_p/top_k: the SDK and current models reject them.
        if self.unavailable:
            return self._offline(email, hints)
        user = (
            "Call the record_classification tool exactly once. Do not answer with only prose.\n\n"
            + build_user_prompt(email, hints)
        )
        for _attempt in range(2):
            try:
                message = self._create(
                    system=SYSTEM_PROMPT,
                    tools=[CLASSIFY_TOOL],
                    messages=[{"role": "user", "content": user}],
                )
                payload = tool_input(message, "record_classification")
                classification = classification_from_payload(payload, hints)
            except ClaudeUnavailable:
                return self._offline(email, hints)
            except ModelRequestError:
                raise
            except BudgetStopped:
                return self._budget_label(email, hints)
            except ClassificationError:
                continue
            return apply_body_guard(email, classification)
        return apply_body_guard(email, rules_fallback(email, hints))

    def _offline(self, email: EmailMessage, hints: RuleHints) -> Classification:
        from job_tracker.rules import offline_classification

        decided = offline_classification(email, hints)
        if decided is not None:
            return decided
        return rules_fallback(email, hints)

    def _budget_label(self, email: EmailMessage, hints: RuleHints) -> Classification:
        from job_tracker.rules import offline_classification

        decided = offline_classification(email, hints)
        if decided is not None:
            stopped = decided
            reason = "Claude budget reached. " + decided.reason
        else:
            stopped = rules_fallback(email, hints)
            reason = "Claude budget reached. The rules could not decide, so this message was not labeled."
        return apply_body_guard(
            email,
            stopped.model_copy(update={"method": "budget", "reason": reason}),
        )

    def write_followup(self, prompt: str) -> tuple[str, str]:
        if self.unavailable:
            return followup_fallback(prompt)
        user = "Call the record_followup tool exactly once. Do not answer with only prose.\n\n" + prompt
        for _attempt in range(2):
            try:
                message = self._create(
                    tools=[FOLLOWUP_TOOL],
                    messages=[{"role": "user", "content": user}],
                )
                payload = tool_input(message, "record_followup")
                subject = " ".join(str(payload.get("subject") or "").split())
                body = str(payload.get("body") or "").strip()
                if not body:
                    raise ClassificationError("Model returned an empty follow-up draft.")
                if not subject:
                    subject = "Following up on my application"
                return subject, body
            except ClaudeUnavailable:
                return followup_fallback(prompt)
            except ModelRequestError:
                raise
            except BudgetStopped:
                return followup_fallback(prompt)
            except ClassificationError:
                continue
        return followup_fallback(prompt)

    def _create(self, **kwargs):
        if self.budget is not None and not self.budget.allow(_request_input_tokens(kwargs)):
            raise BudgetStopped()
        try:
            message = self._client.messages.create(
                model=self._model, **request_sampling(self._model), **kwargs
            )
        except ModelRequestError:
            raise
        except BudgetStopped:
            raise
        except Exception as exc:
            unavailable = _unavailable_message(exc)
            if unavailable:
                self.unavailable = True
                self.unavailable_reason = unavailable
                raise ClaudeUnavailable(unavailable) from exc
            status = getattr(exc, "status_code", None)
            if status in {400, 404} or type(exc).__name__ in {"NotFoundError", "BadRequestError"}:
                raise ModelRequestError(_model_error_message(exc, self._model)) from exc
            raise
        self.usage.add(message)
        if self.budget is not None:
            self.budget.record_message(message)
        return message


def _request_input_tokens(kwargs: dict) -> int:
    from job_tracker.budget import estimate_input_tokens

    parts = [str(kwargs.get("system") or "")]
    for message in kwargs.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else ""
        parts.append(str(content or ""))
    return estimate_input_tokens("\n".join(parts))


def rules_fallback(email: EmailMessage, hints: RuleHints) -> Classification:
    """Use the body-language label when the model does not return a tool call."""
    from job_tracker.rules import detect_body_status

    status = hints.body_status
    reason = hints.body_reason
    if status is None:
        status, reason = detect_body_status(email.body)
    if status is None:
        status = Status.NEEDS_ACTION
        reason = "The rules could not decide, so this message stays out of the sheet."
        return Classification(
            company=hints.company,
            role=hints.role,
            status=status,
            confidence=0.0,
            reason=reason,
            method="fallback",
            source=hints.source or "Email",
            is_application=False,
        )
    reason = reason or "Rules label; the model did not return a tool call."
    return Classification(
        company=hints.company,
        role=hints.role,
        status=status,
        confidence=0.55,
        reason=reason,
        method="fallback",
        source=hints.source or "Email",
        is_application=True,
    )


def followup_fallback(prompt: str) -> tuple[str, str]:
    company = _prompt_field(prompt, "Company") or "the company"
    role = _prompt_field(prompt, "Role")
    if role and role.lower() != "unknown":
        subject = f"Following up on my {role} application"
        role_phrase = f"the {role} role"
    else:
        subject = f"Following up on my application to {company}"
        role_phrase = "the open role"
    body = (
        "Hello,\n\n"
        f"I applied for {role_phrase} at {company}. "
        "I am still interested and wanted to ask if you need anything else from me.\n\n"
        "Thank you for your time."
    )
    return subject, body


def _prompt_field(prompt: str, label: str) -> str:
    prefix = f"{label}:"
    for line in prompt.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def _unavailable_message(exc: BaseException) -> str:
    """Credit and auth failures are not a rejected model id."""
    text = str(exc)
    lowered = text.lower()
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if "credit balance" in lowered or "too low to access the anthropic api" in lowered:
        return (
            "Anthropic credit balance is too low to access the API. "
            "The run stopped calling Claude. Messages the rules can decide were labeled locally. "
            "The rest stay out of the sheet."
        )
    if status in {401, 403} or name in {"AuthenticationError", "PermissionDeniedError"}:
        return "Anthropic rejected the API credentials. The run stopped calling Claude."
    return ""


def _model_error_message(exc: BaseException, model: str) -> str:
    status = getattr(exc, "status_code", "")
    return (
        f"Claude rejected model {model!r} ({type(exc).__name__} {status}). {exc} "
        f"The default is {DEFAULT_ANTHROPIC_MODEL}. Set ANTHROPIC_MODEL to a current id. "
        "See https://platform.claude.com/docs/en/models/overview and "
        "https://platform.claude.com/docs/en/about-claude/model-deprecations."
    )


def classify_email(
    email: EmailMessage,
    *,
    store: Store,
    llm: LLMClient,
    owner_email: str = "",
    ignore_cache: bool = False,
) -> Classification | None:
    if not ignore_cache:
        cached = store.get_classification(email.id, LOGIC_VERSION)
        if cached is not None:
            return cached
    decision = route_email(email, owner_email)
    if decision.action == "skip":
        return None
    if decision.action == "rules":
        if decision.classification is None:
            raise ClassificationError("Rules route did not include a classification.")
        result = decision.classification
    else:
        result = apply_body_guard(email, llm.classify(email, decision.hints))
    if result.method not in {"fallback", "budget"}:
        store.save_classification(email.id, result, LOGIC_VERSION)
    return result


def _blank_to_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _EMPTY:
        return None
    return text


def _confidence(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if number > 1 and number <= 100:
        number = number / 100
    return max(0.0, min(1.0, number))
