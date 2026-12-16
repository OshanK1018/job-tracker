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


def test_junk_stale_and_no_followup_notes_are_not_selected():
    from job_tracker.followups import choose_reply_target

    quiet = app(last_update=date(2026, 11, 1))
    assert select_followups([quiet], TODAY, {}, 10, 7) == [quiet]
    stale = app(key="stale", last_update=date(2026, 9, 1))
    junk = [
        app(key="t", company="Northwind Test Co"),
        app(key="j", company="Join the team at Northwind"),
        app(key="n", company="Northwind Talent Network"),
        app(key="tc", company="Northwind Talent Community"),
        app(key="gd", company="Glassdoor Community"),
        app(key="news", company="Monday Newsletter"),
        app(key="blank", company="  "),
        app(key="note", notes="Please no followup on this one"),
        stale,
    ]
    assert select_followups(junk, TODAY, {}, 10, 7, max_age_days=60) == []
    center = app(key="center", company="Harbor Community Center", last_update=date(2026, 11, 1))
    assert select_followups([center], TODAY, {}, 10, 7) == [center]

    messages = [
        {
            "internalDate": "200",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Alex Example <alex@example.com>"},
                    {"name": "Message-ID", "value": "<latest@northwind.example>"},
                ]
            },
        },
        {
            "internalDate": "100",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Jobs <no-reply@greenhouse.io>"},
                    {"name": "Reply-To", "value": "Riley Quinn <riley@northwind.example>"},
                    {"name": "Message-ID", "value": "<older@northwind.example>"},
                ]
            },
        },
    ]
    address, rfc = choose_reply_target(messages, "alex@example.com")
    assert address == "riley@northwind.example"
    assert rfc == "<latest@northwind.example>"
    only_relay = [
        {
            "internalDate": "100",
            "payload": {"headers": [{"name": "From", "value": "Board <jobs@indeed.com>"}]},
        }
    ]
    assert choose_reply_target(only_relay, "") == ("", "")
    sent = [
        {
            "internalDate": "300",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Alex Example <alex@example.com>"},
                    {"name": "To", "value": "Notify <notifications@clearcompany.com>"},
                    {"name": "Cc", "value": "Hiring <jobs@cedar.example>"},
                    {"name": "Message-ID", "value": "<sent@cedar.example>"},
                ]
            },
        }
    ]
    assert choose_reply_target(sent, "alex@example.com") == ("jobs@cedar.example", "<sent@cedar.example>")
    from job_tracker.quality import is_relay_domain

    assert is_relay_domain("reply.testedrecruits.com")
    assert is_relay_domain("mail.clearcompany.com")
    assert is_relay_domain("jobs.customrelay.example", "customrelay.example")


def test_limit_keeps_the_most_recent_applied_dates_and_skips_unknown():
    older = app(key="a", date_applied=date(2026, 10, 1), company="Older Co")
    newer = app(key="b", date_applied=date(2026, 11, 20), company="Newer Co")
    middle = app(key="c", date_applied=date(2026, 11, 1), company="Middle Co")
    unknown = app(key="d", company="Unknown (Indeed)", date_applied=date(2026, 12, 1))
    selected = select_followups([older, unknown, middle, newer], TODAY, {}, 10, 7, limit=2)
    assert [item.company for item in selected] == ["Newer Co", "Middle Co"]


def test_template_is_signed_and_does_not_claim_it_was_sent():
    text = render_followup(app(), "Alex Example")
    assert "Northwind Labs" in text.body
    assert text.body.rstrip().endswith("Alex Example")
    assert "Web Developer" in text.subject
    assert "sent" not in text.body.lower()
    prompt = build_followup_prompt(app(), TODAY)
    assert "Northwind Labs" in prompt
    assert "Do not invent" in prompt
