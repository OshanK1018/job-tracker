"""Rules that clear the Claude backlog, and the company rows those rules must not junk."""

from datetime import date

from job_tracker.budget import price_usd, rates_for_model
from job_tracker.classifier import AnthropicClassifier, ClaudeUnavailable
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION
from job_tracker.filters import is_excluded, noise_reason
from job_tracker.models import RuleHints, Status
from job_tracker.normalize import normalize_company
from job_tracker.pipeline import (
    ambiguous_messages,
    estimate_ambiguous_spend,
    prepare_pairs,
    run_classify_ambiguous,
)
from job_tracker.quality import (
    DEFAULT_DENY_DOMAINS,
    pre_claude_skip,
    resolve_company_and_source,
    sanitize_company,
)
from job_tracker.rules import detect_body_status, route_email
from job_tracker.store import Store
from job_tracker.tracker import merge_applications

from helpers import classification, dt, message


def test_suggestions_are_not_applications_but_finish_reminders_are():
    opening = message(
        from_addr="ZipRecruiter <no-reply@ziprecruiter.com>",
        subject="An opening for you!",
        body="We found an opening for you at a local shop.",
    )
    recommended = message(
        from_addr="no-reply@ziprecruiter.com",
        subject="Jobs recommended for you",
        body="Jobs recommended for you this week.",
    )
    still = message(
        from_addr="no-reply@ziprecruiter.com",
        subject="Still interested in these jobs?",
        body="Still interested in these jobs? Take a look.",
    )
    indeed = message(
        from_addr="Indeed <noreply@indeed.com>",
        subject="A role you might like",
        body="This role could be a great match. Submit a quick application.",
    )
    saved = message(
        from_addr="LinkedIn <jobs-noreply@linkedin.com>",
        subject="Your saved job is waiting",
        body="A reminder about your saved job.",
    )
    outreach = message(
        from_addr="Pat Recruiter <pat@staffing.example>",
        subject="A role for you",
        body="I came across your profile and wanted to encourage you to apply.",
    )
    for email in (opening, recommended, still, indeed, saved, outreach):
        assert is_excluded(email)
        assert route_email(email).action == "skip"

    wants = message(
        from_addr="Jobs <jobs@northwind.example>",
        subject="Northwind wants your application",
        body="Northwind wants your application for the technician role.",
    )
    finish = message(
        from_addr="Jobs <jobs@northwind.example>",
        subject="Reminder",
        body="Please finish your application. We weren't the right fit is not what this says.",
    )
    assert not is_excluded(wants)
    assert noise_reason(wants) == ""
    assert not is_excluded(finish)
    assert detect_body_status(finish.body)[0] == Status.NEEDS_ACTION


def test_promo_welcome_digest_and_verification_are_not_applications():
    welcome = message(
        from_addr="Handshake <noreply@joinhandshake.com>",
        subject="Welcome aboard",
        body="Here's what's next for your account.",
    )
    fair = message(
        from_addr="Events <news@campus.example>",
        subject="Career fair this Friday",
        body="Join the career fair and meet employers.",
    )
    digest = message(
        from_addr="LinkedIn <news@linkedin.com>",
        subject="Your weekly digest",
        body="Posts and salary insights for your network.",
    )
    code = message(
        from_addr="Workday <acme@myworkday.com>",
        subject="Verify your Workday account",
        body="Your verification code is 482193.",
    )
    tutorial = message(
        from_addr="Assess <hello@practice.example>",
        subject="Try a tutorial",
        body="This tutorial assessment is a practice assessment, not a job.",
    )
    eeo = message(
        from_addr="HR <hr@northwind.example>",
        subject="Voluntary form",
        body="Please complete the equal employment opportunity questionnaire.",
    )
    for email in (welcome, fair, digest, code, tutorial, eeo):
        assert is_excluded(email), email.subject


def test_incomplete_beats_rejection_and_a_conditional_is_not_a_rejection():
    body = (
        "Your application to Company3 is incomplete. Please finish your application. "
        "If we are successful in filling our role we will write again. "
        "Some readers might think we weren't the right fit."
    )
    assert detect_body_status(body)[0] == Status.NEEDS_ACTION
    assert detect_body_status("If you are not selected, we will keep your resume.")[0] is None
    decision = route_email(
        message(
            from_addr="Company3 <jobs@company3.example>",
            subject="Your application",
            body="Your application is incomplete. Please complete your application.",
        )
    )
    assert decision.action == "rules"
    assert decision.classification is not None
    assert decision.classification.status == Status.NEEDS_ACTION
    assert decision.classification.company == "Company3"
    assert sanitize_company("Company3") == "Company3"


def test_clear_phrases_are_decided_by_rules():
    applied = message(
        from_addr="Jobs <jobs@northwind.example>",
        subject="Update",
        body="Your application to Northwind Labs was submitted successfully and has been received. "
        "Your application was viewed. We received your resume.",
    )
    rejected = message(
        from_addr="Harbor Labs <jobs@harbor.example>",
        subject="Update",
        body="Harbor Labs was successful in filling our role. We weren't the right fit "
        "and are unable to review your application.",
    )
    interview = message(
        from_addr="Lumen Forge <jobs@lumen.example>",
        subject="Next step",
        body="We would like to invite you to a phone screening.",
    )
    assert route_email(applied).classification.status == Status.APPLIED
    assert route_email(rejected).classification.status == Status.REJECTED
    assert route_email(interview).classification.status == Status.INTERVIEW

    greenhouse = route_email(
        message(
            from_addr="Cedar & Pine <no-reply@us.greenhouse-mail.io>",
            subject="Thank you for applying",
            body="Thank you for applying. Your application to Cedar & Pine has been received.",
        )
    )
    assert greenhouse.action == "rules"
    assert greenhouse.classification.status == Status.APPLIED
    vague = route_email(
        message(
            from_addr="no-reply@us.greenhouse-mail.io",
            subject="Thank you for applying",
            body="Thank you for applying to the role at Cedar & Pine. We will review your application.",
        )
    )
    assert vague.action == "rules"
    assert vague.classification is not None
    assert vague.classification.status == Status.APPLIED


def test_sent_cover_letter_does_not_become_the_employer_and_a_reply_inherits_the_thread():
    sent = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Bright Sign <jobs@brightsign.example>",
        subject="Installer application — Alex Example",
        body="I worked at Corner Cafe and studied at Lakeside College. I am excited about this role.",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(sent, classification(company="Corner Cafe", role="Barista"))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert len(pairs) == 1
    assert pairs[0][1].company == "Bright Sign"
    assert pairs[0][1].role == "Installer"

    inbound = message(
        id="m1",
        thread_id="t-sign",
        from_addr="Bright Sign <jobs@brightsign.example>",
        subject="Your application",
        body="We received your application for Installer.",
        date=dt("2026-10-01"),
    )
    reply = message(
        id="m2",
        thread_id="t-sign",
        from_addr="Bright Sign <jobs@brightsign.example>",
        subject="Re: Your application",
        body="I used to work at Corner Cafe. Thanks for the note.",
        date=dt("2026-10-05"),
    )
    pairs = prepare_pairs(
        [
            (inbound, classification(company="Bright Sign", role="Installer", status=Status.APPLIED)),
            (
                reply,
                classification(company="Corner Cafe", role="Barista", status=Status.APPLIED, method="llm"),
            ),
        ],
        set(),
    )
    apps = merge_applications(pairs)
    assert len(apps) == 1
    assert apps[0].company == "Bright Sign"
    assert apps[0].role == "Installer"


def test_company_names_merge_and_junk_stays_out():
    assert sanitize_company("'@Home Therapy") == "@Home Therapy"
    assert sanitize_company("join the HireHawk talent network") == "HireHawk"
    assert sanitize_company("A great organization") is None
    assert normalize_company("Astoncarter") == normalize_company("Aston Carter")
    assert normalize_company("Jennifertemps") == normalize_company("Jennifer Temps")
    assert normalize_company("Rentquestnyc") == normalize_company("Rent Quest NYC")
    assert normalize_company("Trexquant Investment LP") == normalize_company("Trexquant Investment")
    assert normalize_company("Beacon Hill Staffing Group") == normalize_company("Beacon Hill")
    assert normalize_company("Compu-Vision Consulting Inc.") == normalize_company("Compu-Vision")
    assert normalize_company("Gruppo Orsero") == normalize_company("Orsero Group")
    assert normalize_company("The Center for Family Support (CFS)") == normalize_company(
        "The Center for Family Support"
    )
    assert normalize_company("NYU Langone") == normalize_company("NYU Langone Health")
    assert normalize_company("City of New York") == normalize_company("The City of New York")
    assert normalize_company("Tunnel to Towers Foundation") == normalize_company("Tunnel to Towers")
    assert normalize_company("Mercury") != normalize_company("Mercury Insurance")

    long_name = "Northwind Regional Community Health and Education Collaborative"
    assert sanitize_company(long_name) == long_name
    unnamed, source = resolve_company_and_source(
        message(from_addr="Indeed <jobs@indeed.com>", subject="Hello", body="Thanks."),
        "Indeed",
        "Email",
    )
    assert unnamed == "Unknown (Indeed)"
    assert source == "Indeed"

    breezy, source = resolve_company_and_source(
        message(
            from_addr="Breezy HR <jobs@breezy.hr>",
            subject="Your application",
            body="Your application to Oakwood Dental Arts was received.",
        ),
        "Breezy HR",
        "Email",
    )
    assert breezy == "Oakwood Dental Arts"
    assert source == "Breezy HR"

    hear, _source = resolve_company_and_source(
        message(
            from_addr="Alex Rivera <alex@acme-health.example>",
            subject="Following up",
            body="Hello\n\nThanks,\nAlex Rivera\nAcme Health\n",
        ),
        "Alex Rivera",
        "Email",
    )
    assert hear == "Acme Health"

    jordan = message(from_addr="Jordan <jordan@gmail.com>", subject="Hello", body="Checking in.")
    assert prepare_pairs([(jordan, classification(company="Jordan", role=None))], set()) == []

    reddit = message(from_addr="Reddit <noreply@reddit.com>", subject="A post", body="New post.")
    assert pre_claude_skip(reddit, set(DEFAULT_DENY_DOMAINS)) == "denylist"
    aid = message(
        from_addr="Aid <news@studentaid.gov>",
        subject="Your aid",
        body="A federal student aid update.",
    )
    assert is_excluded(aid)


def test_mailbox_name_uses_the_signature_and_a_roleless_thread_rejection_joins():
    maven, _source = resolve_company_and_source(
        message(
            from_addr="Temp Jobs Inbox <jobs@maven.example>",
            subject="Your application",
            body="Hello\n\nThanks,\nAlex Example\nMaven Recruiting Group\n",
        ),
        "Temp Jobs Inbox",
        "Email",
    )
    assert maven == "Maven Recruiting Group"

    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t-role", date=dt("2026-10-01")),
                classification(company="MTA", role="Operator", status=Status.APPLIED),
            ),
            (
                message(id="m2", thread_id="t-other", date=dt("2026-10-02")),
                classification(company="MTA", role="Conductor", status=Status.APPLIED),
            ),
            (
                message(id="m3", thread_id="t-role", date=dt("2026-10-20")),
                classification(
                    company="Metropolitan Transportation Authority",
                    role="",
                    status=Status.REJECTED,
                ),
            ),
        ]
    )
    by_role = {app.role: app for app in apps}
    assert "" not in by_role
    assert by_role["Operator"].status == Status.REJECTED
    assert by_role["Conductor"].status == Status.APPLIED


def test_family_support_interview_is_one_row():
    items = [
        (
            message(id="m1", thread_id="t1", date=dt("2026-12-01")),
            classification(
                company="The Center for Family Support",
                role="Direct Support Professional",
                status=Status.APPLIED,
            ),
        ),
        (
            message(id="m2", thread_id="t2", date=dt("2026-12-10")),
            classification(
                company="The Center for Family Support (CFS)",
                role="Direct Support Professional",
                status=Status.NEEDS_ACTION,
            ),
        ),
        (
            message(id="m3", thread_id="t3", date=dt("2026-12-11")),
            classification(
                company="Center for Family Support",
                role="Direct Support Professional",
                status=Status.INTERVIEW,
            ),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].status == Status.INTERVIEW
    assert apps[0].company == "The Center for Family Support"
    assert apps[0].last_update == date(2026, 12, 11)


def test_a_later_applied_does_not_erase_an_interview():
    apps = merge_applications(
        [
            (
                message(id="m1", date=dt("2026-12-11")),
                classification(company="Northwind Labs", role="Nurse", status=Status.INTERVIEW),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-12-12")),
                classification(company="Northwind Labs", role="Nurse", status=Status.APPLIED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-12-13")),
                classification(company="Northwind Labs", role="Nurse", status=Status.NEEDS_ACTION),
            ),
        ]
    )
    assert len(apps) == 1
    assert apps[0].status == Status.INTERVIEW
    assert apps[0].last_update == date(2026, 12, 13)


def test_low_credit_is_reported_once_and_later_calls_do_not_hit_the_api():
    class CreditError(Exception):
        status_code = 400

        def __str__(self) -> str:
            return "Your credit balance is too low to access the Anthropic API."

    class Client:
        def __init__(self):
            self.calls = 0

        def create(self, **kwargs):
            self.calls += 1
            raise CreditError()

    client = Client()
    wrapper = type("Api", (), {"messages": client})()
    classifier = AnthropicClassifier(wrapper, "claude-sonnet-5-5")
    email = message(
        subject="Update on your application",
        body="We are still reviewing materials for the role at Northwind Labs.",
    )
    first = classifier.classify(email, RuleHints())
    second = classifier.classify(
        email,
        RuleHints(
            company="Northwind Labs",
            role="Nurse",
            body_status=Status.REJECTED,
            body_reason="Body says no.",
        ),
    )
    assert client.calls == 1
    assert first.is_application is False
    assert "credit balance" in classifier.unavailable_reason.lower()
    assert "rejected model" not in classifier.unavailable_reason.lower()
    assert second.status == Status.REJECTED
    assert second.method == "rules"
    assert isinstance(ClaudeUnavailable("x"), ClaudeUnavailable)


def test_estimate_uses_the_configured_model_price_and_rules_only_skips_claude(tmp_path):
    rate_in, rate_out = rates_for_model("claude-haiku-5-5", None, None)
    _tokens_in, _tokens_out, usd = estimate_ambiguous_spend(
        2,
        model="claude-haiku-5-5",
        input_rate=rate_in,
        output_rate=rate_out,
    )
    assert usd == price_usd(3000, 400, 0.10, 0.50)
    sonnet_in, sonnet_out = rates_for_model("claude-sonnet-5-5", None, None)
    _a, _b, sonnet = estimate_ambiguous_spend(
        2,
        model="claude-sonnet-5-5",
        input_rate=sonnet_in,
        output_rate=sonnet_out,
    )
    assert sonnet == price_usd(3000, 400, 2, 10)
    assert sonnet != usd

    clear = message(
        id="clear",
        from_addr="Jobs <jobs@northwind.example>",
        subject="Update",
        body="Your application to Northwind Labs was submitted successfully.",
    )
    vague = message(
        id="vague",
        thread_id="t-vague",
        from_addr="Jobs <jobs@harbor.example>",
        subject="Update on your application",
        body="We are still reviewing materials.",
    )
    store = Store(tmp_path / "rules.sqlite")
    store.save_message(clear)
    store.save_message(vague)
    store.save_classification(
        vague.id,
        classification(company="Harbor Law", status=Status.NEEDS_ACTION, method="llm", confidence=0.4),
        LOGIC_VERSION,
    )
    settings = Settings(
        database_path=tmp_path / "rules.sqlite",
        anthropic_model="claude-haiku-5-5",
        anthropic_api_key="",
    )
    stats = run_classify_ambiguous(settings, yes=False, rules_only=True, store=store)
    assert stats.claude_calls == 0
    assert stats.classified_rules >= 1
    saved = store.get_classification(clear.id, LOGIC_VERSION)
    assert saved is not None
    assert saved.status == Status.APPLIED
    assert saved.method == "rules"
    pending = ambiguous_messages(store, set())
    assert vague.id in {email.id for email, _label in pending}
    store.close()


def test_rules_only_does_not_rewrite_a_confident_claude_rejection(tmp_path):
    rejection = message(
        id="rej",
        from_addr="Harbor Labs <jobs@harbor.example>",
        subject="Update on your application",
        body="We received your application. We will not be moving forward.",
    )
    applied = message(
        id="app",
        thread_id="t-app",
        from_addr="Northwind Labs <jobs@northwind.example>",
        subject="Thanks",
        body="Your application to Northwind Labs was submitted successfully.",
    )
    store = Store(tmp_path / "keep.sqlite")
    store.save_message(rejection)
    store.save_message(applied)
    store.save_classification(
        rejection.id,
        classification(
            company="Harbor Labs",
            role="Nurse",
            status=Status.REJECTED,
            method="llm",
            confidence=0.8,
        ),
        LOGIC_VERSION,
    )
    settings = Settings(database_path=tmp_path / "keep.sqlite", anthropic_api_key="")
    run_classify_ambiguous(settings, yes=False, rules_only=True, store=store)
    saved = store.get_classification(rejection.id, LOGIC_VERSION)
    assert saved is not None
    assert saved.status == Status.REJECTED
    assert saved.method == "llm"
    decided = store.get_classification(applied.id, LOGIC_VERSION)
    assert decided is not None
    assert decided.status == Status.APPLIED
    store.close()


def test_rebuild_keeps_a_claude_rejection_and_a_confident_sent_application():
    rejection = message(
        id="rej",
        from_addr="Harbor Labs <jobs@harbor.example>",
        subject="Update",
        body="We received your application and will not be moving forward.",
    )
    kept = prepare_pairs(
        [
            (
                rejection,
                classification(
                    company="Harbor Labs",
                    role="Nurse",
                    status=Status.REJECTED,
                    method="llm",
                    confidence=0.7,
                ),
            )
        ],
        set(),
    )
    assert len(kept) == 1
    assert kept[0][1].status == Status.REJECTED

    sent = message(
        id="sent",
        thread_id="t-sent",
        from_addr="Alex Example <alex@example.com>",
        to_addr="Northwind Dental <jobs@northwinddental.example>",
        subject="Hygienist application — Alex Example",
        body="I previously worked at a coffee shop. Please consider my application.",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [
            (
                sent,
                classification(
                    company="Northwind Dental",
                    role="Hygienist",
                    status=Status.APPLIED,
                    method="llm",
                    is_application=True,
                ),
            )
        ],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert len(pairs) == 1
    assert pairs[0][1].company == "Northwind Dental"
    assert pairs[0][1].status == Status.APPLIED


def test_city_employers_and_mercury_roles_stay_separate():
    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Metropolitan Transportation Authority", role="Operator"),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-10-02")),
                classification(company="MTA", role="Conductor", status=Status.REJECTED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-03")),
                classification(company="Metropolitan Transportation Authority", role="Station Agent"),
            ),
            (
                message(id="m4", thread_id="t4", date=dt("2026-10-04")),
                classification(company="City of New York", role="Clerk"),
            ),
            (
                message(id="m5", thread_id="t5", date=dt("2026-10-05")),
                classification(company="Mercury", role="Support Specialist"),
            ),
            (
                message(id="m6", thread_id="t6", date=dt("2026-10-06")),
                classification(company="Mercury", role="Account Manager", status=Status.REJECTED),
            ),
        ]
    )
    companies = {(app.company, app.role) for app in apps}
    assert ("Nyc", "") not in companies
    assert ("NYC", "") not in companies
    mta_roles = {app.role for app in apps if "Transportation" in app.company or app.company == "MTA"}
    assert mta_roles == {"Operator", "Conductor", "Station Agent"}
    assert any(app.company == "City of New York" and app.role == "Clerk" for app in apps)
    mercury_roles = {app.role for app in apps if app.company == "Mercury"}
    assert mercury_roles == {"Support Specialist", "Account Manager"}


def test_rules_company_fill_keeps_the_claude_role_and_quotes_are_stripped():
    first = message(
        id="city-1",
        thread_id="t-city-1",
        from_addr="City of New York <notifications@cityofnewyork.example>",
        subject="Application update",
        body="Your application to City of New York was submitted successfully.",
    )
    second = message(
        id="city-2",
        thread_id="t-city-2",
        from_addr="City of New York <notifications@cityofnewyork.example>",
        subject="Application update",
        body="Your application to City of New York was submitted successfully.",
    )
    pairs = prepare_pairs(
        [
            (
                first,
                classification(
                    company=None,
                    role="Computer Associate",
                    status=Status.APPLIED,
                    method="llm",
                    confidence=0.8,
                ),
            ),
            (
                second,
                classification(
                    company=None,
                    role="Receptionist / Secretary (Office-Wide)",
                    status=Status.APPLIED,
                    method="llm",
                    confidence=0.8,
                ),
            ),
        ],
        set(),
    )
    apps = merge_applications(pairs)
    assert {app.role for app in apps} == {
        "Computer Associate",
        "Receptionist / Secretary (Office-Wide)",
    }
    assert {app.company for app in apps} == {"City of New York"}

    quoted = message(
        id="home",
        thread_id="t-home",
        from_addr="Clinic <jobs@clinic.example>",
        subject="Application update",
        body="Your application was submitted successfully.",
    )
    kept = prepare_pairs(
        [(quoted, classification(company="'@Home Therapy", role="Aide", method="llm"))],
        set(),
    )
    assert kept[0][1].company == "@Home Therapy"
    assert sanitize_company('"@Home Therapy"') == "@Home Therapy"


def test_bare_sent_recipient_does_not_crash_and_city_employer_is_kept():
    from job_tracker.rules import route_email

    sent = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="jobs@northwind.example",
        subject="Nurse application — Alex Example",
        body="Please consider my application.",
        label_ids=["SENT"],
    )
    decision = route_email(sent, "alex@example.com")
    assert decision.action in {"rules", "llm", "skip"}

    city = message(
        from_addr="City of New York <notifications@cityofnewyork.example>",
        subject="Application update",
        body="Your application to City of New York was received.",
    )
    company, source = resolve_company_and_source(city, "City of New York", "Email")
    assert company == "City of New York"
    assert source == "Email"
    pairs = prepare_pairs(
        [(city, classification(company="City of New York", role="Clerk", method="llm"))],
        set(),
    )
    assert len(pairs) == 1
    assert pairs[0][1].company == "City of New York"

    assert sanitize_company("@Home Therapy") == "@Home Therapy"
    assert sanitize_company("noreply@northwind.example") is None
    kept, _source = resolve_company_and_source(
        message(from_addr="Clinic <jobs@clinic.example>", subject="Hello", body="Thanks."),
        "@Home Therapy",
        "Email",
    )
    assert kept == "@Home Therapy"


def test_person_names_and_junk_companies_are_not_employers():
    person = message(
        from_addr="Alex Example <alex@example.com>",
        to_addr="Riley Quinn <riley@northwind.example>",
        subject="Hello",
        body="Checking in.",
        label_ids=["SENT"],
    )
    pairs = prepare_pairs(
        [(person, classification(company="Riley Quinn", role=None, method="fallback", confidence=0.2))],
        set(),
        owner_email="alex@example.com",
        user_name="Alex Example",
    )
    assert pairs == []

    for junk in (
        "Paces has been received",
        "Color, feel free to explore the links below",
        "Questionnaire Alert",
        "THE",
        "noreply@northwind.example",
        "Monster.com",
        "DirectDental Jobs",
        "Candidate Experience site",
    ):
        assert sanitize_company(junk) is None
    assert sanitize_company("People at Northwind Labs") == "Northwind Labs"
    assert sanitize_company("Northwind Hiring Team") == "Northwind"
    assert sanitize_company("'*Northwind Team*'") == "Northwind"

    onboard = message(
        from_addr="Board <news@example.com>",
        subject="Root Instance — here's what's next",
        body="Here's what's next for your profile.",
    )
    assert is_excluded(onboard)
    assert sanitize_company("'@Home Therapy") == "@Home Therapy"


def test_rules_only_labels_clear_mail_when_the_employer_is_not_in_the_body():
    from job_tracker.rules import decide_without_model, detect_body_status

    interview = message(
        from_addr="Recruiting <noreply@careers.northwindlabs.example>",
        subject="Northwind Labs Interview Confirmation",
        body="Please join the scheduled call on Tuesday.",
    )
    decided = decide_without_model(interview)
    assert decided.action == "rules"
    assert decided.classification is not None
    assert decided.classification.status == Status.INTERVIEW
    assert decided.classification.company == "Northwind Labs"

    video = decide_without_model(
        message(
            from_addr="Talent <talent@harborhealth.example>",
            subject="Video interview invitation",
            body="We would like to invite you to a video interview for the aide role.",
        )
    )
    assert video.classification is not None
    assert video.classification.status == Status.INTERVIEW
    assert video.classification.company not in {None, "Video", "iCIMS", "Dayforce", "Talent"}

    reminder = decide_without_model(
        message(
            from_addr="Harbor Health <jobs@harborhealth.example>",
            subject="Interview reminder",
            body="This is a reminder about your upcoming interview on Thursday.",
        )
    )
    assert reminder.classification is not None
    assert reminder.classification.status == Status.INTERVIEW
    assert reminder.classification.company == "Harbor Health"

    bank = decide_without_model(
        message(
            from_addr="Northwind Bank <careers@northwindbank.example>",
            subject="Thank you for applying",
            body="Thank you for applying. We received your application.",
        )
    )
    assert bank.classification is not None
    assert bank.classification.company == "Northwind Bank"
    assert bank.classification.status == Status.APPLIED

    rejected = decide_without_model(
        message(
            from_addr="Careers <careers@northwindbank.example>",
            subject="Update on your application",
            body="We regret to inform you that we will not be moving forward.",
        )
    )
    assert rejected.classification is not None
    assert rejected.classification.status == Status.REJECTED
    assert rejected.classification.company not in {None, "Careers", "iCIMS"}

    icims = decide_without_model(
        message(
            from_addr="Northwind Bank <donotreply@talent.icims.com>",
            subject="Application received",
            body="Thank you for applying. We received your application.",
        )
    )
    assert icims.classification is not None
    assert icims.classification.company == "Northwind Bank"

    dayforce = decide_without_model(
        message(
            from_addr="Dayforce <noreply@dayforcehcm.com>",
            subject="Application confirmation",
            body="Thank you for applying to Harbor Health. Your application has been received.",
        )
    )
    assert dayforce.classification is not None
    assert dayforce.classification.company == "Harbor Health"
    assert dayforce.classification.company != "Dayforce"

    signature = decide_without_model(
        message(
            from_addr="Pat Lee <pat@harborhealth.example>",
            subject="Update on your application",
            body="We will not be moving forward.\n\nSincerely,\nPat Lee\nHarbor Health System\n",
        )
    )
    assert signature.classification is not None
    assert signature.classification.company == "Harbor Health System"
    assert signature.classification.company != "Pat Lee"

    footer = (
        "Thank you for applying. We received your application. "
        "Please reply to this email if you have questions."
    )
    assert detect_body_status(footer)[0] == Status.APPLIED
    unsub = "We received your application. Please reply to unsubscribe."
    assert detect_body_status(unsub)[0] == Status.APPLIED
    assert detect_body_status("Please reply with your availability for a call.")[0] == Status.NEEDS_ACTION

    bare_ats = decide_without_model(
        message(
            from_addr="iCIMS <donotreply@icims.com>",
            subject="Thank you for applying",
            body="Thank you for applying. We have received your application.",
        )
    )
    assert bare_ats.classification is None or bare_ats.classification.company not in {
        "iCIMS",
        "Dayforce",
        "Workday",
        "Greenhouse",
    }


def test_rebuild_drops_junk_and_old_suggestion_labels_but_keeps_real_employers():
    address = "100 Example Parkway Dr S, Hanover MD 21076 |"
    assert sanitize_company(address) is None
    assert sanitize_company("work") is None
    assert sanitize_company("Haystackapp") is None
    assert sanitize_company("Teamworkonline") is None
    assert sanitize_company("iHireBanking Partners") is None
    assert sanitize_company("@Home Therapy") == "@Home Therapy"
    assert sanitize_company("Heartshare") == "Heartshare"

    indeed = message(
        id="indeed-suggest",
        from_addr="Indeed <noreply@indeed.com>",
        subject="A role you might like",
        body="This role could be a great match.",
    )
    zip_row = message(
        id="zip-suggest",
        thread_id="t-zip",
        from_addr="ZipRecruiter <no-reply@ziprecruiter.com>",
        subject="An opening for you!",
        body="We found an opening for you. Jobs recommended for you.",
    )
    haystack = message(
        id="hay",
        thread_id="t-hay",
        from_addr="Haystack <hello@haystackapp.com>",
        subject="Roles",
        body="Haystack found roles for you.",
    )
    linkedin = message(
        id="li",
        thread_id="t-li",
        from_addr="LinkedIn <news@linkedin.com>",
        subject="Your posts",
        body="See what's happening. Your posts got 12 views.",
    )
    real = message(
        id="real",
        thread_id="t-real",
        from_addr="Heartshare <jobs@heartshare.example>",
        subject="Next step",
        body="Please complete the assessment for your application.",
    )
    old = classification(
        company="Indeed",
        role="Nurse",
        status=Status.APPLIED,
        method="llm",
        is_application=None,
    )
    kept = prepare_pairs(
        [
            (indeed, old),
            (zip_row, old),
            (haystack, classification(company="Haystackapp", method="llm", is_application=None)),
            (linkedin, classification(company="work", method="llm", is_application=None)),
            (
                real,
                classification(
                    company="Heartshare",
                    role="Aide",
                    status=Status.NEEDS_ACTION,
                    method="llm",
                    is_application=None,
                ),
            ),
        ],
        set(DEFAULT_DENY_DOMAINS),
    )
    companies = {result.company for _email, result in kept}
    assert "Heartshare" in companies
    assert "Indeed" not in companies
    assert "Unknown (Indeed)" not in companies
    assert "Haystackapp" not in companies
    assert "work" not in companies
    assert "ZipRecruiter" not in companies


def test_rules_only_does_not_overwrite_a_claude_interview(tmp_path):
    interview = message(
        id="iv",
        from_addr="Harbor Health <jobs@harborhealth.example>",
        subject="Interview confirmation",
        body="Your interview is scheduled for Tuesday.",
    )
    store = Store(tmp_path / "keep-interview.sqlite")
    store.save_message(interview)
    store.save_classification(
        interview.id,
        classification(
            company="Harbor Health",
            role="Aide",
            status=Status.INTERVIEW,
            method="llm",
            confidence=0.8,
        ),
        LOGIC_VERSION,
    )
    settings = Settings(database_path=tmp_path / "keep-interview.sqlite", anthropic_api_key="")
    run_classify_ambiguous(settings, yes=False, rules_only=True, store=store)
    saved = store.get_classification(interview.id, LOGIC_VERSION)
    assert saved is not None
    assert saved.status == Status.INTERVIEW
    assert saved.method == "llm"
    store.close()


def test_board_confirmations_stay_and_board_promos_are_excluded():
    confirm = message(
        from_addr="Teamwork Online <jobs@teamworkonline.com>",
        subject="Application received",
        body="Thank you for applying. We received your application for Coordinator at Northwind Sports.",
    )
    ihire = message(
        from_addr="iHire <noreply@ihirehealthcare.example>",
        subject="Thank you for applying",
        body="Thank you for applying to Harbor Health. We received your application.",
    )
    # Real confirmations from board/ATS hosts are applications.
    teamwork_host = message(
        from_addr="Northwind Sports <jobs@teamworkonline.com>",
        subject="Thank you for applying",
        body="Thank you for applying. We received your application.",
    )
    ihire_host = message(
        from_addr="Harbor Health <noreply@ihire.com>",
        subject="Application received",
        body="Thank you for applying to Harbor Health. We received your application.",
    )
    welcome = message(
        from_addr="Teamwork Online <news@teamworkonline.com>",
        subject="Welcome to Teamwork Online",
        body="Welcome to Teamwork Online. Career fair this Friday.",
    )
    degree = message(
        from_addr="iHire <news@ihire.com>",
        subject="Earn your degree",
        body="Earn your degree with this program.",
    )
    assert pre_claude_skip(teamwork_host, set(DEFAULT_DENY_DOMAINS)) == ""
    assert pre_claude_skip(ihire_host, set(DEFAULT_DENY_DOMAINS)) == ""
    assert not is_excluded(teamwork_host)
    assert not is_excluded(ihire_host)
    kept = prepare_pairs(
        [
            (
                teamwork_host,
                classification(company="Northwind Sports", status=Status.APPLIED, method="rules"),
            ),
            (ihire_host, classification(company="Harbor Health", status=Status.APPLIED, method="rules")),
        ],
        set(DEFAULT_DENY_DOMAINS),
    )
    assert {result.company for _email, result in kept} == {"Northwind Sports", "Harbor Health"}
    assert is_excluded(welcome) or pre_claude_skip(welcome, set(DEFAULT_DENY_DOMAINS))
    assert is_excluded(degree) or pre_claude_skip(degree, set(DEFAULT_DENY_DOMAINS))
    assert confirm.body
    assert ihire.body


def test_company_extraction_rejects_copyright_subjects_and_fragments():
    from job_tracker.rules import decide_without_model, fill_company

    assert sanitize_company("(c)2026 Northwind Labs, Inc. All rights reserved.") == "Northwind Labs, Inc."
    assert sanitize_company("© 2026 Northwind Labs, Inc. All rights reserved.") == "Northwind Labs, Inc."
    assert sanitize_company("Further Action May Be Required For Your Job") is None
    assert sanitize_company("Reminder: Your Harbor Health video") == "Harbor Health"
    assert sanitize_company("Your Harbor Health video") == "Harbor Health"
    assert sanitize_company("our Technical Support Analyst (Thu") is None

    reminder = message(
        id="rem",
        thread_id="t-job",
        from_addr="Harbor Health <jobs@harborhealth.example>",
        subject="Further Action May Be Required For Your Job",
        body="Please complete the assessment for your application.",
    )
    decided = decide_without_model(reminder)
    assert decided.classification is not None
    assert decided.classification.company == "Harbor Health"
    assert decided.classification.status == Status.NEEDS_ACTION
    assert fill_company(reminder, "Further Action May Be Required For Your Job") == "Harbor Health"

    invite = decide_without_model(
        message(
            from_addr="Harbor Health <jobs@harborhealth.example>",
            subject="Your Harbor Health video interview",
            body="Please join your video interview on Tuesday.",
        )
    )
    reminder_video = decide_without_model(
        message(
            id="rem-video",
            thread_id="t-video",
            from_addr="Harbor Health <jobs@harborhealth.example>",
            subject="Reminder: Your Harbor Health video",
            body="This is a reminder about your video interview.",
        )
    )
    assert invite.classification is not None
    assert reminder_video.classification is not None
    assert invite.classification.company == "Harbor Health"
    assert reminder_video.classification.company == "Harbor Health"


def test_invisible_characters_are_stripped_and_breezy_mail_is_a_platform():
    assert sanitize_company("Northwind\u200b Labs") == "Northwind Labs"
    assert sanitize_company("Harbor\ufeff Health") == "Harbor Health"
    assert sanitize_company("Breezy Mail") is None
    company, source = resolve_company_and_source(
        message(
            from_addr="Breezy Mail <jobs@breezy.hr>",
            subject="Your application",
            body="Your application to Oakwood Dental Arts was received.",
        ),
        "Breezy Mail",
        "Email",
    )
    assert company == "Oakwood Dental Arts"
    assert source == "Breezy HR"


def test_domain_abbreviations_and_person_at_org_do_not_become_companies():
    from job_tracker.rules import fill_company

    assert sanitize_company("Alex at Acme") == "Acme"
    person = fill_company(
        message(
            from_addr="Alex at Acme <alex@acme.example>",
            subject="Update",
            body="We received your application.",
        )
    )
    assert person == "Acme"
    full = fill_company(
        message(
            from_addr="Careers <jobs@cfsny.example>",
            subject="Update",
            body="Your application to The Center for Family Support was received.",
        ),
        "Cfsny",
    )
    assert full == "The Center for Family Support"
    kept = prepare_pairs(
        [
            (
                message(
                    from_addr="Careers <jobs@cfsny.example>",
                    subject="Update",
                    body="Your application to The Center for Family Support was received.",
                ),
                classification(company="Cfsny", role="Aide", method="llm"),
            )
        ],
        set(),
    )
    assert kept[0][1].company == "The Center for Family Support"


def test_rules_only_does_not_flip_denylist_skips_into_applications(tmp_path):
    retail = message(
        id="retail",
        from_addr="Deals <news@target.com>",
        subject="Your account",
        body="Please complete your profile. Action required to verify your account.",
    )
    store = Store(tmp_path / "deny.sqlite")
    store.save_message(retail)
    store.save_classification(
        retail.id,
        classification(
            company=None,
            role=None,
            status=Status.APPLIED,
            reason="denylist",
            method="rules",
            is_application=False,
        ),
        LOGIC_VERSION,
    )
    settings = Settings(database_path=tmp_path / "deny.sqlite", anthropic_api_key="")
    run_classify_ambiguous(settings, yes=False, rules_only=True, store=store)
    saved = store.get_classification(retail.id, LOGIC_VERSION)
    assert saved is not None
    assert saved.is_application is False
    assert saved.reason == "denylist"
    kept = prepare_pairs([(retail, saved)], set(DEFAULT_DENY_DOMAINS))
    assert kept == []
    store.close()


def test_indeed_match_invitations_with_old_needs_action_labels_are_dropped():
    invite = message(
        id="indeed-invite",
        from_addr="Indeed <noreply@indeed.com>",
        subject="Invitation to apply",
        body="You're invited to apply. Let the employer know you are interested.",
    )
    match = message(
        id="indeed-match",
        thread_id="t-match",
        from_addr="Indeed <noreply@match.indeed.com>",
        subject="A role for you",
        body="This role could be a great match. Let Northwind Labs know you are interested.",
    )
    old = classification(
        company="Northwind Labs",
        role="Nurse",
        status=Status.NEEDS_ACTION,
        method="llm",
        is_application=None,
    )
    kept = prepare_pairs([(invite, old), (match, old)], set(DEFAULT_DENY_DOMAINS))
    assert kept == []
    real = message(
        id="indeed-real",
        thread_id="t-real-indeed",
        from_addr="Indeed <noreply@indeed.com>",
        subject="Indeed Application: Nurse",
        body="Company: Harborline Systems\nYour application was sent.",
    )
    kept_real = prepare_pairs(
        [(real, classification(company="Harborline Systems", role="Nurse", method="llm"))],
        set(DEFAULT_DENY_DOMAINS),
    )
    assert len(kept_real) == 1
    assert kept_real[0][1].company == "Harborline Systems"


def test_gem_ats_rejections_keep_the_employer_not_the_platform():
    from job_tracker.rules import decide_without_model, fill_company

    interest = message(
        id="gem-1",
        thread_id="t-gem-1",
        from_addr="Gem <noreply@appreview.gem.com>",
        subject="Update on your application",
        body=(
            "Thank you for your interest in Northwind Labs and giving us the opportunity "
            "to review your application. We will not be moving forward."
        ),
    )
    bang = message(
        id="gem-2",
        thread_id="t-gem-2",
        from_addr="Gem <noreply@gem.com>",
        subject="Update on your application",
        body=(
            "Thank you for your interest in Harbor Health! We are writing to let you know "
            "we have decided to pursue other candidates."
        ),
    )
    taking = message(
        id="gem-3",
        thread_id="t-gem-3",
        from_addr="Gem <noreply@appreview.gem.com>",
        subject="Update on your application",
        body=(
            "Thank you for your interest in Cedar Dental for giving us the chance to review "
            "your materials, we will not be moving forward."
        ),
    )
    for email, company in (
        (interest, "Northwind Labs"),
        (bang, "Harbor Health"),
        (taking, "Cedar Dental"),
    ):
        decided = decide_without_model(email)
        assert decided.classification is not None
        assert decided.classification.status == Status.REJECTED
        assert decided.classification.company == company
        assert decided.classification.company != "Gem"
        assert fill_company(email) == company
        resolved, source = resolve_company_and_source(email, decided.classification.company, "Email")
        assert resolved == company
        assert source == "Gem"
        kept = prepare_pairs(
            [(email, classification(company=company, status=Status.REJECTED, method="rules"))],
            set(),
        )
        assert kept[0][1].company == company

    assert sanitize_company("Northwind Labs, Inc.") == "Northwind Labs, Inc."
    assert sanitize_company("Harbor S.A.") == "Harbor S.A."
    assert sanitize_company("Kindling P.C.") == "Kindling P.C."
    assert sanitize_company("Gem") is None
