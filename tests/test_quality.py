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


def test_one_word_role_does_not_match_a_longer_title():
    from job_tracker.normalize import roles_similar

    assert roles_similar("IT Support", "IT Support Specialist")
    assert not roles_similar("Designer", "Interior Designer")
    assert not roles_similar("Nurse", "Nurse Practitioner")


def test_registrable_domain_covers_subdomains_and_keeps_sofi_separate():
    from job_tracker.quality import is_non_job, registrable_domain

    assert registrable_domain("m.sofi.org") == "sofi.org"
    assert registrable_domain("m.sofi.org") != "sofi.com"
    assert "sofi.org" in DEFAULT_DENY_DOMAINS
    assert "chase.com" in DEFAULT_DENY_DOMAINS
    promo = message(from_addr="SoFi <hello@m.sofi.org>", subject="Your rewards")
    assert is_non_job(promo, classification(), set(DEFAULT_DENY_DOMAINS)) == "denylist"
    card = message(
        from_addr="Card <offers@insideapple.apple.com>",
        subject="Your Apple Card application",
        body="Your application for the card was received.",
    )
    assert is_non_job(card, classification(), set(DEFAULT_DENY_DOMAINS)) == "denylist"
    marketing = message(
        from_addr="Target <deals@em.target.com>",
        subject="Shop now",
        body="Unsubscribe from these offers. 20% off.",
    )
    assert is_non_job(marketing, classification(), set()) == "promo_sender"
    job = message(
        from_addr="Greenhouse <no-reply@us.greenhouse-mail.io>",
        subject="Thank you for applying",
        body="We received your application.",
    )
    assert is_non_job(job, classification(), set(DEFAULT_DENY_DOMAINS)) == ""


def test_agent_names_collapse_to_the_brand():
    from job_tracker.quality import resolve_company_and_source

    first = resolve_company_and_source(
        message(),
        "Alex Example - State Farm Agent",
        "Email",
    )
    second = resolve_company_and_source(
        message(),
        "State Farm Agent Alex Example",
        "Email",
    )
    third = resolve_company_and_source(message(), "State Farm", "Email")
    assert first[0] == second[0] == third[0] == "State Farm"
    items = [
        (
            message(id="m1", date=dt("2026-10-01")),
            classification(company="Alex Example - State Farm Agent", status=Status.APPLIED),
        ),
        (
            message(id="m2", date=dt("2026-11-01"), thread_id="t2"),
            classification(company="State Farm Agent Alex Example", status=Status.REJECTED),
        ),
    ]
    prepared = []
    for email, label in items:
        company, source = resolve_company_and_source(email, label.company, label.source)
        prepared.append((email, label.model_copy(update={"company": company, "source": source})))
    apps = merge_applications(prepared)
    assert len(apps) == 1
    assert apps[0].company == "State Farm"
    assert apps[0].status == Status.REJECTED


def test_sent_mail_and_the_user_name_are_not_a_company():
    sent = message(
        from_addr="Alex Example <alex@example.com>",
        label_ids=["SENT"],
        subject="Web Developer application — Alex Example",
    )
    reason = is_non_job(
        sent,
        classification(company="Alex Example"),
        set(),
        owner_email="alex@example.com",
    )
    assert reason == "user_name"
    kept = message(from_addr="Jobs <jobs@northwind.example>")
    assert (
        is_non_job(
            kept,
            classification(company="Alex Example"),
            set(),
            user_name="Alex Example",
        )
        == "user_name"
    )


def test_sent_mail_to_an_employer_is_kept_as_applied():
    from job_tracker.pipeline import prepare_pairs

    email = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Cedar Dental <jobs@cedardental.example>",
        subject="Dental Assistant application — Alex Example",
        body="Please find my resume attached.",
        label_ids=["SENT"],
        date=dt("2026-10-02"),
    )
    pairs = prepare_pairs(
        [(email, classification(company="Alex Example", role="Alex Example", status=Status.APPLIED))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert len(pairs) == 1
    assert pairs[0][1].company == "Cedar Dental"
    assert pairs[0][1].role == "Dental Assistant"
    assert pairs[0][1].status == Status.APPLIED
    apps = merge_applications(pairs)
    assert len(apps) == 1
    assert apps[0].company == "Cedar Dental"
    assert apps[0].date_applied == date(2026, 10, 2)


def test_sent_mail_to_personal_webmail_without_an_employer_is_skipped():
    from job_tracker.pipeline import prepare_pairs

    email = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Sam Person <sam@gmail.com>",
        subject="Hello",
        body="Sharing my resume.",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(email, classification(company="Alex Example", role=None))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert pairs == []


def test_sent_mail_names_the_employer_in_the_subject():
    from job_tracker.pipeline import prepare_pairs

    email = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Sam Person <sam@gmail.com>",
        subject="Application for Receptionist at Harbor Law",
        body="Resume attached.",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(email, classification(company="Alex Example", role=None))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert len(pairs) == 1
    assert pairs[0][1].company == "Harbor Law"
    assert pairs[0][1].role == "Receptionist"
    assert pairs[0][1].status == Status.APPLIED


def test_sent_reply_updates_last_activity_and_keeps_status():
    from job_tracker.pipeline import prepare_pairs

    inbound = message(
        id="m1",
        thread_id="t-law",
        from_addr="Harbor Law <jobs@harborlaw.example>",
        subject="Interview",
        date=dt("2026-10-01"),
    )
    reply = message(
        id="m2",
        thread_id="t-law",
        from_addr="Alex Example <alex@example.com>",
        to_addr="Harbor Law <jobs@harborlaw.example>",
        subject="Re: Interview",
        body="Thank you, I can meet Tuesday.",
        date=dt("2026-10-05"),
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [
            (inbound, classification(company="Harbor Law", role="Receptionist", status=Status.INTERVIEW)),
            (reply, classification(company="Alex Example", role=None, status=Status.APPLIED)),
        ],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    apps = merge_applications(pairs)
    assert len(apps) == 1
    assert apps[0].company == "Harbor Law"
    assert apps[0].status == Status.INTERVIEW
    assert apps[0].last_update == date(2026, 10, 5)
    assert apps[0].date_applied is None


def test_sent_cover_letter_then_rejection_stays_one_application():
    from job_tracker.pipeline import prepare_pairs

    sent = message(
        id="m1",
        thread_id="t-sign",
        from_addr="Alex Example <alex@example.com>",
        to_addr="Bright Sign <jobs@brightsign.example>",
        subject="Application for Installer at Bright Sign",
        body="Resume attached.",
        date=dt("2026-09-01"),
        label_ids=["SENT"],
    )
    rejection = message(
        id="m2",
        thread_id="t-sign",
        from_addr="Bright Sign <jobs@brightsign.example>",
        subject="Your application",
        body="We will not be moving forward.",
        date=dt("2026-10-01"),
    )
    pairs = prepare_pairs(
        [
            (sent, classification(company="Alex Example", role=None, status=Status.APPLIED)),
            (
                rejection,
                classification(company="Bright Sign", role="Installer", status=Status.REJECTED),
            ),
        ],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    apps = merge_applications(pairs)
    assert len(apps) == 1
    assert apps[0].company == "Bright Sign"
    assert apps[0].status == Status.REJECTED
    assert apps[0].date_applied == date(2026, 9, 1)
    assert apps[0].role == "Installer"


def test_company_suffix_on_a_role_merges_with_the_blank_row():
    items = [
        (
            message(id="m1", date=dt("2026-10-01"), thread_id="t1"),
            classification(
                company="State Farm",
                role="Receptionist - State Farm Agent Team Member",
                status=Status.INTERVIEW,
            ),
        ),
        (
            message(id="m2", date=dt("2026-10-15"), thread_id="t2"),
            classification(company="State Farm", role="Receptionist", status=Status.INTERVIEW),
        ),
        (
            message(id="m3", date=dt("2026-11-01"), thread_id="t3"),
            classification(company="State Farm", role="", status=Status.REJECTED),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].role == "Receptionist"
    assert apps[0].status == Status.REJECTED
    assert apps[0].company == "State Farm"


def test_cached_employer_beats_a_smashed_domain_and_webmail_still_counts():
    from job_tracker.pipeline import prepare_pairs
    from job_tracker.quality import extract_sent_employer

    smashed = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="jobs@cedarpinepestcontrol.example",
        subject="Technician application — Alex Example",
        label_ids=["SENT"],
    )
    company, _role = extract_sent_employer(
        smashed,
        classification(company="Cedar Pine Pest Control"),
        user_name="Alex Example",
        owner_email="alex@example.com",
    )
    assert company == "Cedar Pine Pest Control"

    home_care = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="jobs@homecareny.example",
        subject="Aide application — Alex Example",
        label_ids=["SENT"],
    )
    company, _role = extract_sent_employer(
        home_care,
        classification(company="Northwind Home Care Agency"),
        user_name="Alex Example",
        owner_email="alex@example.com",
    )
    assert company == "Northwind Home Care Agency"

    bare_domain = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="jobs@cedarpinepestcontrol.example",
        subject="Technician application — Alex Example",
        label_ids=["SENT"],
    )
    company, _role = extract_sent_employer(
        bare_domain,
        classification(company="Alex Example"),
        user_name="Alex Example",
        owner_email="alex@example.com",
    )
    assert company == "Cedar Pine Pest Control"

    webmail = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Sam Person <sam@yahoo.com>",
        subject="Hello",
        body="Resume attached.",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(webmail, classification(company="Harbor Law", role="Receptionist"))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert len(pairs) == 1
    assert pairs[0][1].company == "Harbor Law"


def test_craigslist_is_a_source_and_staffing_uses_the_real_employer():
    from job_tracker.pipeline import prepare_pairs

    sent = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Reply <post@job.craigslist.org>",
        subject="Web Developer application — Alex Example",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(sent, classification(company="Harbor Law", role="Web Developer"))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert pairs[0][1].company == "Harbor Law"
    assert pairs[0][1].source == "Craigslist"

    unknown = message(
        id="m9",
        thread_id="t9",
        from_addr="Alex Example <alex@example.com>",
        to_addr="Reply <post@reply.craigslist.org>",
        subject="Hello",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(unknown, classification(company="Alex Example", role=None))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert pairs[0][1].company == "Unknown (Craigslist)"
    assert pairs[0][1].source == "Craigslist"

    staffing = message(
        id="m8",
        thread_id="t8",
        from_addr="Alex Example <alex@example.com>",
        to_addr="Riley Quinn <riley@phaxis.com>",
        subject="Web Developer application — Alex Example",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(staffing, classification(company="Northwind Labs", role="Web Developer"))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert pairs[0][1].company == "Northwind Labs"
    assert "Phaxis" not in pairs[0][1].company

    relay = message(
        id="m7",
        thread_id="t7",
        from_addr="Northwind Labs <jobs@phaxis.com>",
        subject="Your application",
        body="We received your application.",
    )
    pairs = prepare_pairs([(relay, classification(company="Phaxis", role="Web Developer"))], set())
    assert pairs[0][1].company == "Northwind Labs"

    listing = message(
        id="m6",
        thread_id="t6",
        from_addr="Craigslist <jobs@job.craigslist.org>",
        subject="New posting",
        body="A local posting.",
    )
    pairs = prepare_pairs([(listing, classification(company="Craigslist", role=None))], set())
    assert pairs[0][1].company == "Unknown (Craigslist)"
    assert pairs[0][1].source == "Craigslist"


def test_sentence_company_falls_back_and_roles_lose_boilerplate():
    from job_tracker.pipeline import prepare_pairs
    from job_tracker.quality import sanitize_role

    email = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Cedar Dental <jobs@cedardental.example>",
        subject="Hello",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [
            (
                email,
                classification(
                    company="Please see the attached resume",
                    role="the Software Engineering Intern role",
                ),
            )
        ],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert pairs[0][1].company == "Cedar Dental"
    assert pairs[0][1].role == "Software Engineering Intern"
    assert sanitize_role("the C++ Developer job was submitted successfully") == "C++ Developer"


def test_surveys_are_dropped_and_a_webmail_person_is_not_the_company():
    from job_tracker.pipeline import prepare_pairs

    survey = message(
        from_addr="Surveys <news@northwind.example>",
        subject="Northwind Labs Candidate Experience Surveys",
        body="Tell us about your interview. Unsubscribe.",
    )
    reason = is_non_job(
        survey,
        classification(company="Northwind Labs Candidate Experience Surveys"),
        set(),
    )
    assert reason == "survey"
    assert prepare_pairs([(survey, classification(company="Northwind Labs"))], set()) == []

    signed = message(
        id="m4",
        thread_id="t4",
        from_addr="Alex Example <alex@gmail.com>",
        subject="Following up",
        body="Hello\n\nThanks,\nAlex Example\nNorthwind Labs\n",
    )
    pairs = prepare_pairs(
        [(signed, classification(company="Alex Example", role="Web Developer"))],
        set(),
    )
    assert pairs[0][1].company == "Northwind Labs"

    bare = message(
        id="m5",
        thread_id="t5",
        from_addr="Alex Example <alex@outlook.com>",
        subject="Following up",
        body="Hello there.",
    )
    pairs = prepare_pairs(
        [(bare, classification(company="Alex Example", role="Web Developer"))],
        set(),
    )
    assert pairs[0][1].company == "Unknown"


def test_ats_prefix_is_not_the_employer_and_role_keeps_parentheses():
    assert sanitize_company("MyWorkday T-Mobile") == "T-Mobile"
    assert sanitize_company("MyGreenhouse") is None
    assert sanitize_company("Glassdoor Community") is None
    from job_tracker.quality import sanitize_role

    assert sanitize_role("Registered Nurse (RN)") == "Registered Nurse (RN)"


def test_board_sender_does_not_become_the_company():
    from job_tracker.quality import resolve_company_and_source

    email = message(
        from_addr="Indeed Apply <jobs@indeed.com>",
        subject="Your application to Northwind Labs",
        body="You applied to Web Developer at Northwind Labs.",
    )
    company, source = resolve_company_and_source(email, "Indeed Apply", "Email")
    assert company == "Northwind Labs"
    assert source == "Indeed"
    unknown, source = resolve_company_and_source(
        message(from_addr="Alex Example <alex@ziprecruiter.com>", subject="Hello"),
        "Alex Example @ ZipRecruiter",
        "Email",
    )
    assert unknown == "Unknown (ZipRecruiter)"
    assert source == "ZipRecruiter"


def test_role_fragment_is_cleared():
    from job_tracker.quality import sanitize_role

    assert sanitize_role("purpose of applying for a") is None
    assert sanitize_role("IT Support Specialist") == "IT Support Specialist"


def test_rebuild_dry_run_prints_counts_without_writing(tmp_path):
    from job_tracker.constants import LOGIC_VERSION
    from job_tracker.store import Store

    store = Store(tmp_path / "cache.sqlite")
    email = message(
        id="m1",
        from_addr="News <deals@em.target.com>",
        subject="Shop now",
        body="Unsubscribe. 20% off rewards.",
    )
    kept = message(
        id="m2",
        thread_id="t2",
        from_addr="Greenhouse <no-reply@us.greenhouse-mail.io>",
        subject="Thank you for applying",
        body="We received your application.",
        date=dt("2026-11-01"),
    )
    store.save_message(email)
    store.save_message(kept)
    store.save_classification(
        email.id,
        classification(company="Target", status=Status.APPLIED),
        LOGIC_VERSION,
    )
    store.save_classification(
        kept.id,
        classification(company="Northwind Labs", status=Status.APPLIED),
        LOGIC_VERSION,
    )
    store.close()

    class Boom:
        def write_rows(self, rows):
            raise AssertionError("dry run wrote the sheet")

    from job_tracker.config import Settings
    from job_tracker.pipeline import run_rebuild

    stats = run_rebuild(
        Settings(database_path=tmp_path / "cache.sqlite"),
        since=date(2026, 10, 20),
        today=date(2026, 12, 4),
        sheets=Boom(),
        store=Store(tmp_path / "cache.sqlite"),
        dry_run=True,
    )
    assert stats.claude_calls == 0
    assert stats.applications == 1
    assert stats.status_counts["applied"] == 1
    assert stats.drops.get("denylist", 0) == 1


def test_manual_rows_are_kept_and_blank_notes_attach_once():
    from job_tracker.constants import SHEET_HEADERS
    from job_tracker.models import Application
    from job_tracker.pipeline import _unmatched_rows
    from job_tracker.sheets import application_to_row, copy_notes_onto

    recent = Application(
        company="Northwind Labs",
        role="Web Developer",
        status=Status.APPLIED,
        last_update=date(2026, 11, 2),
        key="a",
    )
    older = Application(
        company="Northwind Labs",
        role="Nurse",
        status=Status.APPLIED,
        last_update=date(2026, 10, 1),
        key="b",
    )
    blank = application_to_row(
        Application(company="Northwind Labs", role="", status=Status.APPLIED, notes="general note", key="c"),
        date(2026, 12, 4),
    )
    manual = application_to_row(
        Application(company="Marble Education", role="Teacher", status=Status.APPLIED, notes="mine", key="d"),
        date(2026, 12, 4),
    )
    existing = [list(SHEET_HEADERS), blank, manual]
    copy_notes_onto([recent, older], existing)
    assert recent.notes == "general note"
    assert older.notes == ""
    extra = _unmatched_rows(existing, [recent, older], date(2026, 12, 4), 10)
    assert len(extra) == 1
    assert extra[0][0] == "Marble Education"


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
