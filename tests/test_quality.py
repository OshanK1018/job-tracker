from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from job_tracker.models import Status
from job_tracker.quality import DEFAULT_DENY_DOMAINS, is_non_job, sanitize_company
from job_tracker.rules import detect_body_status
from job_tracker.tracker import merge_applications

from helpers import classification, dt, message


def test_retail_domain_and_promo_mail_are_not_applications():
    assert "walgreens.com" in DEFAULT_DENY_DOMAINS
    retail = message(from_addr="Deals <news@eml.pine-retail.example>", subject="Your order shipped")
    reason = is_non_job(retail, classification(), {"pine-retail.example"})
    assert reason
    promo = message(
        from_addr="Shop <news@market.example>",
        subject="Shop now: 20% off",
        body="Unsubscribe from these rewards emails.",
        list_unsubscribe=True,
    )
    assert is_non_job(promo, classification(), set())
    real = message(
        from_addr="Jobs <jobs@market.example>",
        subject="Thank you for applying",
        body="We received your application. Unsubscribe from this ATS.",
        list_unsubscribe=True,
    )
    assert is_non_job(real, classification(), set()) == ""


def test_match_receipt_is_applied_not_rejected():
    body = "Thanks for applying. We'll contact you if there's a match."
    status, _reason = detect_body_status(body)
    assert status == Status.APPLIED


def test_company_fragments_are_dropped_or_replaced_by_the_display_name():
    assert sanitize_company("Elephant Stock](https://www.example", "") == "Elephant Stock"
    assert (
        sanitize_company("Northwind](https://jobs.example", "Northwind Labs <jobs@northwind.example>")
        == "Northwind Labs"
    )
    assert (
        sanitize_company("Hunter College and I live on Staten Island", "No Reply <noreply@college.example>")
        is None
    )
    assert sanitize_company("Checkout Select 'Use card' for 10% off", "") is None
    assert sanitize_company("AWS: Educative's hands-on quizzes for you", "") is None


def test_similar_roles_merge_and_a_later_rejection_wins():
    items = [
        (
            message(id="m1", date=dt("2026-10-01"), thread_id="t1"),
            classification(company="Northwind Labs", role="IT Support", status=Status.INTERVIEW),
        ),
        (
            message(id="m2", date=dt("2026-11-02"), thread_id="t2"),
            classification(company="Northwind Labs", role="IT Support Specialist", status=Status.REJECTED),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].status == Status.REJECTED
    assert "Specialist" in apps[0].role


def test_punctuation_and_initials_normalize_to_one_company():
    items = [
        (
            message(id="m1", date=dt("2026-10-01")),
            classification(company="R.R. Harborline", role="Web Developer"),
        ),
        (
            message(id="m2", date=dt("2026-10-02"), thread_id="t2"),
            classification(company="RR Harborline…", role="Web Developer", status=Status.INTERVIEW),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].status == Status.INTERVIEW


def test_last_update_uses_the_tracker_timezone():
    moment = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
    apps = merge_applications(
        [(message(date=moment), classification(status=Status.APPLIED))],
        zone=ZoneInfo("America/New_York"),
    )
    assert apps[0].last_update == date(2026, 12, 4)


def test_date_applied_can_precede_since_when_the_thread_started_earlier():
    early = message(id="m1", date=dt("2026-09-01"), thread_id="t1")
    later = message(id="m2", date=dt("2026-11-01"), thread_id="t1")
    started = merge_applications(
        [
            (early, classification(status=Status.APPLIED)),
            (later, classification(status=Status.INTERVIEW)),
        ],
        since=date(2026, 10, 20),
    )
    assert started[0].date_applied == date(2026, 9, 1)


def test_rebuild_uses_the_cache_and_keeps_notes(tmp_path):
    from job_tracker.config import Settings
    from job_tracker.constants import SHEET_HEADERS
    from job_tracker.pipeline import run_rebuild
    from job_tracker.sheets import application_to_row
    from job_tracker.store import Store

    store = Store(tmp_path / "cache.sqlite")
    email = message(
        id="m1",
        from_addr="Northwind Labs <jobs@northwind.example>",
        subject="Thanks for applying",
        body="We received your application.",
    )
    store.save_message(email)
    from job_tracker.constants import LOGIC_VERSION
    from job_tracker.models import Application

    store.save_classification(
        email.id,
        classification(company="Northwind](https://jobs.example", status=Status.APPLIED),
        LOGIC_VERSION,
    )
    existing = application_to_row(
        Application(
            company="Northwind Labs",
            role="Web Developer",
            status=Status.APPLIED,
            notes="called Friday",
            key="x",
        ),
        date(2026, 12, 4),
    )

    class Sheets:
        def __init__(self):
            self.rows = [list(SHEET_HEADERS), existing]

        def ensure_tab(self):
            return None

        def read_rows(self):
            return self.rows

        def write_rows(self, rows):
            self.rows = rows

    sheets = Sheets()
    stats = run_rebuild(
        Settings(),
        since=date(2026, 10, 20),
        today=date(2026, 12, 4),
        sheets=sheets,
        store=store,
    )
    assert stats.claude_calls == 0
    assert stats.applications == 1
    assert sheets.rows[1][0] == "Northwind Labs"
    assert sheets.rows[1][9] == "called Friday"
    store.close()
