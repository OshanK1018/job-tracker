from datetime import date

from job_tracker.filters import build_search_query, is_excluded
from job_tracker.models import Status
from job_tracker.rules import route_email

from helpers import message


def test_query_includes_the_since_date_and_drops_linkedin_alerts():
    query = build_search_query(date(2026, 10, 20))
    assert "after:2026/10/19" in query
    assert "-from:jobalerts-noreply@linkedin.com" in query
    assert "application" in query


def test_linkedin_job_alert_sender_is_excluded_even_if_the_subject_looks_real():
    email = message(
        from_addr="LinkedIn <jobalerts-noreply@linkedin.com>",
        subject="Your application was sent to Bluebird Analytics",
        body="Role: Junior QA Analyst",
    )
    assert is_excluded(email)
    assert route_email(email).action == "skip"


def test_linkedin_job_alert_subject_is_excluded():
    email = message(
        from_addr="jobs-noreply@linkedin.com",
        subject="New jobs for you this week",
        body="A job alert based on your profile.",
    )
    assert is_excluded(email)


def test_ziprecruiter_suggestion_is_excluded_and_confirmation_is_not():
    suggestion = message(
        from_addr="no-reply@ziprecruiter.com",
        subject="Jobs you might like",
        body="Here are some ideas.",
    )
    confirmation = message(
        from_addr="no-reply@ziprecruiter.com",
        subject='Your "Web Developer" application is complete',
        body="Your application at Northwind Labs! is on its way.",
    )
    assert is_excluded(suggestion)
    assert not is_excluded(confirmation)


def test_dice_promo_is_excluded_and_application_mail_is_not():
    promo = message(
        from_addr="Dice <news@dice.com>",
        subject="Your weekly jobs from Dice",
        body="Hiring now at companies you might like.",
    )
    application = message(
        from_addr="Dice <noreply@dice.com>",
        subject="We received your application",
        body="We received your application for IT Support Specialist at Harborline Systems.",
    )
    assert is_excluded(promo)
    assert not is_excluded(application)
    decision = route_email(application)
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.APPLIED


def test_handshake_match_and_profile_mail_is_excluded():
    match = message(
        from_addr="Handshake <noreply@joinhandshake.com>",
        subject="5 jobs match your profile",
        body="Take a look.",
    )
    profile = message(
        from_addr="noreply@joinhandshake.com",
        subject="A recruiter viewed your profile",
        body="Update your profile.",
    )
    sent = message(
        from_addr="noreply@joinhandshake.com",
        subject="Application sent to Paperplane Finance",
        body="Role: Implementation Specialist",
    )
    assert is_excluded(match)
    assert is_excluded(profile)
    assert not is_excluded(sent)


def test_security_code_and_otp_mail_is_excluded():
    code = message(subject="Your verification code is 482193", body="Enter this code to continue.")
    otp = message(subject="OTP for your account", body="482193")
    assert is_excluded(code)
    assert is_excluded(otp)
    assert route_email(code).action == "skip"
