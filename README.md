# job-tracker

A personal job-search inbox tracker. It reads application email from Gmail, keeps one row per company and role in a Google Sheet, and saves follow-up drafts in Gmail. It does not send email.

## What it does

1. Search Gmail since a date for application mail.
2. Drop job alerts, "jobs you might like" suggestions, Dice promos, Handshake match/profile mail, and security-code / OTP / verification mail.
3. Classify what is left as `applied`, `rejected`, `interview`, or `needs_action`.
4. Merge messages into one row per company and role. The latest message sets the status.
5. Upsert a Google Sheet. A Notes cell you edited is left alone.
6. For `applied` rows with no update for 10 days, write a short follow-up **draft**.

## Privacy

This repo is public. It does not contain API keys, OAuth secrets, tokens, or real mail.

- Gmail scopes are `gmail.readonly` and `gmail.compose`. Sheets uses the spreadsheets scope.
- Google has no drafts-only scope. `gmail.compose` is what the drafts API requires, and the consent screen may mention sending. This program never calls send, trash, modify, or delete. The only write is `drafts.create`.
- Mail bodies are sent to Anthropic only when a message is not handled by the local rules, and only the first 4,000 characters. Results are cached in local sqlite by Gmail message id so a rerun does not classify the same message again.
- `.env`, `token*.json`, `credentials*.json`, `data/`, and `*.csv` are gitignored. Do not publish the spreadsheet.
- `data/job_tracker.sqlite` stores full email bodies and classifications on this machine so a backfill can resume. It is gitignored. Do not commit it or copy it anywhere public. Bump `FETCH_CACHE_VERSION` in `job_tracker/constants.py` when the Gmail parser changes; cached bodies from an older version are downloaded again. `LOGIC_VERSION` is separate. It is the cache key for Claude labels and for rule skip markers. Bump it when routing rules change, or a skip marker keeps hiding a message the new rules should read.
- GitHub Actions logs for a public repo are public. `followups` prints only counts when `CI` or `GITHUB_ACTIONS` is set, and when you pass `--quiet`. The daily workflow passes `--quiet`. Do not log subjects, bodies, addresses, company names, roles, or draft text.

## Setup

You need Python 3.11+ and a browser for the one-time Google login.

### 1. Install

```bash
uv sync --extra dev
```

Or, with pip:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. Google Cloud OAuth (desktop client)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create a project (or pick one you already use for this).
2. APIs & Services → Library. Enable **Gmail API** and **Google Sheets API**.
3. APIs & Services → OAuth consent screen.
   - User type: External (a personal Gmail account is fine).
   - Add the app name and your email as the support contact.
   - Add yourself as a **test user**. While the app is in testing, only test users can sign in.
   - You do not need to submit the app for verification to use it yourself.
   - **Testing mode refresh tokens expire after 7 days.** A daily run then fails Google auth until you sign in again locally and replace the `GOOGLE_TOKEN_JSON` secret. To avoid that expiry, publish the OAuth app to **Production** (Google's unverified-app warning is acceptable for a personal app you alone use). Publishing does not by itself send the app for the full verification review unless you request sensitive-scope verification.
4. APIs & Services → Credentials → Create credentials → **OAuth client ID**.
   - Application type: **Desktop app**.
   - Download the JSON file.
5. Save that file as `credentials.json` in this directory (or another path you set as `GOOGLE_CREDENTIALS_PATH`). Do not commit it.
6. Create a Google Sheet. Put the spreadsheet id in `SHEET_ID`. The id is the long string in the URL:

   `https://docs.google.com/spreadsheets/d/<SHEET_ID>/edit`

   The account you authorize must be allowed to edit that sheet. The tool creates a tab named `Applications` if it is missing.

### 3. Anthropic

Create an API key in the Anthropic console. Classifications and follow-up drafts use it. The default model is `claude-sonnet-5-5`. `claude-sonnet-4-5` was retired on 2026-11-30. Set `ANTHROPIC_MODEL` to change it. If Claude twice returns no tool call, that email is labeled from the body and not cached. `FALLBACK_ABORT_AFTER` (default 3) stops the run after that many of those emails in a row. See the [models overview](https://platform.claude.com/docs/en/models/overview) and [deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations).

### 4. Environment

```bash
cp .env.example .env
```

Fill in:

| Variable | Required | Purpose |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | yes, for sync and for creating drafts | Claude API key |
| `ANTHROPIC_MODEL` | no | Defaults to `claude-sonnet-5-5` |
| `GOOGLE_CREDENTIALS_PATH` | yes, until a token exists | Desktop OAuth client JSON |
| `GOOGLE_TOKEN_PATH` | created for you | Refresh token from the browser login |
| `SHEET_ID` | yes | Spreadsheet id |
| `SHEET_TAB` | no | Defaults to `Applications` |
| `OWNER_EMAIL` | no | Extra way to recognize your sent mail. The `SENT` label is enough for a normal mailbox |
| `USER_NAME` | no | Your name. Follow-up drafts are signed with it. It is never stored as a company. Not hardcoded |
| `ANTHROPIC_MAX_USD_PER_RUN` | no | Stop Claude for the rest of the run before another call would cross this. Default `0.25` |
| `ANTHROPIC_MAX_USD_TOTAL` | no | Optional lifetime cap across the spend table. Empty means no lifetime cap |
| `ANTHROPIC_INPUT_USD_PER_MILLION` | no | Default `2` (Sonnet 5.5) |
| `ANTHROPIC_OUTPUT_USD_PER_MILLION` | no | Default `10` (Sonnet 5.5) |
| `DATABASE_PATH` | no | Defaults to `data/job_tracker.sqlite` |
| `FOLLOWUP_QUIET_DAYS` | no | Defaults to `10` |
| `FOLLOWUP_REDRAFT_DAYS` | no | Defaults to `7` |
| `TRACKER_TIMEZONE` | no | IANA name for "today". Wins over `TZ`. Defaults to `America/New_York` |

The first `backfill` or `sync` opens a browser. Approve access. `token.json` is written with mode `600`. If you delete it, the browser flow runs again. If a command says the scopes are insufficient, delete `token.json` and sign in again. If auth fails after about a week and the Cloud app is still in Testing, the refresh token has expired: sign in again and, for GitHub Actions, update `GOOGLE_TOKEN_JSON`.

## Usage

```bash
uv run job-tracker backfill --since 2026-10-20
uv run job-tracker sync
uv run job-tracker followups --dry-run
uv run job-tracker followups --dry-run --with-text
uv run job-tracker followups --limit 10
uv run job-tracker followups --quiet
uv run job-tracker rebuild-sheet
uv run job-tracker rebuild-sheet --dry-run
uv run job-tracker rebuild-sheet --replace
uv run job-tracker spend
uv run job-tracker daily
uv run job-tracker classify-ambiguous
uv run job-tracker classify-ambiguous --rules-only
```

`rebuild-sheet` rewrites the Applications tab from `data/job_tracker.sqlite` and does not call Claude. It keeps Notes by matching company and role. Without `--replace` it also keeps sheet rows that do not match a cached application. `--replace` drops those rows unless Notes is filled in or the optional Manual column is `yes`. A note on a blank-role row is attached to the most recent role at that company. `--dry-run` prints row counts, statuses, follow-ups due, and drop reasons, and it does not write the sheet. `classify-ambiguous` prints how many cached messages are still undecided and the estimated spend for the configured model. It calls Claude only with `--yes`, and it stops early if a budget cap would be exceeded. `--rules-only` labels that queue from local rules and does not call Claude. A message the rules cannot decide is left out of the sheet. `spend` prints recorded token totals by day and command.

Set `USER_NAME` to your own name so it is never stored as a company. The address comes from `OWNER_EMAIL`, or from the Gmail profile when a live rebuild has no `OWNER_EMAIL`. Neither value is hardcoded. Sent mail is kept as an application when the employer is in the recipient, the subject, or the body (`Application for Installer at Bright Sign`). A personal webmail recipient with no employer in the text is skipped. A reply on a thread that is already tracked only moves the last-update date.

`backfill` reads mail on or after that date (inclusive). `sync` reads from the last successful run, minus one day of overlap, or the last 14 days if you have never synced. "Today" is the calendar date in `TRACKER_TIMEZONE` (or `TZ` if that is unset), default `America/New_York`, not UTC.

`followups --dry-run` lists which applied rows would get a draft and does not call Claude or create drafts. Add `--with-text` to generate the draft text. Without `--dry-run`, drafts are saved in Gmail Drafts, at most `--limit` per run (default 10), most recent applied date first. A row is skipped if a draft was saved in the last 7 days, the status is not `applied`, the company is `Unknown` or looks like marketing (`talent community`, `newsletter`, `join ...`), Notes contain `no followup`, or the row has been quiet for more than `FOLLOWUP_MAX_AGE_DAYS` (default 60). A real name such as `Harbor Community Center` is kept. When a thread id exists, the recipient is the saved contact when that address is usable. A saved noreply, notification, or relay address falls back to the latest usable From, Reply-To, or—when the latest message is one you sent—its To or Cc. `--dry-run` uses those headers from the local cache when Gmail is not opened. Noreply, notification, and relay hosts (`JOB_RELAY_DOMAINS`, plus clearcompany.com and testedrecruits.com) are skipped. If nothing usable is found, the row is reported as skipped. The draft is a reply in the thread when a thread id exists. The body is plain text and signed with `USER_NAME`. Open the draft and send it yourself if you want to. This program never sends. `--quiet`, `daily`, or a `CI` / `GITHUB_ACTIONS` environment prints only counts. Use that anywhere logs are retained.

## Cost

Each Claude call records input tokens, output tokens, and estimated USD in the sqlite `spend` table. Prices default to Sonnet 5.5 (`$2` / million input, `$10` / million output). Before a call, the run estimates about 1,500 input and 200 output tokens. If that estimate would cross `ANTHROPIC_MAX_USD_PER_RUN` (default `$0.25`) or `ANTHROPIC_MAX_USD_TOTAL` when set, Claude is not called. The rest of the run uses local rules or the plain follow-up template, does not cache those budget labels, and logs that it stopped. `spend` shows the totals. The account this was built for has a small balance and no auto-reload, so leave the per-run cap on.

Sheet columns:

`Company`, `Role`, `Source`, `Date applied`, `Last update`, `Status`, `Days since last update`, `Follow-up due`, `Gmail link`, `Notes`

`Days since last update` and `Follow-up due` refresh when sync runs. Status is rewritten from mail. Notes are kept.

Gmail `messages.get format=full` costs 5 quota units. The client fetches in batches of 10 (`GMAIL_BATCH_SIZE`) with a 1 second pause (`GMAIL_BATCH_PAUSE_SECONDS`). A per-minute quota error waits at least 60 seconds (`GMAIL_RATE_LIMIT_WAIT_SECONDS`, or `Retry-After` if that is longer) and tries up to 20 times within about 60 minutes. Messages already in `data/job_tracker.sqlite` are classified before new fetches, and each new body is classified as soon as it is saved. A later quota error still writes the sheet from that progress. Run the same command again to continue: saved messages are not downloaded again, and saved classifications are not sent to the model again.

## Architecture

```mermaid
flowchart TD
  search[Gmail search since a date]
  drop[Drop alerts, promos, and OTP mail]
  rules[Rules extract company and role]
  gate{Greenhouse, Ashby, Workday, recruiter, or ambiguous?}
  body[Status from the confirmation template]
  claude[Claude structured classification]
  cache[Sqlite cache by message id]
  merge[Merge on normalized company plus role]
  sheet[Upsert the sheet and keep Notes]
  due{Applied and quiet 10 or more days?}
  draft[Claude writes a short follow-up]
  gmail[Save a Gmail draft]

  search --> drop --> rules --> gate
  gate -->|No, confident confirmation| body
  gate -->|Yes| claude
  body --> cache
  claude --> cache
  cache --> merge --> sheet --> due
  due -->|Yes| draft --> gmail
```

Subjects lie. "Thank you for applying", "Important information about your application", "Update on your application", and "Thank you for your interest" are often rejections in the body, especially from Greenhouse (`no-reply@us.greenhouse-mail.io`), Ashby (`no-reply@ashbyhq.com`), and Workday. Rules may pull out the company and the role. Status is taken from the body. Those senders, plus recruiter mail and anything ambiguous, go to Claude. A clear rejection phrase in the body overrides a model answer of `applied`.

Confident local templates, when the body does not contradict them:

- ZipRecruiter: subject `Your "ROLE" application is complete`, company in the body before `!` (`at Northwind Labs!`).
- Workable: `Thanks for applying to {Company}`.
- LinkedIn: `Your application was sent to {Company}`, role in the body. Mail from `jobalerts-noreply@linkedin.com` is dropped.
- Handshake: `Application sent to {Company}`. Match and profile mail is dropped.
- Indeed: `Indeed Application: {Role}`.
- CareerPlug confirmations.
- Your own sent mail: `{Role} application — {Name}`, or `Application for {Role} at {Company}`. The name is you, not the company. A cached employer or a name in the subject or body wins over the To line. The recipient domain is a last resort. A reply on a thread that is already tracked only updates the last activity.
- Workday and Greenhouse: a clear body status (received, rejected, interview, or unfinished) is decided by the rules. If the body does not say, the message still goes to Claude. The company is often only the From local part, such as `acme@myworkday.com`.

Rows with no role are kept separate per Gmail thread so two Greenhouse applications at the same company are not collapsed. A later message on that thread that names the role updates the row. `Northwind Labs, Inc.` and `Northwind Labs` are the same company.

## Daily run

`daily` runs an incremental `sync`, updates the sheet, creates up to 10 follow-up drafts, and writes a `Follow-ups` tab for that day's quiet applications (company, role, applied date, days quiet, draft created y/n). Its output is counts only: no subjects, bodies, addresses, company names, or roles. Auth failure exits non-zero. It never sends mail.

`.github/workflows/daily.yml` runs `job-tracker daily` at 13:00 UTC, every day. That is 8:00 America/New_York in standard time and 9:00 during EDT, because GitHub cron does not follow daylight saving time. The job skips itself, with a zero exit, when any required Actions secret is missing. These seven are required for a complete daily run:

- `ANTHROPIC_API_KEY`
- `GOOGLE_TOKEN_JSON`
- `GOOGLE_CREDENTIALS_JSON`
- `SHEET_ID`
- `OWNER_EMAIL`
- `USER_NAME`
- `DB_ENCRYPTION_KEY`

Without `DB_ENCRYPTION_KEY` the job can still run, but it does not cache the database. The other six must be set or the workflow skips.

Actions cache is not private. A fork `pull_request` workflow can restore caches created on the default branch, so the daily job never stores message bodies there (`STORE_BODIES=false` keeps ids, addresses, dates, classifications, spend, and draft history only). The file is encrypted with `openssl enc -aes-256-cbc -pbkdf2 -iter 600000` and the `DB_ENCRYPTION_KEY` secret before `actions/cache` saves it. Encrypt and decrypt use the same `-iter 600000`. A cache entry written with older openssl settings fails decrypt with `bad decrypt`. That fails the daily job. The database on the runner is not corrupted, and the sheet is unchanged. Delete the old cache entry, then rerun:

```bash
gh cache list --repo OshanK1018/job-tracker
gh cache delete <cache-id> --repo OshanK1018/job-tracker
```

Or open the repository Actions tab, then Caches, and delete keys that start with `job-tracker-private-db-`. The next run starts with no cache and looks back 14 days. If `DB_ENCRYPTION_KEY` is missing, the database is not cached. CI does not restore that prefix. The hidden Meta sheet stores `total_usd` and `last_sync`, and a run uses the larger of the sheet total and the database total, so the lifetime cap survives a lost cache. The workflow never prints the database, subjects, bodies, or secret values.

## Tests

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

Tests use synthetic employers (Northwind Labs, Bluebird Analytics, and similar) and never call Gmail, Sheets, or Anthropic. CI on pull requests runs the same checks.

## License

MIT. See [LICENSE](LICENSE).
