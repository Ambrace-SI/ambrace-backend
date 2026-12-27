# Background reports: design

Status: 27 December 2026. Draft 2, revised after three independent
reviews (code, AWS, security). Built under AMBRACE-126 on the memory PR; plan
in `docs/background-reports-plan.md`. The backend and Terraform (plan tasks 1
to 8) are built; nothing is deployed, and the rollout in section 6 has not
started. The web and Android changes are tasks 9 and 10, in their own
repositories.

## 1. Intent

A viva's report is written inside one web request. API Gateway ends a request
at 30 seconds, so the model gets 20 seconds per attempt. That limit, not
quality, is choosing our model: Claude Haiku 5.5 fits, Claude Sonnet 5.6 does
not.

The aim is the best report and the best learner memory we can produce. Time and
model cost may go up. This design moves report writing out of the request, so
the model becomes a setting, and switches that setting to Sonnet 5.6.

## 2. What was measured

Synthetic transcripts only. Fifteen cases, six runs each, same prompt (v8).

| | Haiku 5.5 (today) | Sonnet 5.6 |
|---|---|---|
| Reports with a fault (failed, dropped quote, repeated or wrong concept key) | 11 of 90 | 0 of 90 |
| Same set of stages on every run | 0.63 | 0.74 |
| Same, with secure and extending as one level | 0.63 | 0.85 |
| Time for a 5 / 10 / 15 minute viva | 9 / 14 / 18 s | 18 / 28 / 33 s |
| Model cost for a 5 / 10 / 15 minute viva | about 20 times less | $0.04 / $0.06 / $0.08 |

With today's 20 second limit Sonnet failed 8 of 8 reports on 10 and 15 minute
vivas. Haiku has about 2 seconds to spare on a 15 minute viva.

Not measured: how the written feedback reads to a student, and real (not
synthetic) transcripts.

## 3. Goals, non-goals, anti-goals

Goals
- A report may take up to about two minutes to write without any request
  waiting on it.
- The evaluation model is one setting. Sonnet 5.6 is the default in dev and prod.
- A student who closes the page still gets the report in their history.
- Web and Android clients already in use keep working.

Non-goals
- No change to the prompt, the report contents, the grounding check or how
  memory is written.
- No queue, no status page, no push notification.
- No change to the live viva or the frozen voice engine.

Anti-goals
- Two reports written for one viva, or a report that changes after the student
  has seen it.
- A student left on a spinner with no report and no "try again".
- A public endpoint that can start model calls without a signed-in user.
- Any paid AWS feature.

## 4. Approaches

**A. A second Lambda function that the API starts (chosen).** The API takes the
lease, starts a worker function without waiting for it, and answers "pending".
The worker is the same zip with a plain Python handler, the way
`google_sign_in` is built today. It has no web address, so nothing on the
internet can reach it; who may start it is decided by IAM, and only the runtime
role is given that permission. Cost: one more function and log group, two new
permissions.

**B. The API function starts itself.** No second function, but the Lambda Web
Adapter would turn the event into an HTTP request to a path that the public
API route also reaches. That path would then need its own protection. The
function's timeout would also rise for every route. Rejected: a new public
surface for no saving worth having.

**C. A queue (SQS) or a DynamoDB stream in front of the worker.** Gives
retries and a dead-letter queue. More parts than we need at our scale: the
student's own page already asks again, which is our retry. Rejected for now.

**D. Stay in the request and keep Haiku.** No work, but it rules out Sonnet and
leaves long vivas two seconds from failing. Rejected.

## 5. How it works

### 5.1 Flow

1. The browser ends the viva and saves the transcript (`conclude-viva`), as today.
2. The browser calls `POST /viva/{id}/feedback`, as today.
3. The API finds no report and no live lease. It checks the transcript exists
   (409 if not, as today), writes a short **queued lease** (20 seconds) on the
   session, starts the worker with `{user_id, session_id, lease}`, and answers
   `{"status": "pending"}`.
4. The worker starts. It stops at once if the account's deletion has begun:
   the request checked the account, but the worker runs later. It then reads
   the session and continues only if there is no report and the lease is
   exactly the one it was given. It replaces it with a **run lease**
   (130 seconds) with a conditional write. This is the claim: a duplicate or
   late start carries the old lease, finds a different one, and stops without
   raising. A write conflict alone is not that (a rename changes the revision
   too), so the worker reads again and retries the claim, three times at most.
5. The worker does what the request does today: read the transcript, recall
   memory, call the model, check against the transcript, save the report, pass
   a set viva's result on, update memory. Just before the model call it checks
   the account once more, so a transcript is never sent to the model after
   deletion has begun. If that check cannot be made, the model is not called.
6. The browser keeps calling `POST /viva/{id}/feedback` until it answers
   `"ready"`.

The response shape does not change. `pending` already exists and both clients
already ask again on it.

### 5.2 States

State stays derived from what is stored on the session, with one new field.

| Stored | Meaning | `POST /feedback` answers |
|---|---|---|
| `feedback` set | ready | `ready`, and retries result and memory hand-off as today |
| `feedback_lease_until` in the future | queued or running | `pending` |
| `feedback_failed_at` set, under 150 seconds old | the last run failed | 503, and clears the field |
| none of these | not started, or a run died | takes a queued lease, starts the worker, `pending` |

Clearing `feedback_failed_at` when it is reported is what lets "Try again"
work with the clients as they are: the 503 shows the button, and the next call
starts a fresh run. Three details:
- If the clear loses a conditional write to another poll, the call still
  answers 503. The conflict must never reach the route, because both clients
  read a 409 as "no transcript", which has no retry.
- An older `feedback_failed_at` counts as "none of these". A student who left
  and comes back later gets a fresh run, not a stale error.
- With two pages open on one viva, the second page's next poll starts the new
  run by itself. That is harmless.

### 5.3 Failures

| What goes wrong | What happens |
|---|---|
| The worker cannot be started | The lease is released and the call answers 503. |
| The start is lost or delayed | The queued lease runs out after 20 seconds and the next poll starts it again. |
| The model fails or the report cannot be grounded | The worker sets `feedback_failed_at`, releases the lease, logs counts only. The next poll answers 503. |
| Anything else fails after the claim (a storage error, say) | The worker sets `feedback_failed_at` and releases the lease, as for a model failure. If storage is still down, the run lease running out is the fallback. |
| The worker crashes or times out | The run lease runs out and the next poll starts a new run. |
| The session is renamed while the worker claims it | The worker reads again and retries the claim. |
| Account deletion begins before or during the run | The worker stops before the model call and releases the lease with no failure mark. If deletion begins while the model call is in flight, the call is not aborted, and every write after it refuses a closed account. |
| The same start is delivered twice | The second finds a changed lease and stops. |
| The viva is deleted while the report is being written | The save finds no session; the worker stops and writes nothing to memory. |
| The worker finds no transcript | It releases the lease and does not set `feedback_failed_at`. The next poll answers 409, as today. |
| `REPORT_WORKER_FUNCTION` is missing on Lambda | 503. Never run in-process there: Lambda freezes the function once the response is sent. |

What Lambda itself retries is narrow. A run that times out or crashes is
retried twice, after one and two minutes. A start that Lambda could not run
because of throttling or a fault of its own can be redelivered for up to six
hours, and any start can arrive twice. The claim in step 4 makes every such
delivery stop at once. The worker catches its own errors and returns normally,
so Lambda does not retry those: for a failed run, the retry is the student's
next request. A student who has left gets the report when they next open it,
not before. That is a best-effort guarantee, and it is the one we chose.

### 5.4 Time budget

| | Today | Proposed |
|---|---|---|
| Model timeout per attempt | 20 s | 50 s |
| Attempts | 2 | 2 |
| Whole evaluation | 24 s | 105 s |
| Function timeout | 30 s (API) | 120 s (worker); API stays 30 s |
| Lease | 40 s | 20 s queued, then 130 s running |
| Client waits | 50 s | 150 s |

The slowest measured Sonnet report was 35 seconds, so one attempt has room and
a second attempt still fits. The second attempt is for a provider error or a
timeout only: a report that fails the transcript check is not evaluated again
in the same run. The 105 second deadline leaves 15 seconds of the worker's 120
for storage reads and writes; that margin has not been tested under
throttling.

### 5.5 What changes

Backend (`ambrace-backend`)
- `app/services/viva_feedback_service.py`: split `generate` into "start or
  report status" (API) and "write the report" (worker). The lease fencing in
  `_save` stays.
- `app/db/models.py`: `feedback_failed_at` on the session.
- `app/interfaces/`: a small "report starter" protocol with two
  implementations: start the worker Lambda (boto3, `InvocationType="Event"`),
  and run in-process for local development and tests.
- `app/report_worker.py`: the handler.
- `app/evaluation/models.py`: the per-attempt timeout becomes an argument.
  The whole-evaluation deadline and the lease are constants in
  `viva_feedback_service.py`. `app/api/deps.py` builds the evaluator.
- `app/core/config.py`, `infra/app/variables.tf`, `README.md`:
  `EVALUATION_MODEL` default becomes `anthropic:claude-sonnet-5-6`; new
  `REPORT_WORKER_FUNCTION`.
- `app/api/v1/viva.py` and `app/api/deps.py`: the feedback route's rate limit
  (see 5.6).

Infrastructure
- `infra/app`: the worker function `ambrace-<env>-report-worker` (same zip,
  Python handler, no web adapter, 512 MB, 120 s) and its log group with
  retention. It gets the API function's application settings, without the
  Lambda Web Adapter variables (`AWS_LAMBDA_EXEC_WRAPPER`, `PORT`,
  `AWS_LWA_*`): with those it cannot start.
- The runtime role gets `lambda:InvokeFunction` on the worker, and
  `logs:CreateLogStream` and `logs:PutLogEvents` on the worker's log group.
  Without the second, the worker runs but its logs are dropped.
- `infra/bootstrap`: the runtime boundary must allow `lambda:InvokeFunction`
  on the worker function only. An administrator applies bootstrap by hand, per
  account, before the app. If the app goes first, the apply succeeds and every
  report answers 503.
- `infra/app`: raise the API throttle (see 5.6).

Web and Android
- Wait longer and ask less often: wait 10 seconds, then ask every 5 seconds,
  for up to 150 seconds (`use-viva-result.ts` in both; not part of the frozen
  engine).
- A 429 on a poll is asked again after a pause, not shown as failed.
- Copy on the waiting screen: say it can take about a minute.
- Android gets this by over-the-air update. Until a phone has it, a report
  slower than 50 seconds shows "Try again", and pressing it picks the same
  run up.

### 5.6 Polling load and rate limits

Today a report is one held request. With this design every student asks again
until it is ready, so three limits matter. Both clients show "Try again" on a
429 today, even when the run is healthy.

| Limit | Today | Problem | Proposal |
|---|---|---|---|
| Feedback route, in the app | 10 a minute per IP address | A client in use today asks every 2 seconds (30 a minute) and would be cut off after 20 seconds. A class shares one address. | Count per signed-in user, 90 a minute: room for two unchanged clients on one account. |
| Whole API, at API Gateway | 20 requests a second, burst 40 | A class of 40 on unchanged clients is 20 a second of polls alone. Past the limit every route gets a 429, including saving a transcript. | Raise to 50 a second, burst 100 (free). New clients ask every 5 seconds: 40 students is 8 a second. |
| Sessions table | 5 read units | A poll is two reads (account check, then session). 40 students on new clients is about 16 a second for under a minute. | Raise to 15 read units (20 with the memory table, inside the 25 free units an account may have). New clients then run at about the table's rate; unchanged clients (40 a second) draw on the burst allowance, which lasts about 3 minutes. Still to be checked with a load test in dev, not assumed. |

Notes for the builder:
- The app's limit is kept in memory, so it is per Lambda instance and
  approximate. The API Gateway throttle is the only limit that holds across
  instances.
- Counting per user needs the auth dependency (`get_active_user`) to store the
  verified user id on `request.state`. The limit key reads it and falls back to
  the address. Never parse the token inside the key function.
- The limit change ships in the same backend deploy as the background flow,
  before any client change.
- This touches rate limits, so the build runs the `security-auditor` skill.

### 5.7 Privacy and cost

- The start message carries two ids and a timestamp. Never the transcript.
- Logs stay as they are: event names, counts and error types only.
- AWS: one more Lambda and log group. A 35 second run at 512 MB is about
  18 GB-seconds. The free tier is 400,000 GB-seconds a month, shared with the
  API function, so this is expected to stay inside it at our volume; it is
  not guaranteed. Polling also adds API requests and log lines. No queue, no
  new table.
- Model: about $0.04 to $0.08 a report on Sonnet 5.6 (measured), against
  roughly $0.002 to $0.004 on Haiku 5.5 (from the price ratio, not measured).
- Spend has no cap per viva or per day, as today, and each report now costs
  about 20 times more. A signed-in account can start a viva 5 times a minute
  and post any transcript; a run that always fails costs two attempts on every
  "Try again". Backstop: a monthly spend limit, which Anthropic sets on a
  workspace, not on a key. Use one workspace and key for prod and another for
  dev, each with its own limit, set in the Anthropic console.

## 6. Rollout

1. Build behind the existing flow: off Lambda, when `REPORT_WORKER_FUNCTION`
   is not set, reports run in-process as a background task (local development
   and tests only).
2. Dev: apply bootstrap, then the app, still on Haiku. Check a report end to
   end, the failure paths in 5.3, and deletion during a run.
3. Dev: switch `EVALUATION_MODEL` to Sonnet 5.6. Run 5, 10 and 15 minute vivas.
   Read a few Haiku and Sonnet reports side by side.
4. Publish the web app and the Android update with the longer wait.
5. Prod: an administrator applies bootstrap for the prod account first, then
   the app through `release` with the usual approval. Write one report before
   telling anyone.

Going back is one setting: `EVALUATION_MODEL` to Haiku. The background flow
works with either model.

## 7. Calls I made, for you to check

- A second function, not a queue (section 4).
- The worker uses the API function's role, so it also holds that role's
  Cognito administration and Google-linking permissions, which writing a
  report never needs. A separate role is tighter and is about thirty more
  lines of Terraform. To be done before prod.
- Effort stays `low` for Sonnet. That is the only setting measured.
- Failed runs are not retried by the server, unless a second page is still
  polling. The student presses "Try again".
- Rate limit per user at 90 a minute on this one route, and the API throttle
  raised to 50 a second.
- No reserved concurrency for the worker: it shares the account's pool.

## 8. Open

- The Lambda concurrency quota in the dev and prod accounts was not read (the
  AWS connection had expired). Each worker holds one slot for up to 35
  seconds. If the quota is low, a class finishing together could slow the API.
  Check `aws lambda get-account-settings` in both accounts; a quota increase
  is free.
- The sessions table has 15 read units (it had 5, which 40 students on
  today's clients would have outrun in about 43 seconds). The burst allowance
  holds at most 300 seconds of unused capacity (about 4,500 reads) and is
  shared with every other read. 40 students on today's clients (a poll every
  2 seconds, two reads each) draw 40 a second and would use it up in about
  3 minutes; on the new clients the draw is 16 a second, about the table's
  rate. This is arithmetic, not a measurement: a load test of one class, and
  of two classes back to back, is still a gate for prod. Whether the 25 free
  units apply to these accounts has not been confirmed.
- The measurements in section 2 cannot be reproduced from this repository: the
  five held-out cases and the scoring scripts are not committed, and
  `scripts/eval_reports.py` overwrites repeated runs. 90 runs with no fault
  does not show a fault rate of zero, and steadier stages are not the same as
  correct ones.
- Whether Sonnet's written feedback reads better to a student has not been
  judged. Step 3 of the rollout is where you read it.
- Sonnet rates "said it wrongly, then corrected themself" as secure; I would
  call it building. That is a prompt rule to settle whichever model runs.
- Sonnet 5.6 can decline a request (a refusal). Today that counts as a failed
  attempt. It did not happen in 90 runs.
