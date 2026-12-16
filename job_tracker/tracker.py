from datetime import date, datetime
from zoneinfo import ZoneInfo

from job_tracker.mail import human_contact
from job_tracker.models import Application, Classification, EmailMessage, Status
from job_tracker.normalize import (
    application_key,
    display_role,
    normalize_company,
    normalize_role,
    prefer_role_display,
    roles_similar,
)


def message_day(moment: datetime, zone: ZoneInfo | None) -> date:
    if zone is None:
        return moment.date()
    if moment.tzinfo is None:
        from datetime import UTC

        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(zone).date()


def merge_applications(
    items: list[tuple[EmailMessage, Classification]],
    *,
    zone: ZoneInfo | None = None,
    since: date | None = None,
) -> list[Application]:
    """One row per company and role. The latest email decides the status.

    Role-less mail shares one row per company. That row joins the company's
    only role when there is no second role to conflict with. Similar titles
    at the same company are one row. A rejection after an interview stays
    rejected because the later message wins.
    """
    ordered = sorted(items, key=lambda pair: (pair[0].date, pair[0].id))
    apps: dict[str, Application] = {}

    for email, classification in ordered:
        company = (classification.company or "").strip()
        if not company:
            continue
        role = display_role(classification.role, company)
        company_norm = normalize_company(company)
        existing_key = _key_for_thread(apps, company_norm, email.thread_id)

        if role:
            role_key = application_key(company, role, email.thread_id)
            if existing_key and existing_key != role_key:
                existing = apps.pop(existing_key)
                if role_key in apps:
                    _absorb(apps[role_key], existing)
                    target = apps[role_key]
                else:
                    existing.role = role
                    existing.key = role_key
                    apps[role_key] = existing
                    target = existing
            else:
                target = apps.get(role_key)
                if target is None:
                    target = _shell(company, role, role_key)
                    apps[role_key] = target
        else:
            if existing_key:
                target = apps[existing_key]
            else:
                missing_key = application_key(company, None, email.thread_id)
                target = apps.get(missing_key)
                if target is None:
                    target = _shell(company, "", missing_key)
                    apps[missing_key] = target

        _apply_message(target, email, classification, zone)

    consolidated = _fold_unknown_boards(_consolidate(list(apps.values())))
    for app in consolidated:
        if since and app.date_applied and app.date_applied < since:
            earliest = app.earliest_message_day
            if earliest is None or earliest >= since:
                app.date_applied = since
    return consolidated


def _shell(company: str, role: str, key: str) -> Application:
    return Application(company=company, role=role, status=Status.APPLIED, key=key)


def _key_for_thread(apps: dict[str, Application], company_norm: str, thread_id: str) -> str | None:
    if not thread_id:
        return None
    for key, app in apps.items():
        if normalize_company(app.company) == company_norm and thread_id in app.thread_ids:
            return key
    return None


def _apply_message(
    app: Application,
    email: EmailMessage,
    classification: Classification,
    zone: ZoneInfo | None,
) -> None:
    if not classification.activity_only:
        app.role = prefer_role_display(app.role, classification.role or "", app.company)
    day = message_day(email.date, zone)
    if app.earliest_message_day is None or day < app.earliest_message_day:
        app.earliest_message_day = day
    if (
        not classification.activity_only
        and classification.status == Status.APPLIED
        and (app.date_applied is None or day < app.date_applied)
    ):
        app.date_applied = day
    if app.last_update_ts is None or email.date >= app.last_update_ts:
        app.last_update_ts = email.date
        app.last_update = day
        if not classification.activity_only:
            app.status = classification.status
            app.gmail_link = email.gmail_link
            app.thread_id = email.thread_id
    if email.thread_id and email.thread_id not in app.thread_ids:
        app.thread_ids.append(email.thread_id)
    if classification.source and app.source in {"", "Email"}:
        app.source = classification.source
    if "SENT" in email.label_ids:
        if not app.contact_email:
            app.contact_email = human_contact(email.to_addr)
    else:
        contact = human_contact(email.from_addr)
        if contact:
            app.contact_email = contact


def _fold_unknown_boards(apps: list[Application]) -> list[Application]:
    """An Unknown (Board) row joins a named employer with the same role."""
    named = [app for app in apps if not app.company.lower().startswith("unknown (")]
    unknown = [app for app in apps if app.company.lower().startswith("unknown (")]
    kept_unknown: list[Application] = []
    for extra in unknown:
        match = None
        for app in named:
            if extra.role and app.role and roles_similar(extra.role, app.role, app.company):
                match = app
                break
        if match is None:
            kept_unknown.append(extra)
            continue
        _absorb(match, extra)
        match.role = prefer_role_display(match.role, extra.role, match.company)
    return named + kept_unknown


def _consolidate(apps: list[Application]) -> list[Application]:
    grouped: dict[str, list[Application]] = {}
    for app in apps:
        grouped.setdefault(normalize_company(app.company), []).append(app)
    consolidated: list[Application] = []
    for group in grouped.values():
        consolidated.extend(_consolidate_company(group))
    return consolidated


def _consolidate_company(group: list[Application]) -> list[Application]:
    role_apps = [app for app in group if normalize_role(app.role)]
    blank_apps = [app for app in group if not normalize_role(app.role)]
    clusters: list[list[Application]] = []
    for app in role_apps:
        placed = False
        for cluster in clusters:
            if any(roles_similar(app.role, other.role, app.company) for other in cluster):
                cluster.append(app)
                placed = True
                break
        if not placed:
            clusters.append([app])
    merged_roles = [_merge_cluster(cluster) for cluster in clusters]
    blank = _merge_cluster(blank_apps) if blank_apps else None
    if blank and len(merged_roles) == 1:
        return [_merge_cluster([merged_roles[0], blank])]
    if blank and not merged_roles:
        return [blank]
    if blank:
        return [*merged_roles, blank]
    return merged_roles


def _merge_cluster(cluster: list[Application]) -> Application:
    target = cluster[0]
    for extra in cluster[1:]:
        _absorb(target, extra)
        target.role = prefer_role_display(target.role, extra.role, target.company)
    return target


def _absorb(target: Application, extra: Application) -> None:
    if extra.date_applied and (target.date_applied is None or extra.date_applied < target.date_applied):
        target.date_applied = extra.date_applied
    if extra.earliest_message_day and (
        target.earliest_message_day is None or extra.earliest_message_day < target.earliest_message_day
    ):
        target.earliest_message_day = extra.earliest_message_day
    for thread_id in extra.thread_ids:
        if thread_id not in target.thread_ids:
            target.thread_ids.append(thread_id)
    if extra.last_update_ts and (
        target.last_update_ts is None or extra.last_update_ts > target.last_update_ts
    ):
        target.last_update_ts = extra.last_update_ts
        target.last_update = extra.last_update
        target.status = extra.status
        target.gmail_link = extra.gmail_link
        target.thread_id = extra.thread_id
    if not target.role and extra.role:
        target.role = extra.role
    if not target.contact_email and extra.contact_email:
        target.contact_email = extra.contact_email
    if target.source in {"", "Email"} and extra.source not in {"", "Email"}:
        target.source = extra.source
    if extra.notes and not target.notes:
        target.notes = extra.notes
