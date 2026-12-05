import base64
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape

from job_tracker.models import EmailMessage


def decode_b64(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    return raw.decode("utf-8", errors="replace")


def html_to_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_body(part: dict) -> str:
    plain: list[str] = []
    html_parts: list[str] = []

    def walk(node: dict) -> None:
        mime = node.get("mimeType", "")
        data = (node.get("body") or {}).get("data")
        if data and mime.startswith("text/plain"):
            plain.append(decode_b64(data))
        elif data and mime.startswith("text/html"):
            html_parts.append(decode_b64(data))
        for child in node.get("parts") or []:
            walk(child)

    walk(part)
    if plain:
        return "\n".join(chunk.strip() for chunk in plain if chunk.strip()).strip()
    if html_parts:
        return "\n".join(html_to_text(chunk) for chunk in html_parts).strip()
    return ""


def parse_email_date(value: str) -> datetime:
    if not value:
        return datetime.now(UTC)
    parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def parse_gmail_message(payload: dict) -> EmailMessage:
    headers = {
        header.get("name", "").lower(): header.get("value", "")
        for header in (payload.get("payload") or {}).get("headers", [])
    }
    return EmailMessage(
        id=payload["id"],
        thread_id=payload.get("threadId") or payload["id"],
        from_addr=headers.get("from", ""),
        to_addr=headers.get("to", ""),
        subject=headers.get("subject", ""),
        body=extract_body(payload.get("payload") or {}),
        date=parse_email_date(headers.get("date", "")),
        label_ids=list(payload.get("labelIds") or []),
        list_unsubscribe=bool(headers.get("list-unsubscribe")),
    )


def thread_id_from_link(link: str) -> str:
    if not link:
        return ""
    return link.rstrip("/").split("/")[-1].split("?")[0]
