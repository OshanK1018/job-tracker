from datetime import date

import pytest
from job_tracker.followups import (
    build_followup_prompt,
    draft_is_fresh,
    is_followup_due,
    render_followup,
    select_followups,
)
from job_tracker.models import Application, Status

TODAY = date(2026, 12, 3)


def app(**kwargs) -> Application:
    base = {
        "company": "Northwind Labs",
        "role": "Web Developer",
        "status": Status.APPLIED,
        "date_applied": date(2026, 11, 1),
        "last_update": date(2026, 11, 23),
        "key": "northwind labs||web developer",
    }
    base.update(kwargs)
    return Application(**base)


def test_applied_rows_are_due_at_10_days_and_not_before():
    assert is_followup_due(app(last_update=date(2026, 11, 23)), TODAY, 10)
    assert not is_followup_due(app(last_update=date(2026, 11, 24)), TODAY, 10)


@pytest.mark.parametrize("status", [Status.REJECTED, Status.INTERVIEW, Status.NEEDS_ACTION])
def test_only_applied_rows_are_followup_due(status):
    assert not is_followup_due(app(status=status, last_update=date(2026, 10, 1)), TODAY, 10)


def test_draft_cooldown_is_seven_days():
    assert draft_is_fresh(date(2026, 11, 27), TODAY, 7)
    assert not draft_is_fresh(date(2026, 11, 26), TODAY, 7)
    assert not draft_is_fresh(None, TODAY, 7)


def test_select_skips_a_recent_draft():
    due = app()
    selected = select_followups([due], TODAY, {due.key: date(2026, 11, 27)}, 10, 7)
    assert selected == []
    selected = select_followups([due], TODAY, {due.key: date(2026, 11, 26)}, 10, 7)
    assert selected == [due]


def test_template_mentions_the_job_and_does_not_claim_it_was_sent():
    text = render_followup(app())
    assert "Northwind Labs" in text.body
    assert "Web Developer" in text.subject
    assert "sent" not in text.body.lower()
    prompt = build_followup_prompt(app(), TODAY)
    assert "Northwind Labs" in prompt
    assert "Do not invent" in prompt
