# Bump this whenever classification behavior changes: sender rules, body-status
# phrases, routing in job_tracker/rules.py, or the classifier prompt.
# The sqlite cache key includes this string. Skip markers (is_application false)
# are stored under it too. Leaving it unchanged reuses stale statuses and keeps
# those markers, so a message stays skipped after the routing rules change.
# tests/test_logic_version.py hashes rules.py and CONTRIBUTING.md explains the same step.
LOGIC_VERSION = "1"

# Bump when parse_gmail_message changes. Cached bodies from an older version
# are fetched again. Leave this alone for a logic-only change; that uses
# LOGIC_VERSION above. Existing rows written before this column existed are
# treated as version 1.
FETCH_CACHE_VERSION = "1"
MAX_BODY_CHARS = 4000

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

# gmail.compose is the narrowest Google scope that can create drafts.
# This program calls drafts.create only. It never calls send, trash, modify, or delete.
SCOPES = [GMAIL_READONLY_SCOPE, GMAIL_COMPOSE_SCOPE, SHEETS_SCOPE]

SHEET_HEADERS = [
    "Company",
    "Role",
    "Source",
    "Date applied",
    "Last update",
    "Status",
    "Days since last update",
    "Follow-up due",
    "Gmail link",
    "Notes",
]

MISSING_ROLE = "__missing_role__"
