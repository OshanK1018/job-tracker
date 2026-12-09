from job_tracker.models import Status
from job_tracker.tracker import merge_applications

from helpers import classification, dt, message


def test_latest_status_wins_and_applied_date_stays_earliest():
    items = [
        (
            message(id="m2", date=dt("2026-11-02"), thread_id="t1"),
            classification(status=Status.REJECTED, method="llm", source="Greenhouse"),
        ),
        (
            message(id="m1", date=dt("2026-10-20"), thread_id="t1"),
            classification(status=Status.APPLIED, source="LinkedIn"),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    app = apps[0]
    assert app.status == Status.REJECTED
    assert app.date_applied.isoformat() == "2026-10-20"
    assert app.last_update.isoformat() == "2026-11-02"
    assert app.source == "LinkedIn"


def test_same_company_different_roles_stay_separate():
    items = [
        (
            message(id="m1", thread_id="t1", date=dt("2026-10-20")),
            classification(role="Web Developer"),
        ),
        (
            message(id="m2", thread_id="t2", date=dt("2026-10-22")),
            classification(role="Junior QA Analyst", source="LinkedIn"),
        ),
    ]
    apps = merge_applications(items)
    assert {app.role for app in apps} == {"Web Developer", "Junior QA Analyst"}


def test_company_suffix_does_not_create_a_second_row():
    items = [
        (
            message(id="m1", date=dt("2026-10-20")),
            classification(company="Northwind Labs, Inc.", role="Web Developer"),
        ),
        (
            message(id="m2", date=dt("2026-11-01"), thread_id="t9"),
            classification(company="Northwind Labs", role="Web Developer", status=Status.INTERVIEW),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].status == Status.INTERVIEW


def test_missing_role_threads_join_the_only_role_at_that_company():
    items = [
        (
            message(id="m1", thread_id="role-thread", date=dt("2026-10-20")),
            classification(company="Northwind Labs", role="Web Developer"),
        ),
        (
            message(id="m2", thread_id="blank-a", date=dt("2026-10-21")),
            classification(company="Northwind Labs", role=None, status=Status.REJECTED),
        ),
        (
            message(id="m3", thread_id="blank-b", date=dt("2026-10-22")),
            classification(company="Northwind Labs", role="", status=Status.APPLIED),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].role == "Web Developer"
    assert apps[0].status == Status.APPLIED
    assert set(apps[0].thread_ids) == {"role-thread", "blank-a", "blank-b"}


def test_missing_role_stays_separate_when_two_roles_conflict():
    items = [
        (
            message(id="m1", thread_id="a", date=dt("2026-10-20")),
            classification(company="Northwind Labs", role="Web Developer"),
        ),
        (
            message(id="m2", thread_id="b", date=dt("2026-10-21")),
            classification(company="Northwind Labs", role="Nurse"),
        ),
        (
            message(id="m3", thread_id="c", date=dt("2026-10-22")),
            classification(company="Northwind Labs", role=None, status=Status.REJECTED),
        ),
        (
            message(id="m4", thread_id="d", date=dt("2026-10-23")),
            classification(company="Northwind Labs", role="", status=Status.APPLIED),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 3
    blanks = [app for app in apps if not app.role]
    assert len(blanks) == 1
    assert set(blanks[0].thread_ids) == {"c", "d"}


def test_missing_role_on_the_same_thread_adopts_a_role_later():
    items = [
        (
            message(id="m1", thread_id="t4", date=dt("2026-10-01")),
            classification(company="Cedar & Pine", role=None, status=Status.APPLIED, source="Greenhouse"),
        ),
        (
            message(id="m2", thread_id="t4", date=dt("2026-10-15")),
            classification(
                company="Cedar & Pine",
                role="Help Desk Technician",
                status=Status.INTERVIEW,
                source="Greenhouse",
            ),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].role == "Help Desk Technician"
    assert apps[0].status == Status.INTERVIEW
    assert apps[0].date_applied.isoformat() == "2026-10-01"
    assert apps[0].source == "Greenhouse"


def test_role_known_first_then_role_less_mail_on_the_same_thread_stays_one_row():
    items = [
        (
            message(id="m2", thread_id="t4", date=dt("2026-10-15")),
            classification(company="Cedar & Pine", role=None, status=Status.REJECTED),
        ),
        (
            message(id="m1", thread_id="t4", date=dt("2026-10-01")),
            classification(company="Cedar & Pine", role="Help Desk Technician", status=Status.APPLIED),
        ),
    ]
    apps = merge_applications(items)
    assert len(apps) == 1
    assert apps[0].role == "Help Desk Technician"
    assert apps[0].status == Status.REJECTED
    assert apps[0].date_applied.isoformat() == "2026-10-01"


def test_noreply_does_not_become_a_contact_and_a_person_does():
    items = [
        (
            message(id="m1", from_addr="ZipRecruiter <no-reply@ziprecruiter.com>"),
            classification(),
        ),
        (
            message(
                id="m2",
                thread_id="t2",
                from_addr="Riley Example <riley.example@kindling.example>",
                date=dt("2026-11-02"),
            ),
            classification(role="Junior QA Analyst", status=Status.INTERVIEW),
        ),
    ]
    apps = {app.role: app for app in merge_applications(items)}
    assert apps["Web Developer"].contact_email == ""
    assert apps["Junior QA Analyst"].contact_email == "riley.example@kindling.example"


def test_message_without_a_company_is_dropped():
    apps = merge_applications([(message(), classification(company=None, role="Web Developer"))])
    assert apps == []
