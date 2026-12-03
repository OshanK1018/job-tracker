# Case study: a job-search inbox tracker

A portfolio note aimed at junior web developer, QA, and IT support roles. The product is a small Python CLI. The interesting part is not the framework. It is deciding which emails are real applications, and refusing to do anything destructive with someone's mailbox.

## Problem

A job search creates a lot of similar mail. Boards confirm that an application was sent. Applicant-tracking systems send "thank you for applying" messages that are sometimes acknowledgements and sometimes rejections. A week later it is hard to see which roles are still open and which ones deserve a follow-up.

I wanted one row per company and role, a status I could trust, and a reminder when an application had been quiet. I did not want a tool that could send mail, archive it, or delete it by mistake.

## Constraints

- The mailbox is private. The repository is public, so it cannot contain keys, tokens, or real messages.
- Gmail access is read-only plus the compose scope, and compose is used only to create drafts.
- Re-running the tool should not call the model again for a message it has already classified.
- Tests cannot use the network.

## Approach

The pipeline is a straight line:

1. Search Gmail since a date.
2. Drop alerts, suggestions, and one-time-code mail before any model call.
3. Use deterministic sender and subject rules where the pattern is stable.
4. Send Greenhouse, Ashby, Workday, recruiter, and ambiguous mail to Claude, with the body truncated.
5. Cache the result by Gmail message id in sqlite.
6. Merge into applications and upsert a Google Sheet, preserving the Notes column.
7. Draft follow-ups for `applied` rows that have been quiet for 10 days, and do not draft the same application again within 7 days.

`backfill --since` loads history. `sync` continues from the last successful run. `followups --dry-run` shows drafts without creating them.

## Rules plus model

The useful finding from reading this kind of mail is that the subject is a poor signal. These subjects show up on rejections:

- Thank you for applying
- Important information about your application
- Update on your application
- Thank you for your interest

Greenhouse, Ashby, and Workday do this often. A rule that mapped "thank you" to `applied` would be wrong in a way that is hard to notice, because the sheet would look cheerful.

So the rules layer extracts company and role when the pattern is reliable, and a separate body check looks for rejection, interview, and "please complete this" language. Status is not taken from the subject.

Local rules are enough for the boring confirmations: ZipRecruiter's "your application is complete", LinkedIn's "your application was sent", Handshake's "application sent", Indeed's application subject, Workable and CareerPlug confirmations, and the owner's own sent mail (`{Role} application — {Name}`). If the body of one of those contradicts the template, it goes to the model instead of being forced to `applied`.

Workday is a special case for the company name. The employer is often only the local part of the From address (`acme@myworkday.com`), while the status is still in the body, so the address supplies a hint and the model supplies the status.

If the model still answers `applied` and the body contains a clear rejection phrase, the body wins. That guard is there because the mistake it prevents is the one this project exists to catch.

Missing roles are not merged into a guessed role. Greenhouse often omits the title. Those messages stay separate per thread until a message on that thread names the role. That under-merges sometimes. It does not silently combine two jobs at the same company.

## Testing

The tests are the QA part of the project.

- Every sender pattern above has a synthetic fixture. The employers are made up.
- The friendly-subject / rejection-body cases are fixtures, not anecdotes. A stub model that naively returns `applied` still comes out as `rejected`.
- Merge tests cover latest-status-wins, two roles at one company, suffix normalization (`Labs, Inc.`), and the missing-role cases.
- Follow-up tests cover the 10-day quiet rule, the 7-day draft cooldown, and a dry run that must not create a draft or record one.
- Gmail and Sheets are fakes. Pagination is tested. The Gmail client object has no send method, and a source check fails the build if a send, trash, or modify call shows up.
- Nothing in the suite opens a socket to Google or Anthropic.

That is the same habit I would use on a support or QA ticket: pin the failure with a fixture, then change the code.

## Results

Fill this in after a real backfill. Do not paste message bodies or addresses.

| Metric | Value |
| --- | --- |
| Messages fetched | |
| Dropped as alerts, promos, or OTP | |
| Classified by rules | |
| Classified by the model | |
| Applications on the sheet | |
| Rejections whose subject looked friendly | |
| Follow-up drafts created | |
| Drafts I actually sent myself | |

Notes on what the sheet got wrong, and which rule or prompt change fixed it:

- 

## What I would do next

- A manual "pin this status" column so a correction survives the next sync. Today, status is owned by the mail and Notes is the only user-owned column.
- Stronger thread stitching when a rejection arrives on a new thread and the role is blank.
- A small local review list of low-confidence rows before they overwrite the sheet.

## How to run it

Setup, OAuth, and commands are in the [README](../README.md). The short version: a Desktop OAuth client, Gmail and Sheets APIs enabled, your account as a test user, `.env` filled in, then `job-tracker backfill --since YYYY-MM-DD`.
