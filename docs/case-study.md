# Case study: a job-search inbox tracker

A personal inbox tracker for a job search. The repository is public. This note uses aggregate counts only. It does not include message text, addresses, or employer names from the mailbox.

## Problem

A job search produces a lot of similar mail. Boards confirm that an application was sent. Applicant-tracking systems send "thank you for applying" messages that are sometimes acknowledgements and sometimes rejections. Retail and rewards mail uses the word "application" too. A week later it is hard to see which roles are still open and which ones deserve a follow-up.

The goal was one row per company and role, a status that could be trusted, and a reminder when an application had been quiet. The tool must not be able to send, archive, or delete mail.

## Approach

The pipeline is a straight line. Deterministic rules handle the boring confirmations. Claude is used only when the body has to be read, and only until a dollar cap. Follow-ups are drafts. A person sends them, if at all.

1. Search Gmail since a date.
2. Drop alerts, suggestions, and one-time-code mail before any model call.
3. Use sender and subject rules where the pattern is stable.
4. Send the remaining ambiguous mail to Claude, with the body truncated, unless the run or lifetime budget would be exceeded.
5. Cache the result by Gmail message id in sqlite. Budget stops are not cached, so a later run can try Claude again.
6. Merge into applications and update a Google Sheet, preserving Notes.
7. Draft follow-ups for `applied` rows that have been quiet, with a daily limit, and do not draft the same application again within 7 days.

`backfill --since` loads history. `sync` continues from the last successful run. `rebuild-sheet` rewrites the sheet from the cache and does not call Claude. `daily` is the unattended path: sync, sheet update, a limited follow-up pass, and a Follow-ups tab.

## Architecture

```mermaid
flowchart TD
  search[Gmail search since a date]
  drop[Drop alerts, promos, and OTP mail]
  rules[Rules extract company and role]
  budget{Under the USD cap?}
  claude[Claude structured classification]
  local[Body rules, not cached]
  cache[Sqlite cache by message id]
  merge[Merge on company plus role]
  sheet[Applications sheet]
  due{Applied, known employer, quiet?}
  draft[Draft in the thread, or to the employer]
  tab[Follow-ups tab]

  search --> drop --> rules --> budget
  budget -->|Yes| claude --> cache
  budget -->|No| local
  rules -->|Confident confirmation| cache
  local --> merge
  cache --> merge --> sheet --> due
  due -->|Yes, within the daily limit| draft --> tab
```

Gmail scopes are read-only plus compose. Compose exists because Google has no drafts-only scope. The only write is `drafts.create`.

## Data-quality lessons

The first full sheet had 356 rows and was too noisy to use. A later rebuild, still with zero new Claude calls, left 265 rows. The cleanup was deterministic post-processing over the cached labels.

**Denylist by registrable domain.** Matching the full sender host missed marketing subdomains. `m.sofi.org` and `sofi.org` are the same site; `sofi.com` is not. The filter uses the registrable domain, and it also drops promo subdomains (`em.`, `mail.`, `news.`, and the same family) when the message has no ATS sender and no strong application phrase. The bare word "application" is not enough, because credit-card mail uses it.

**Sent-mail employer resolution.** Outbound cover letters are real applications, but the cached company was often the sender. The recipient domain, smashed into one capitalized word, was a worse guess than the label already stored. The order is: a real cached employer, then a name written in the subject or body, then the To display name, and only then a de-smashed domain. Personal webmail is dropped only when no employer exists anywhere. Craigslist is a source, not a company. A staffing relay uses the display name or the cached employer, not the relay's own name.

**Role folding.** `Receptionist - State Farm Agent Team Member` and `Receptionist` are one role. A one-word title still does not match a longer different title, so `Designer` stays separate from `Interior Designer`. When every named role at a company folds into one, a blank-role row joins it and the latest status wins.

`rebuild-sheet --replace` drops sheet rows that the rebuild does not produce, unless Notes is filled in or the Manual column is set, so an old junk row does not come back.

## Results

| Metric | Value |
| --- | --- |
| Sheet rows before the cleanup | 356 |
| Sheet rows after the cleanup | 265 |
| Claude calls used by the rebuild | 0 |

Later syncs classify only mail that is not already cached, and they stop when `ANTHROPIC_MAX_USD_PER_RUN` (default $0.25) or an optional lifetime cap would be exceeded.

## Next steps

- Publish the Google OAuth app to Production, or plan to refresh the token every 7 days while it stays in Testing. A daily run cannot open a browser.
- The daily database is encrypted with `DB_ENCRYPTION_KEY` before it is stored in Actions cache, and message bodies are not written in that mode. Actions cache is not private: a fork pull request can restore default-branch caches. CI does not use that cache key. If the encryption secret is missing, nothing is cached. A cache miss re-reads about 14 days of mail. The hidden Meta sheet keeps the lifetime spend total so the cap still holds.
- Review the Follow-ups tab and send drafts by hand. The tool will not send them.
