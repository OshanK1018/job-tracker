from job_tracker.mail import human_contact
from job_tracker.models import Application, Classification, EmailMessage, Status
from job_tracker.normalize import application_key, normalize_company


def merge_applications(
    items: list[tuple[EmailMessage, Classification]],
) -> list[Application]:
    """One row per company + role. The latest email decides the status.

    A missing role does not attach to a different role at that company.
    Role-less mail merges only with the same Gmail thread, then adopts a role
    when a later message on that thread includes one.
    """
    ordered = sorted(items, key=lambda pair: (pair[0].date, pair[0].id))
    apps: dict[str, Application] = {}

    for email, classification in ordered:
        company = (classification.company or "").strip()
        if not company:
            continue
        role = (classification.role or "").strip()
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

        _apply_message(target, email, classification)

    return list(apps.values())


def _shell(company: str, role: str, key: str) -> Application:
    return Application(company=company, role=role, status=Status.APPLIED, key=key)


def _key_for_thread(apps: dict[str, Application], company_norm: str, thread_id: str) -> str | None:
    if not thread_id:
        return None
    for key, app in apps.items():
        if normalize_company(app.company) == company_norm and thread_id in app.thread_ids:
            return key
    return None


def _apply_message(app: Application, email: EmailMessage, classification: Classification) -> None:
    if classification.role and not app.role:
        app.role = classification.role.strip()
    day = email.date.date()
    if classification.status == Status.APPLIED and (app.date_applied is None or day < app.date_applied):
        app.date_applied = day
    if app.last_update_ts is None or email.date >= app.last_update_ts:
        app.last_update_ts = email.date
        app.last_update = day
        app.status = classification.status
        app.gmail_link = email.gmail_link
        app.thread_id = email.thread_id
    if email.thread_id and email.thread_id not in app.thread_ids:
        app.thread_ids.append(email.thread_id)
    if classification.source and app.source in {"", "Email"}:
        app.source = classification.source
    contact = human_contact(email.from_addr)
    if contact:
        app.contact_email = contact


def _absorb(target: Application, extra: Application) -> None:
    if extra.date_applied and (target.date_applied is None or extra.date_applied < target.date_applied):
        target.date_applied = extra.date_applied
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
