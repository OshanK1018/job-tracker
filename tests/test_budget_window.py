"""Budget stops must not orphan mail or invent sheet statuses."""

from datetime import date, timedelta

from job_tracker.budget import SpendLedger
from job_tracker.classifier import AnthropicClassifier, request_sampling
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION, SHEET_HEADERS
from job_tracker.followups import _usable_address, select_followups
from job_tracker.mail import split_address
from job_tracker.models import Status
from job_tracker.pipeline import (
    ambiguous_messages,
    partition_cached,
    run_classify_ambiguous,
    run_daily,
    run_rebuild,
    run_sync,
)
from job_tracker.quality import (
    DEFAULT_DENY_DOMAINS,
    is_non_job,
    is_relay_domain,
    pre_claude_skip,
    resolve_company_and_source,
    sanitize_company,
    sanitize_role,
)
from job_tracker.store import Store
from job_tracker.tracker import merge_applications

from helpers import classification, dt, message

TODAY = date(2026, 12, 16)


class _Boom:
    class messages:
        @staticmethod
        def create(**kwargs):
            raise AssertionError("Claude was called")


class _Sheets:
    def __init__(self, rows):
        self.rows = rows
        self.tabs = {}

    def ensure_tab(self):
        return None

    def read_rows(self):
        return self.rows

    def write_rows(self, rows):
        self.rows = rows

    def write_tab(self, title, rows):
        self.tabs[title] = rows


class _Gmail:
    def __init__(self):
        self.queries = []
        self.drafts = []

    def search(self, query):
        self.queries.append(query)
        return []

    def create_draft(self, *, to, subject, body, thread_id="", message_id=""):
        self.drafts.append({"to": to})
        return "draft-1"


def _settings(tmp_path, **kwargs):
    base = dict(
        sheet_id="sheet",
        database_path=tmp_path / "db.sqlite",
        anthropic_model="claude-sonnet-5-5",
        anthropic_max_usd_per_run=0,
        followup_quiet_days=10,
        owner_email="alex@example.com",
    )
    base.update(kwargs)
    return Settings(**base)


def test_budget_stop_keeps_last_sync_and_retries_unlabeled(tmp_path):
    email = message(
        id="orphan",
        subject="Update on your application",
        body="We are still reviewing candidates for the role.",
        from_addr="Jobs <jobs@northwind.example>",
        date=dt("2026-12-01"),
    )
    store = Store(tmp_path / "db.sqlite")
    store.save_message(email)
    store.set_meta("last_sync", (TODAY - timedelta(days=5)).isoformat())
    gmail = _Gmail()
    sheets = _Sheets([list(SHEET_HEADERS)])
    settings = _settings(tmp_path)
    ledger = SpendLedger(store, settings, command="sync", today=TODAY)
    llm = AnthropicClassifier(_Boom(), settings.anthropic_model, budget=ledger)
    stats = run_sync(settings, today=TODAY, gmail=gmail, sheets=sheets, llm=llm, store=store)
    assert stats.budget_stopped is True
    assert store.get_meta("last_sync") == (TODAY - timedelta(days=5)).isoformat()
    assert store.get_classification(email.id, LOGIC_VERSION) is None
    assert all(row[0] != "Northwind" for row in sheets.rows)

    class _Answer:
        class messages:
            @staticmethod
            def create(**kwargs):
                return type(
                    "Resp",
                    (),
                    {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "record_classification",
                                "input": {
                                    "company": "Northwind Labs",
                                    "role": "Nurse",
                                    "status": "applied",
                                    "confidence": 0.8,
                                    "reason": "reviewing",
                                    "is_application": True,
                                },
                            }
                        ],
                        "usage": type("U", (), {"input_tokens": 10, "output_tokens": 5})(),
                    },
                )()

    open_settings = _settings(tmp_path, anthropic_max_usd_per_run=1)
    again = run_sync(
        open_settings,
        today=TODAY,
        gmail=_Gmail(),
        sheets=_Sheets([list(SHEET_HEADERS)]),
        llm=AnthropicClassifier(_Answer(), "claude-sonnet-5-5"),
        store=store,
    )
    assert again.budget_stopped is False
    assert store.get_classification(email.id, LOGIC_VERSION) is not None
    assert store.get_meta("last_sync") == TODAY.isoformat()
    store.close()


def test_classify_ambiguous_includes_unlabeled_and_estimate_is_free(tmp_path):
    email = message(
        id="need-model",
        subject="Update on your application",
        body="Please review the attached materials for the role.",
        from_addr="Jobs <jobs@northwind.example>",
    )
    retail = message(
        id="course",
        thread_id="t-course",
        from_addr="Educative <news@educative.io>",
        subject="New course",
        body="Unsubscribe from these lessons.",
    )
    store = Store(tmp_path / "amb.sqlite")
    store.save_message(email)
    store.save_message(retail)
    pending = ambiguous_messages(store, set(DEFAULT_DENY_DOMAINS))
    assert [item[0].id for item in pending] == ["need-model"]
    stats = run_classify_ambiguous(_settings(tmp_path, anthropic_api_key=""), yes=False, store=store)
    assert stats.claude_calls == 0
    store.close()


def test_denylist_runs_before_claude_and_keeps_ats_and_gmail(tmp_path):
    assert "gmail.com" not in DEFAULT_DENY_DOMAINS
    promo = message(from_addr="News <a@jobalert.indeed.com>", subject="Jobs you may like", body="Unsubscribe")
    course = message(from_addr="Owl <a@scholarshipowl.com>", subject="Aid", body="Apply today")
    ats = message(
        from_addr="Greenhouse <no-reply@greenhouse.io>",
        subject="Thank you for applying",
        body="We received your application.",
    )
    gmail = message(from_addr="Sam <sam@gmail.com>", subject="Hello", body="Resume attached.")
    deny = set(DEFAULT_DENY_DOMAINS)
    assert pre_claude_skip(promo, deny) == "denylist"
    assert pre_claude_skip(course, deny) == "denylist"
    assert pre_claude_skip(ats, deny) == ""
    assert pre_claude_skip(gmail, deny) == ""


def test_model_price_table_and_haiku_thinking(tmp_path):
    assert request_sampling("claude-haiku-5-5")["thinking"] == {"type": "adaptive"}
    assert request_sampling("claude-sonnet-5-5")["thinking"] == {"type": "between_tools"}
    haiku = Settings(anthropic_model="claude-haiku-5-5", database_path=tmp_path / "p.sqlite")
    store = Store(tmp_path / "p.sqlite")
    ledger = SpendLedger(store, haiku, command="sync", today=TODAY)
    assert ledger.input_rate == 0.10
    assert ledger.output_rate == 0.50
    override = Settings(
        anthropic_model="claude-haiku-5-5",
        anthropic_input_usd_per_mtok=3,
        database_path=tmp_path / "p.sqlite",
    )
    forced = SpendLedger(store, override, command="sync", today=TODAY)
    assert forced.input_rate == 3
    store.close()


def test_company_and_role_cleanup_and_unknown_board_fold():
    assert sanitize_company("Columbia Bank using ADP services") == "Columbia Bank"
    assert sanitize_company("Hiring Team") is None
    assert sanitize_company("this time") is None
    assert sanitize_company("Cambium Learning Workday") == "Cambium Learning"
    assert sanitize_company("HRIS Flagstar") == "Flagstar"
    assert sanitize_company("Canonical and our products") == "Canonical"
    assert sanitize_company("affirm.com Recruiting") == "affirm"
    assert sanitize_company("Constructive Dialogue Institute and") == "Constructive Dialogue Institute"
    assert sanitize_company("Wilson, Michelle") is None
    from job_tracker.quality import resolve_company_and_source

    person, _source = resolve_company_and_source(
        message(from_addr="Alissa Nial <alissa.nial@northwind.example>"),
        "Alissa Nial",
        "Email",
    )
    assert person == "Northwind"
    assert sanitize_role("position ofTechnician") == "Technician"
    assert sanitize_role("position of Logistics Coordinator") == "Logistics Coordinator"
    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Northwind Labs", role="Nurse", status=Status.APPLIED),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-10-02")),
                classification(company="Unknown (Indeed)", role="Nurse", status=Status.REJECTED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-03")),
                classification(company="MTA Headquarters", role=""),
            ),
            (
                message(id="m4", thread_id="t4", date=dt("2026-10-04")),
                classification(company="MTA", role="Operator", status=Status.APPLIED),
            ),
        ]
    )
    by_company = {app.company: app for app in apps}
    assert "Unknown (Indeed)" not in by_company
    assert by_company["Northwind Labs"].status == Status.REJECTED
    assert by_company["Metropolitan Transportation Authority"].role == "Operator"
    assert len([app for app in apps if app.company == "Metropolitan Transportation Authority"]) == 1


def test_notification_address_is_not_a_followup_recipient():
    assert (
        _usable_address(
            "alerts@notification.capitalone.com",
            "",
            split_address,
            is_relay_domain,
        )
        == ""
    )


def test_daily_skips_drafts_when_the_budget_stops(tmp_path):
    email = message(
        id="need",
        subject="Update on your application",
        body="We are still reviewing candidates for the role.",
        from_addr="Jobs <jobs@northwind.example>",
    )
    from job_tracker.models import Application
    from job_tracker.sheets import application_to_row

    tracked = Application(
        company="Cedar Labs",
        role="Web Developer",
        status=Status.APPLIED,
        date_applied=date(2026, 11, 1),
        last_update=date(2026, 11, 1),
        gmail_link="https://mail.google.com/mail/u/0/#all/t9",
        thread_id="t9",
        key="cedar labs||web developer",
    )
    store = Store(tmp_path / "daily.sqlite")
    store.save_message(email)
    store.save_contact(tracked.key, "jobs@cedar.example")
    gmail = _Gmail()
    sheets = _Sheets([list(SHEET_HEADERS), application_to_row(tracked, TODAY)])
    settings = _settings(tmp_path)
    ledger = SpendLedger(store, settings, command="sync", today=TODAY)
    stats, results = run_daily(
        settings,
        today=TODAY,
        gmail=gmail,
        sheets=sheets,
        llm=AnthropicClassifier(_Boom(), "claude-sonnet-5-5", budget=ledger),
        store=store,
    )
    assert stats.budget_stopped is True
    assert results == []
    assert gmail.drafts == []
    store.close()


def test_hiring_senders_reach_claude_and_indeed_alerts_still_drop():
    deny = set(DEFAULT_DENY_DOMAINS)
    amazon = message(
        from_addr="Amazon Jobs <no-reply@mail.amazon.jobs>",
        subject="Complete your assessment",
        body="Your application received. You are a candidate for the interview.",
    )
    modern = message(
        from_addr="Modern Hire <news@mail.modernhire.com>",
        subject="Interview invitation",
        body="Please join us for an interview.",
    )
    hirevue = message(
        from_addr="HireVue <email@e.hirevue.com>",
        subject="Assessment ready",
        body="Your assessment is ready.",
    )
    for hiring in (amazon, modern, hirevue):
        assert pre_claude_skip(hiring, deny) == ""
        assert is_non_job(hiring, classification(), deny) == ""
    salesforce_job = message(
        from_addr="Jobs <email@sfcustomeremail.com>",
        subject="Application received",
        body="Thank you for your application.",
    )
    salesforce_ad = message(
        from_addr="Salesforce <email@sfcustomeremail.com>",
        subject="Your weekly briefing",
        body="Read the latest product news. Unsubscribe.",
    )
    assert pre_claude_skip(salesforce_job, deny) == ""
    assert pre_claude_skip(salesforce_ad, deny) == "promo_sender"

    invitation = message(
        from_addr="Indeed <jobs@match.indeed.com>",
        subject="You have been invited",
        body="Invitation to apply. We would like to interview you.",
    )
    alert = message(
        from_addr="Indeed <jobs@match.indeed.com>",
        subject="Jobs you may like",
        body="New jobs match your search. Job alert.",
    )
    retail = message(
        from_addr="Target <deals@em.target.com>",
        subject="Shop now",
        body="Unsubscribe from these offers.",
    )
    assert pre_claude_skip(invitation, deny) == ""
    assert is_non_job(invitation, classification(), deny) == ""
    assert pre_claude_skip(alert, deny) == "denylist"
    assert pre_claude_skip(retail, set()) == "promo_sender"


def test_unknown_board_fold_is_exact_and_keeps_a_rejection():
    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(
                    company="Mercury",
                    role="Customer Support Specialist",
                    status=Status.REJECTED,
                ),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-09-15")),
                classification(company="Mercury", role="", status=Status.APPLIED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-02")),
                classification(company="NYU Langone", role="Registered Nurse", status=Status.INTERVIEW),
            ),
            (
                message(id="m4", thread_id="t4", date=dt("2026-09-20")),
                classification(company="NYU Langone", role="", status=Status.APPLIED),
            ),
            (
                message(id="m5", thread_id="t5", date=dt("2026-10-03")),
                classification(
                    company="Unknown (ZipRecruiter)",
                    role="Warehouse Associate",
                    status=Status.APPLIED,
                ),
            ),
            (
                message(id="m6", thread_id="t6", date=dt("2026-09-25")),
                classification(company="Unknown (ZipRecruiter)", role="", status=Status.APPLIED),
            ),
            (
                message(id="m7", thread_id="t7", date=dt("2026-11-01")),
                classification(
                    company="Unknown (Indeed)",
                    role="Customer Experience Specialist, Phone Support",
                    status=Status.APPLIED,
                ),
            ),
            (
                message(id="m8", thread_id="t8", date=dt("2026-11-02")),
                classification(
                    company="Unknown (Craigslist)",
                    role="Secretary / Legal Assistant",
                    status=Status.APPLIED,
                ),
            ),
            (
                message(id="m9", thread_id="t9", date=dt("2026-10-04")),
                classification(
                    company="New York Legal Staffing",
                    role="Legal Assistant",
                    status=Status.APPLIED,
                ),
            ),
            (
                message(id="m10", thread_id="t10", date=dt("2026-09-01")),
                classification(company="MTA", role="Operator", status=Status.APPLIED),
            ),
            (
                message(id="m11", thread_id="t11", date=dt("2026-09-02")),
                classification(
                    company="Metropolitan Transportation Authority",
                    role="Conductor",
                    status=Status.REJECTED,
                ),
            ),
        ]
    )
    by_role = {(app.company, app.role): app for app in apps}
    mercury = by_role[("Mercury", "Customer Support Specialist")]
    assert mercury.status == Status.REJECTED
    assert "t2" in mercury.thread_ids
    assert ("Mercury", "") not in by_role
    langone = by_role[("NYU Langone Health", "Registered Nurse")]
    assert langone.status == Status.INTERVIEW
    assert "t4" in langone.thread_ids
    zip_row = by_role[("Unknown (ZipRecruiter)", "Warehouse Associate")]
    assert "t6" in zip_row.thread_ids
    assert ("Unknown (ZipRecruiter)", "") not in by_role
    assert ("Unknown (Indeed)", "Customer Experience Specialist, Phone Support") in by_role
    assert ("Unknown (Craigslist)", "Secretary / Legal Assistant") in by_role
    assert ("New York Legal Staffing", "Legal Assistant") in by_role
    mta = [app for app in apps if app.company == "Metropolitan Transportation Authority"]
    assert {app.role for app in mta} == {"Operator", "Conductor"}
    assert len(mta) == 2


def test_a_unique_strong_board_role_folds_and_two_exact_matches_do_not():
    unique = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Northwind Labs", role="Nurse", status=Status.REJECTED),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-10-08")),
                classification(company="Unknown (Indeed)", role="Nurse II", status=Status.APPLIED),
            ),
        ]
    )
    assert len(unique) == 1
    assert unique[0].company == "Northwind Labs"
    assert unique[0].status == Status.REJECTED
    assert "t2" in unique[0].thread_ids

    seniority = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Northwind Labs", role="Nurse", status=Status.REJECTED),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-10-08")),
                classification(company="Unknown (Indeed)", role="Senior Nurse", status=Status.APPLIED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-09")),
                classification(company="Unknown (Indeed)", role="Junior Nurse", status=Status.APPLIED),
            ),
        ]
    )
    assert {(app.company, app.role) for app in seniority} == {
        ("Northwind Labs", "Nurse"),
        ("Unknown (Indeed)", "Senior Nurse"),
        ("Unknown (Indeed)", "Junior Nurse"),
    }
    assert next(app for app in seniority if app.company == "Northwind Labs").status == Status.REJECTED

    ambiguous = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Northwind Labs", role="Nurse", status=Status.APPLIED),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-02")),
                classification(company="Cedar Clinic", role="Nurse", status=Status.APPLIED),
            ),
            (
                message(id="m4", thread_id="t4", date=dt("2026-10-09")),
                classification(company="Unknown (Indeed)", role="Nurse", status=Status.REJECTED),
            ),
        ]
    )
    assert {app.company for app in ambiguous} == {"Northwind Labs", "Cedar Clinic", "Unknown (Indeed)"}
    unknown = next(app for app in ambiguous if app.company == "Unknown (Indeed)")
    assert unknown.status == Status.REJECTED


def test_ats_and_recruiting_team_names_are_not_the_employer():
    assert sanitize_company("The Aston Carter Recruitment Team") == "Aston Carter"
    assert sanitize_company("Applytojob") is None
    assert sanitize_company("Bamboohr") is None
    assert sanitize_company("BambooHR") is None
    home, source = resolve_company_and_source(
        message(
            from_addr="Home Surplus <noreply@bamboohr.com>",
            subject="Your application to Home Surplus",
            body="We received your application.",
        ),
        "Bamboohr",
        "Email",
    )
    assert home == "Home Surplus"
    assert source == "BambooHR"
    unknown, source = resolve_company_and_source(
        message(
            from_addr="JazzHR <noreply@applytojob.com>",
            subject="Thanks for applying",
            body="We received your application.",
        ),
        "Applytojob",
        "Email",
    )
    assert unknown == "Unknown"
    assert source == "JazzHR"
    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Aston Carter", role="Recruiter", status=Status.APPLIED),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-10-02")),
                classification(
                    company="The Aston Carter Recruitment Team",
                    role="Recruiter",
                    status=Status.REJECTED,
                ),
            ),
        ]
    )
    assert len(apps) == 1
    assert apps[0].company == "Aston Carter"
    assert apps[0].status == Status.REJECTED


def test_rule_skip_is_not_downloaded_again_when_bodies_are_omitted(tmp_path):
    noise = message(
        id="noise",
        thread_id="t-noise",
        from_addr="ZipRecruiter <alerts@ziprecruiter.com>",
        subject="Jobs you might like",
        body="Recommended job for you.",
    )

    class _ListGmail:
        def __init__(self):
            self.fetched: list[str] = []

        def list_message_refs(self, query):
            return [{"id": noise.id, "threadId": noise.thread_id}]

        def get_messages(self, message_ids, on_message=None):
            found = []
            for message_id in message_ids:
                self.fetched.append(message_id)
                if on_message is not None:
                    on_message(noise)
                found.append(noise)
            return found

    store = Store(tmp_path / "skip.sqlite", store_bodies=False)
    gmail = _ListGmail()
    sheets = _Sheets([list(SHEET_HEADERS)])
    settings = _settings(tmp_path)
    from helpers import StubLLM

    run_sync(settings, today=TODAY, gmail=gmail, sheets=sheets, llm=StubLLM(), store=store)
    saved = store.get_classification(noise.id, LOGIC_VERSION)
    assert saved is not None
    assert saved.is_application is False
    assert saved.method == "rules"
    assert store.get_message(noise.id).body == ""
    assert gmail.fetched == ["noise"]

    gmail.fetched.clear()
    run_sync(settings, today=TODAY, gmail=gmail, sheets=sheets, llm=StubLLM(), store=store)
    assert gmail.fetched == []
    store.close()


def test_ats_suffix_board_name_and_footer_are_not_duplicate_companies():
    assert sanitize_company("Chenega Corp @ icims") == "Chenega Corp"
    assert sanitize_company("MJHS @ icims") == "MJHS"
    assert sanitize_company("View as webpage") is None
    assert sanitize_company("View in browser") is None
    assert sanitize_company("Unsubscribe") is None
    linkedin, source = resolve_company_and_source(
        message(from_addr="LinkedIn <jobs@linkedin.com>", subject="Update", body="Hello"),
        "LinkedIn",
        "Email",
    )
    assert linkedin == "Unknown (LinkedIn)"
    assert source == "LinkedIn"
    employer, _source = resolve_company_and_source(
        message(
            from_addr="Aston Carter <jobs@astoncarter.example>",
            subject="Office Services Coordinator",
            body="Your application to Aston Carter.",
        ),
        "View as webpage",
        "Email",
    )
    assert employer == "Aston Carter"
    apps = merge_applications(
        [
            (
                message(id="m1", thread_id="t1", date=dt("2026-10-01")),
                classification(company="Chenega", role="Help Desk Technician", status=Status.REJECTED),
            ),
            (
                message(id="m2", thread_id="t2", date=dt("2026-09-02")),
                classification(
                    company="Chenega Corp @ icims",
                    role="Help Desk Technician",
                    status=Status.APPLIED,
                ),
            ),
            (
                message(id="m3", thread_id="t3", date=dt("2026-10-03")),
                classification(company="MJHS @ icims", role="Aide", status=Status.APPLIED),
            ),
            (
                message(id="m4", thread_id="t4", date=dt("2026-10-04")),
                classification(
                    company="Home Surplus",
                    role="Commercial Operations Coordinator",
                    status=Status.REJECTED,
                ),
            ),
            (
                message(id="m5", thread_id="t5", date=dt("2026-11-01")),
                classification(
                    company="Unknown",
                    role="Commercial Operations Coordinator",
                    status=Status.APPLIED,
                ),
            ),
        ]
    )
    by_role = {(app.company, app.role): app for app in apps}
    chenega = next(app for app in apps if "chenega" in app.company.lower())
    assert chenega.role == "Help Desk Technician"
    assert chenega.status == Status.REJECTED
    assert len([app for app in apps if "chenega" in app.company.lower()]) == 1
    assert by_role[("MJHS", "Aide")].company == "MJHS"
    surplus = by_role[("Home Surplus", "Commercial Operations Coordinator")]
    assert surplus.status == Status.REJECTED
    assert "t5" in surplus.thread_ids
    assert not any(app.company == "Unknown" for app in apps)


def test_skip_markers_on_sent_personal_mail_do_not_become_rows(tmp_path):
    owner = "alex@gmail.com"
    real = message(
        id="job",
        thread_id="t-job",
        from_addr="Jobs <jobs@northwind.example>",
        subject="Thank you for applying",
        body="We received your application.",
        date=dt("2026-10-01"),
    )
    sent_job = message(
        id="sent-job",
        thread_id="t-sent-job",
        from_addr=f"Alex Example <{owner}>",
        to_addr="Cedar Clinic <jobs@cedar.example>",
        subject="Nurse application — Alex Example",
        body="I am applying for Nurse at Cedar Clinic.",
        label_ids=["SENT"],
        date=dt("2026-10-02"),
    )
    person = message(
        id="sent-person",
        thread_id="t-person",
        from_addr=f"Alex Example <{owner}>",
        to_addr="Riley Quinn <riley@brightpath.example>",
        subject="Hello",
        body="Catching up.",
        label_ids=["SENT"],
        date=dt("2026-11-01"),
    )
    domain = message(
        id="sent-domain",
        thread_id="t-domain",
        from_addr=f"Alex Example <{owner}>",
        to_addr="Info <info@amberstoneconsulting.example>",
        subject="Hello",
        body="Catching up.",
        label_ids=["SENT"],
        date=dt("2026-11-01"),
    )
    craig = message(
        id="sent-craig",
        thread_id="t-craig",
        from_addr=f"Alex Example <{owner}>",
        to_addr="Reply <post@job.craigslist.org>",
        subject="Hello",
        body="Not a job.",
        label_ids=["SENT"],
        date=dt("2026-11-01"),
    )
    existing = message(
        id="existing",
        thread_id="t-existing",
        from_addr="Recruiter <jobs@consulting.example>",
        subject="Update",
        body="We received your application.",
        date=dt("2026-10-01"),
    )
    later_skip = message(
        id="sent-existing",
        thread_id="t-later",
        from_addr=f"Alex Example <{owner}>",
        to_addr="Dana Example <dana@consulting.example>",
        subject="Hello",
        body="Thanks again.",
        label_ids=["SENT"],
        date=dt("2026-12-01"),
    )
    store = Store(tmp_path / "rebuild.sqlite")
    skip = classification(
        company=None,
        role=None,
        status=Status.APPLIED,
        reason="Not a job-application email",
        method="rules",
        is_application=False,
    )
    store.save_message(real)
    store.save_classification(
        real.id,
        classification(company="Northwind Labs", role="Nurse", status=Status.APPLIED, is_application=True),
        LOGIC_VERSION,
    )
    store.save_message(sent_job)
    store.save_classification(
        sent_job.id,
        classification(company="Cedar Clinic", role="Nurse", status=Status.APPLIED, is_application=True),
        LOGIC_VERSION,
    )
    store.save_message(existing)
    store.save_classification(
        existing.id,
        classification(company="Dana Example", role="Nurse", status=Status.REJECTED, is_application=True),
        LOGIC_VERSION,
    )
    for email in (person, domain, craig, later_skip):
        store.save_message(email)
        store.save_classification(email.id, skip, LOGIC_VERSION)

    settings = _settings(tmp_path, owner_email=owner, user_name="Alex Example")
    sheets = _Sheets([list(SHEET_HEADERS)])
    stats = run_rebuild(settings, today=TODAY, sheets=sheets, store=store)
    assert stats.claude_calls == 0
    companies = [row[0] for row in sheets.rows[1:]]
    assert "Northwind Labs" in companies
    assert "Cedar Clinic" in companies
    assert "Riley Quinn" not in companies
    assert "Amberstoneconsulting" not in companies
    assert "Unknown (Craigslist)" not in companies
    dana = next(row for row in sheets.rows[1:] if row[0] == "Dana Example")
    assert dana[4] == "2026-10-01"
    assert dana[5] == "rejected"

    kept, _drops = partition_cached(store, set(), owner_email=owner, user_name="Alex Example")
    apps = merge_applications(kept)
    due = select_followups(apps, TODAY, {})
    due_companies = {app.company for app in due}
    assert "Riley Quinn" not in due_companies
    assert "Amberstoneconsulting" not in due_companies
    assert "Unknown (Craigslist)" not in due_companies
    assert all("riley@" not in app.contact_email for app in apps)
    assert all("amberstoneconsulting" not in app.contact_email for app in apps)
    store.close()
