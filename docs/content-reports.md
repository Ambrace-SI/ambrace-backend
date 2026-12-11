# Reports of what Ambrace said (AMBRACE-114)

Google Play's AI-generated content policy asks apps that generate content with
AI to let people report or flag it without leaving the app, and to use those
reports to improve moderation. Ambrace's live examiner talks to students aged
about 10 to 17, and the feedback report is written by a model too. A student
who hears something wrong, unkind or worrying can say so from the live screen
or from the report, in two taps.

## The contract

`POST /api/v1/viva/{session_id}/report-problem`, signed in.

```json
{ "reason": "wrong", "where": "live", "note": "optional, up to 500 characters", "at_seconds": 95 }
```

| Field | Values |
|---|---|
| `reason` | `wrong` (got something wrong), `inappropriate` (rude or unkind), `unsafe` (made me uncomfortable), `other` |
| `where` | `live` (during the viva) or `report` (the written feedback) |
| `note` | Optional. Trimmed; control characters removed; blank means none. |
| `at_seconds` | Optional, 0 to 3600: how far into the viva, sent from the live screen. |

| Answer | Meaning |
|---|---|
| `201 {"status": "received"}` | Kept. |
| `404` | Not this student's session, or no such session (the same answer for both). |
| `422` | A field is missing or out of range, or an unknown field was sent. |
| `429` | This session already has 5 reports, or more than 10 were sent in a minute. |
| `401` `ACCOUNT_DELETED` | The account was deleted; nothing was kept. |
| `503` | Storage was unavailable; retry. |

## What is kept, and what is not

One item per report, beside the viva it is about:

| Key | Attributes |
|---|---|
| `USER#<uid>` / `FLAG#<session_id>#<time>#<random>` | `session_id`, `reason`, `where`, `created_at`, and `note` and `at_seconds` when given |

- No copy of the transcript. The reviewer reads the session
  (`SESSION#<sid>`) and its transcript (`TRANSCRIPT#<sid>`) from the same
  partition. A viva left before it ended has no saved transcript; its report
  still says when (`at_seconds`) and what kind of problem it was.
- The note is the student's own words and may name them. It is stored, never
  logged, never sent to analytics, and shown to no educator.
- It is written in one transaction with two checks: the session exists under
  this student, and the account is not deleted. So a report never points at
  someone else's viva and never outlives a deleted account.
- Deleting the account deletes the reports with the rest of `USER#<uid>`
  (AMBRACE-109; `tests/test_account_deletion.py`).

## How a report reaches a person

1. The backend logs one line, with nothing personal in it:
   `event=ai_content_reported reason=unsafe where=live session_id=<sid>`.
2. A CloudWatch metric filter counts those lines, and an alarm emails
   `content_report_alert_email` (a Terraform variable; empty means no email)
   within five minutes (`infra/app/content_reports.tf`). AWS first emails a
   confirmation link to that address.
3. To read it: in CloudWatch Logs Insights on `/aws/lambda/ambrace-<env>-backend`,

   ```
   fields @timestamp, @message | filter @message like /ai_content_reported/ | sort @timestamp desc
   ```

   then in the DynamoDB console scan `ambrace-<env>-sessions` with the filter
   `sk` begins with `FLAG#<session_id>`. The item's `pk` is the student; read
   `SESSION#<sid>` and `TRANSCRIPT#<sid>` in that partition, and around
   `at_seconds` for a live report.
4. Act: a pattern of wrong facts goes into the examiner's instructions or the
   curriculum; anything unsafe is a prompt and safety-setting fix first.

A scan reads the whole table. That is fine for a few hundred students; past
that, a reports partition or an index becomes worth its cost.

## Limits

- At most 5 reports per session (`429`).
- At most 10 a minute from one address, across all sessions (`429`). Like
  every limit in this API it is held in each Lambda instance's memory, so it
  slows a flood rather than stopping it; API Gateway's throttle is the hard
  ceiling. Without the shared scope slowapi would count each session's URL
  apart.
