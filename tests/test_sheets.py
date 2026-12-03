from datetime import date

import pytest
from job_tracker.constants import SHEET_HEADERS
from job_tracker.errors import SheetFormatError
from job_tracker.models import Application, Status
from job_tracker.sheets import (
    application_to_row,
    combine_with_sheet,
    merge_sheet_rows,
    pad_grid,
    row_to_application,
)

TODAY = date(2026, 12, 3)


def app(**kwargs) -> Application:
    base = {
        "company": "Northwind Labs",
        "role": "Web Developer",
        "source": "LinkedIn",
        "date_applied": date(2026, 10, 20),
        "last_update": date(2026, 11, 23),
        "status": Status.APPLIED,
        "gmail_link": "https://mail.google.com/mail/u/0/#all/t1",
        "notes": "",
        "thread_id": "t1",
        "thread_ids": ["t1"],
        "key": "northwind labs||web developer",
    }
    base.update(kwargs)
    return Application(**base)


def test_upsert_updates_status_and_preserves_notes():
    existing_app = app(notes="referred by a classmate", status=Status.APPLIED, last_update=date(2026, 10, 20))
    existing = [SHEET_HEADERS, application_to_row(existing_app, TODAY)]
    fresh = app(status=Status.REJECTED, last_update=date(2026, 11, 2), source="Greenhouse")
    rows = merge_sheet_rows(existing, [fresh], TODAY)
    parsed = row_to_application(rows[1])
    assert parsed is not None
    assert parsed.notes == "referred by a classmate"
    assert parsed.status == Status.REJECTED
    assert parsed.date_applied == date(2026, 10, 20)


def test_new_company_is_appended_and_manual_rows_stay():
    manual = app(
        company="Marble Education",
        role="IT Support Specialist",
        thread_id="manual",
        thread_ids=["manual"],
        gmail_link="https://mail.google.com/mail/u/0/#all/manual",
        notes="added by hand",
    )
    existing = [list(SHEET_HEADERS), application_to_row(manual, TODAY)]
    fresh = app(company="Lumen Forge", role="Customer Support Advocate", thread_id="t9", thread_ids=["t9"])
    rows = merge_sheet_rows(existing, [fresh], TODAY)
    companies = [row[0] for row in rows[1:]]
    assert companies == ["Marble Education", "Lumen Forge"]
    assert rows[1][9] == "added by hand"


def test_blank_role_keeps_a_role_the_user_typed():
    sheet = app(role="Help Desk Technician", thread_id="t4", thread_ids=["t4"], notes="filled in by hand")
    sheet = sheet.model_copy(update={"gmail_link": "https://mail.google.com/mail/u/0/#all/t4"})
    fresh = app(role="", company="Northwind Labs", thread_id="t4", thread_ids=["t4"], status=Status.REJECTED)
    rows = merge_sheet_rows(
        [list(SHEET_HEADERS), application_to_row(sheet, TODAY)],
        [fresh],
        TODAY,
    )
    parsed = row_to_application(rows[1])
    assert parsed is not None
    assert parsed.role == "Help Desk Technician"
    assert parsed.status == Status.REJECTED
    assert parsed.notes == "filled in by hand"


def test_two_blank_roles_at_one_company_stay_distinct():
    first = app(
        role="", thread_id="a", thread_ids=["a"], gmail_link="https://mail.google.com/mail/u/0/#all/a"
    )
    second = app(
        role="", thread_id="b", thread_ids=["b"], gmail_link="https://mail.google.com/mail/u/0/#all/b"
    )
    rows = merge_sheet_rows([], [first, second], TODAY)
    assert len(rows) == 3
    assert rows[1][8].endswith("/a")
    assert rows[2][8].endswith("/b")


def test_days_and_follow_up_due():
    quiet = app(last_update=date(2026, 11, 23), status=Status.APPLIED)
    recent = app(
        last_update=date(2026, 11, 24),
        status=Status.APPLIED,
        thread_id="t2",
        thread_ids=["t2"],
        gmail_link="https://mail.google.com/mail/u/0/#all/t2",
    )
    rejected = app(
        last_update=date(2026, 10, 1),
        status=Status.REJECTED,
        thread_id="t3",
        thread_ids=["t3"],
        role="Junior QA Analyst",
        gmail_link="https://mail.google.com/mail/u/0/#all/t3",
    )
    rows = merge_sheet_rows([], [quiet, recent, rejected], TODAY, quiet_days=10)
    by_role_and_link = {(row[1], row[8]): row for row in rows[1:]}
    assert by_role_and_link[("Web Developer", quiet.gmail_link)][6] == "10"
    assert by_role_and_link[("Web Developer", quiet.gmail_link)][7] == "yes"
    recent_row = next(row for row in rows[1:] if row[8].endswith("/t2"))
    assert recent_row[6] == "9"
    assert recent_row[7] == "no"
    rejected_row = next(row for row in rows[1:] if row[1] == "Junior QA Analyst")
    assert rejected_row[7] == "no"


def test_rejection_sync_does_not_erase_the_applied_date():
    sheet = app(date_applied=date(2026, 10, 1), last_update=date(2026, 10, 1), status=Status.APPLIED)
    fresh = app(date_applied=None, last_update=date(2026, 11, 2), status=Status.REJECTED)
    combined = combine_with_sheet(fresh, sheet)
    assert combined.date_applied == date(2026, 10, 1)
    assert combined.status == Status.REJECTED


def test_older_batch_does_not_regress_a_newer_sheet_status():
    sheet = app(last_update=date(2026, 11, 2), status=Status.REJECTED)
    fresh = app(last_update=date(2026, 10, 20), status=Status.APPLIED)
    combined = combine_with_sheet(fresh, sheet)
    assert combined.status == Status.REJECTED
    assert combined.date_applied == date(2026, 10, 20)


def test_formula_like_company_is_neutralized_and_round_trips():
    dangerous = app(company='=HYPERLINK("http://evil.example")', notes="ok")
    row = application_to_row(dangerous, TODAY)
    assert row[0].startswith("'=")
    parsed = row_to_application(row)
    assert parsed is not None
    assert parsed.company == '=HYPERLINK("http://evil.example")'


def test_header_mismatch_is_rejected():
    with pytest.raises(SheetFormatError):
        merge_sheet_rows([["Name", "Job"]], [], TODAY)


def test_pad_grid_clears_leftover_rows():
    grid = pad_grid([["a"], ["b", "c"]], height=3, width=2)
    assert grid == [["a", ""], ["b", "c"], ["", ""]]
