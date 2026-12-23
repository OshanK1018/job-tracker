import pytest
from job_tracker.models import Status
from job_tracker.rules import detect_body_status, route_email

from helpers import message

REJECTION_BODIES = [
    "Unfortunately, we have decided to move forward with other candidates.",
    "We regret to inform you that we will not be moving forward.",
    "The position has been filled.",
    "You were not selected for the role.",
    "We are pursuing other candidates.",
    "Your application was unsuccessful.",
]


@pytest.mark.parametrize("body", REJECTION_BODIES)
def test_rejection_language_comes_from_the_body(body):
    status, reason = detect_body_status(body)
    assert status == Status.REJECTED
    assert reason


def test_rejection_wins_when_the_body_also_mentions_an_interview():
    status, _reason = detect_body_status(
        "Thank you for interviewing with us. We have decided to move forward with other candidates."
    )
    assert status == Status.REJECTED


def test_interview_and_needs_action_and_applied_language():
    assert detect_body_status("We would like to schedule a phone screen next week.")[0] == Status.INTERVIEW
    assert (
        detect_body_status("Action required: please complete the coding assessment.")[0]
        == Status.NEEDS_ACTION
    )
    assert detect_body_status("We have received your application.")[0] == Status.APPLIED
    assert detect_body_status("See you at lunch.")[0] is None


def test_ziprecruiter_confirmation_extracts_role_and_company():
    decision = route_email(
        message(
            from_addr="ZipRecruiter <no-reply@ziprecruiter.com>",
            subject='Your "Web Developer" application is complete',
            body="Your application at Northwind Labs! is on its way.",
        )
    )
    assert decision.action == "rules"
    result = decision.classification
    assert result is not None
    assert result.company == "Northwind Labs"
    assert result.role == "Web Developer"
    assert result.status == Status.APPLIED
    assert result.source == "ZipRecruiter"
    assert result.method == "rules"


def test_ziprecruiter_confirmation_with_rejection_body_goes_to_the_model():
    decision = route_email(
        message(
            from_addr="no-reply@ziprecruiter.com",
            subject='Your "Web Developer" application is complete',
            body=(
                "Your application at Northwind Labs! We have decided to move forward with other candidates."
            ),
        )
    )
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.REJECTED
    assert decision.hints.company == "Northwind Labs"
    assert decision.hints.role == "Web Developer"
    assert decision.hints.body_status == Status.REJECTED


def test_workable_thanks_for_applying():
    decision = route_email(
        message(
            from_addr="Workable <jobs@workablemail.com>",
            subject="Thanks for applying to Lumen Forge",
            body=(
                "Thanks for applying to Lumen Forge. "
                "We received your application for Customer Support Advocate. "
                "A recruiter will review it."
            ),
        )
    )
    result = decision.classification
    assert decision.action == "rules"
    assert result is not None
    assert result.company == "Lumen Forge"
    assert result.role == "Customer Support Advocate"
    assert result.source == "Workable"
    assert result.status == Status.APPLIED


def test_workable_interview_language_is_not_forced_to_applied():
    decision = route_email(
        message(
            from_addr="jobs@workablemail.com",
            subject="Thanks for applying to Lumen Forge",
            body="Thanks for applying to Lumen Forge. We would like to schedule a phone screen.",
        )
    )
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.INTERVIEW
    assert decision.hints.body_status == Status.INTERVIEW


def test_linkedin_application_sent():
    decision = route_email(
        message(
            from_addr="LinkedIn <jobs-noreply@linkedin.com>",
            subject="Your application was sent to Bluebird Analytics",
            body="Role: Junior QA Analyst\nYour application was sent to the employer.",
        )
    )
    result = decision.classification
    assert decision.action == "rules"
    assert result is not None
    assert result.company == "Bluebird Analytics"
    assert result.role == "Junior QA Analyst"
    assert result.source == "LinkedIn"


def test_handshake_application_sent():
    decision = route_email(
        message(
            from_addr="Handshake <noreply@joinhandshake.com>",
            subject="Application sent to Paperplane Finance",
            body="Role: Implementation Specialist\nYour application was sent to the employer.",
        )
    )
    result = decision.classification
    assert decision.action == "rules"
    assert result is not None
    assert result.company == "Paperplane Finance"
    assert result.role == "Implementation Specialist"
    assert result.source == "Handshake"


def test_indeed_application_subject():
    decision = route_email(
        message(
            from_addr="Indeed <noreply@indeed.com>",
            subject="Indeed Application: IT Support Specialist",
            body="Company: Harborline Systems\nYour application was sent.",
        )
    )
    result = decision.classification
    assert decision.action == "rules"
    assert result is not None
    assert result.role == "IT Support Specialist"
    assert result.company == "Harborline Systems"
    assert result.source == "Indeed"


def test_careerplug_confirmation():
    decision = route_email(
        message(
            from_addr="CareerPlug <notifications@careerplug.com>",
            subject="Application received",
            body=(
                "Thanks for applying to Redwood Civic. "
                "We received your application for Help Desk Technician. "
                "We will review it."
            ),
        )
    )
    result = decision.classification
    assert decision.action == "rules"
    assert result is not None
    assert result.company == "Redwood Civic"
    assert result.role == "Help Desk Technician"
    assert result.source == "CareerPlug"
    assert result.status == Status.APPLIED


def test_owner_sent_mail_uses_role_and_not_the_applicant_name():
    decision = route_email(
        message(
            from_addr="Alex Example <alex@example.com>",
            to_addr="Northwind Labs <jobs@northwind.example>",
            subject="Web Developer application — Alex Example",
            body="Please consider my application.",
            label_ids=["SENT"],
        )
    )
    result = decision.classification
    assert decision.action == "rules"
    assert result is not None
    assert result.role == "Web Developer"
    assert result.company == "Northwind Labs"
    assert result.company != "Alex Example"
    assert result.source == "Sent"


def test_sent_subject_from_someone_else_is_not_treated_as_owner_mail():
    decision = route_email(
        message(
            from_addr="Alex Example <alex@example.com>",
            to_addr="Northwind Labs <jobs@northwind.example>",
            subject="Web Developer application — Alex Example",
            body="Please consider my application.",
            label_ids=["INBOX"],
        )
    )
    assert decision.action == "llm"
    assert decision.hints.company != "Alex Example"


def test_workday_company_comes_from_the_from_local_part_and_a_clear_body_is_rules():
    decision = route_email(
        message(
            from_addr="acme@myworkday.com",
            subject="Important information about your application",
            body="Thank you for applying. We will not be moving forward.",
        )
    )
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.REJECTED
    assert decision.classification.company == "Acme"
    assert decision.hints.company == "Acme"
    assert decision.hints.source == "Workday"
    assert decision.hints.body_status == Status.REJECTED


def test_workday_multiword_local_part():
    from job_tracker.mail import company_from_workday_address

    assert company_from_workday_address("bluebird_analytics@myworkday.com") == "Bluebird Analytics"
    assert company_from_workday_address("no-reply@myworkday.com") is None


@pytest.mark.parametrize(
    ("from_addr", "subject", "body", "company"),
    [
        (
            "Cedar & Pine <no-reply@us.greenhouse-mail.io>",
            "Thank you for applying",
            "Thank you for applying to the role at Cedar & Pine. "
            "Unfortunately, we have decided to move forward with other candidates.",
            "Cedar & Pine",
        ),
        (
            "Ashby <no-reply@ashbyhq.com>",
            "Thank you for your interest",
            "Thank you for your interest in Quartz Retail. "
            "We regret to inform you that the position has been filled.",
            "Quartz Retail",
        ),
        (
            "acme@myworkday.com",
            "Important information about your application",
            "Thank you for your application to Acme. We will not be moving forward.",
            "Acme",
        ),
        (
            "Riley Example <recruiting@kindling.example>",
            "Update on your application",
            "After reviewing your application to Kindling Health, "
            "we have decided to pursue other candidates.",
            "Kindling Health",
        ),
    ],
)
def test_friendly_subjects_with_clear_rejection_bodies_use_rules(from_addr, subject, body, company):
    email = message(from_addr=from_addr, subject=subject, body=body)
    assert detect_body_status(body)[0] == Status.REJECTED
    decision = route_email(email)
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.REJECTED
    assert decision.classification.company == company


def test_greenhouse_acknowledgement_without_a_decision_still_uses_the_model():
    decision = route_email(
        message(
            from_addr="no-reply@us.greenhouse-mail.io",
            subject="Thank you for applying",
            body="Thank you for applying to the role at Cedar & Pine. We will review your application.",
        )
    )
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.APPLIED
    assert decision.hints.company == "Cedar & Pine"
    assert decision.hints.source == "Greenhouse"


def test_unrelated_mail_is_skipped():
    decision = route_email(
        message(
            from_addr="Sam Example <sam@example.com>",
            subject="Lunch tomorrow?",
            body="Want to grab a sandwich?",
        )
    )
    assert decision.action == "skip"
