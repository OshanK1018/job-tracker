from datetime import date, datetime
from zoneinfo import ZoneInfo

from job_tracker.mail import human_contact
from job_tracker.models import Application, Classification, EmailMessage, Status
from job_tracker.normalize import (
    application_key,
    company_display_name,
    display_role,
    normalize_company,
    normalize_role,
    prefer_role_display,
    roles_similar,
    strip_role_decoration,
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
    only role when there is no second role to conflict with. A role-less
    message on the same thread joins that role even when the company has
    another role. Similar titles at the same company are one row. A later
    rejection wins. Interview wins over applied and needs_action on the same
    application. An Unknown (Board) row joins a named employer only for an
    exact role, or one strong match, and that join does not turn a rejection
    or interview back into applied.
    """
    ordered = sorted(items, key=lambda pair: (pair[0].date, pair[0].id))
    apps: dict[str, Application] = {}

    for email, classification in ordered:
        company = company_display_name((classification.company or "").strip())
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
        previous = app.status if app.last_update_ts is not None else None
        app.last_update_ts = email.date
        app.last_update = day
        if not classification.activity_only:
            app.status = _keep_interview(previous, classification.status)
            app.gmail_link = email.gmail_link
            app.thread_id = email.thread_id
    elif not classification.activity_only:
        app.status = _keep_interview(classification.status, app.status)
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


# Senior and Junior are different jobs. Only a trailing level marker is a strong match.
_ROLE_LEVEL_WORDS = frozenset({"i", "ii", "iii", "iv", "level"})


def _keep_interview(earlier: Status | None, later: Status) -> Status:
    """The later status wins, except interview beats applied and needs_action.

    A later rejection still wins. The first message has no earlier status.
    """
    if earlier is None:
        return later
    if later == Status.REJECTED:
        return later
    if earlier == Status.INTERVIEW and later in {Status.APPLIED, Status.NEEDS_ACTION}:
        return Status.INTERVIEW
    return later


def _is_unknown_board(company: str) -> bool:
    return company.lower().startswith("unknown (")


def _roles_exact(left: str, right: str, company: str) -> bool:
    a = normalize_role(strip_role_decoration(left, company))
    b = normalize_role(strip_role_decoration(right, company))
    return bool(a) and a == b


def _roles_strong(left: str, right: str, company: str) -> bool:
    """Near-exact titles. A shared specialty word is not enough."""
    a = normalize_role(strip_role_decoration(left, company))
    b = normalize_role(strip_role_decoration(right, company))
    if not a or not b or a == b:
        return False
    left_words, right_words = set(a.split()), set(b.split())
    extras = (left_words - right_words) | (right_words - left_words)
    if not extras or not extras <= _ROLE_LEVEL_WORDS:
        return False
    base_left = left_words - _ROLE_LEVEL_WORDS
    base_right = right_words - _ROLE_LEVEL_WORDS
    return bool(base_left) and base_left == base_right


def _unique_board_match(extra: Application, named: list[Application]) -> Application | None:
    if not normalize_role(extra.role):
        return None
    exact: list[Application] = []
    strong: list[Application] = []
    for app in named:
        if not normalize_role(app.role):
            continue
        if _roles_exact(extra.role, app.role, app.company):
            exact.append(app)
        elif _roles_strong(extra.role, app.role, app.company):
            strong.append(app)
    if len(exact) == 1:
        return exact[0]
    if not exact and len(strong) == 1:
        return strong[0]
    return None


def _is_bare_unknown(company: str) -> bool:
    return normalize_company(company) == "unknown"


def _unique_exact_match(extra: Application, named: list[Application]) -> Application | None:
    if not normalize_role(extra.role):
        return None
    exact = [
        app for app in named if normalize_role(app.role) and _roles_exact(extra.role, app.role, app.company)
    ]
    if len(exact) == 1:
        return exact[0]
    return None


def _fold_unknown_boards(apps: list[Application]) -> list[Application]:
    """Join an Unknown row only when the employer match is exact, or uniquely strong for a board."""
    named = [app for app in apps if not _is_unknown_board(app.company) and not _is_bare_unknown(app.company)]
    boards = [app for app in apps if _is_unknown_board(app.company)]
    bare = [app for app in apps if _is_bare_unknown(app.company)]
    kept_unknown: list[Application] = []
    for extra in boards:
        match = _unique_board_match(extra, named)
        if match is None:
            kept_unknown.append(extra)
            continue
        _absorb_board(match, extra)
        match.role = prefer_role_display(match.role, extra.role, match.company)
    for extra in bare:
        match = _unique_exact_match(extra, named)
        if match is None:
            kept_unknown.append(extra)
            continue
        _absorb_board(match, extra)
        match.role = prefer_role_display(match.role, extra.role, match.company)
    return named + kept_unknown


def _absorb_board(target: Application, extra: Application) -> None:
    """Keep a rejection or interview when the board row only says applied."""
    keep_status = target.status in {Status.REJECTED, Status.INTERVIEW} and extra.status == Status.APPLIED
    saved = (target.status, target.last_update, target.last_update_ts, target.gmail_link, target.thread_id)
    _absorb(target, extra)
    if keep_status and target.status == Status.APPLIED:
        target.status, target.last_update, target.last_update_ts, target.gmail_link, target.thread_id = saved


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
    if blank and merged_roles:
        for role_app in merged_roles:
            if set(blank.thread_ids) & set(role_app.thread_ids):
                _absorb(role_app, blank)
                blank = None
                break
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
        previous = target.status if target.last_update_ts is not None else None
        target.last_update_ts = extra.last_update_ts
        target.last_update = extra.last_update
        target.status = _keep_interview(previous, extra.status)
        target.gmail_link = extra.gmail_link
        target.thread_id = extra.thread_id
    elif extra.last_update_ts and target.last_update_ts is not None:
        target.status = _keep_interview(extra.status, target.status)
    if not target.role and extra.role:
        target.role = extra.role
    if not target.contact_email and extra.contact_email:
        target.contact_email = extra.contact_email
    if target.source in {"", "Email"} and extra.source not in {"", "Email"}:
        target.source = extra.source
    if extra.notes and not target.notes:
        target.notes = extra.notes
