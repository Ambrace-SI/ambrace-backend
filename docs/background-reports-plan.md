# Background Reports Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Write a viva's report in a worker Lambda instead of inside the web request, so the evaluation model is a setting, and make Claude Sonnet 5.6 the default.

**Architecture:** `POST /viva/{id}/feedback` takes a short queued lease, starts a worker function with `{user_id, session_id, lease}` and answers `pending`. The worker claims the lease, does what the request does today, and saves the report or a failure mark. State stays derived from the session item. No queue, no new table.

**Tech Stack:** Python 3.13, FastAPI, pydantic v2, boto3, slowapi, moto, pytest (sync tests with `asyncio.run`), Terraform; TypeScript and Vitest/Jest for the two clients.

**Spec:** `docs/background-reports-design.md` (draft 2). Read it first. Section numbers below refer to it.

**Ticket and branches:** AMBRACE-126. Backend tasks 1 to 8 go on the existing branch `Ambrace-126-student-memory` (PR 41). The web and Android tasks (9, 10) are in other repositories, so each needs its own branch `Ambrace-126-background-reports` from that repository's latest `origin/master` and its own PR. Do not commit or push until Kaushal asks; stage files by name.

## Global Constraints

- Privacy: never log transcripts, prompts, names, quotes or user ids. Log event names, counts and error types only. The start message holds two ids and a timestamp.
- No paid AWS feature: no SQS, Secrets Manager, customer KMS, VPC, PITR.
- Every log group has `retention_in_days`. App roles attach `ambrace-<env>-runtime-boundary`.
- The response shape of `POST /viva/{id}/feedback` does not change: `{"status": "ready" | "pending", "feedback": ...}`, 409 for no transcript, 503 for a failed attempt.
- A `SessionConflict` must never reach the feedback route as a 409: both clients read 409 as "no transcript", which has no retry.
- Constants, exact: queued lease 20 s, run lease 130 s, model timeout per attempt 50 s, attempts 2, whole evaluation 105 s, worker function timeout 120 s, failure mark visible for 150 s, client wait 150 s.
- Worker function name: `ambrace-<env>-report-worker`. Setting name: `REPORT_WORKER_FUNCTION`.
- Rate limit on the feedback route: `90/minute` per signed-in user. API throttle: 50 a second, burst 100.
- Do not change the prompt, the grounding check, how memory is written, or any frozen voice-engine file.
- Checks before calling a task done: `uv run ruff format --check .`, `uv run ruff check .`, `uv run mypy app`, `uv run pytest -q`.
- Tasks that touch the rate limit (Task 5) run the `security-auditor` skill. Terraform tasks use the `terraform-aws-change` skill.

## Review Focus

Inputs the design implies that are most likely to bite; each has a test in the task named.

1. The lease is compared for equality after a round trip through JSON and DynamoDB. A lease that loses microseconds or its timezone never matches and no report is ever written. (Task 2, moto test.)
2. Two polls both see a fresh `feedback_failed_at`. One clears it; the other's write conflicts. Both must answer 503, neither 409. (Task 2.)
3. A start delivered twice, or after the run lease is taken. The second must stop without calling the model. (Task 2.)
4. The viva is deleted between the claim and the save. The worker must return normally and write nothing to memory. (Task 2.)
5. An unchanged client polling every 2 seconds for 50 seconds (25 calls) must never get a 429. (Task 5.)

---

### Task 1: Session field and time constants

**Files:**
- Modify: `app/db/models.py`
- Modify: `app/services/viva_feedback_service.py`
- Modify: `app/evaluation/models.py`
- Test: `tests/test_viva_feedback_service.py`, `tests/test_evaluation_agent.py`

**Interfaces:**
- Produces: `VivaSession.feedback_failed_at: datetime.datetime | None = None`; in `viva_feedback_service`: `QUEUED_LEASE = timedelta(seconds=20)`, `RUN_LEASE = timedelta(seconds=130)`, `FAILURE_VISIBLE = timedelta(seconds=150)`, `EVALUATION_DEADLINE_SECONDS = 105`; in `evaluation.models`: `REQUEST_TIMEOUT_SECONDS = 50`. `LEASE` is removed in Task 2.

- [ ] **Step 1: Write failing tests**: `test_a_session_stores_and_reloads_feedback_failed_at` (save through `SessionRepository` on moto, reload, equal to the microsecond); `test_the_model_timeout_fits_inside_the_evaluation_deadline` (`2 * REQUEST_TIMEOUT_SECONDS <= EVALUATION_DEADLINE_SECONDS` and `EVALUATION_DEADLINE_SECONDS < RUN_LEASE.total_seconds() - 10`).
- [ ] **Step 2: Run them, expect FAIL.**
- [ ] **Step 3: Add the field and constants.** The timeout stays a constant in `app/evaluation/models.py`; the design's "becomes an argument" is not built. Update the comments beside each to say reports are written by a worker, not inside the request. `REQUEST_TIMEOUT_SECONDS` has no user outside `app/evaluation/models.py`.
- [ ] **Step 4: Run the full suite, expect PASS.**

### Task 2: Split the service into "start" and "write"

**Files:**
- Create: `app/interfaces/report_starter.py`
- Modify: `app/services/viva_feedback_service.py`
- Test: `tests/test_viva_feedback_service.py`, `tests/test_assignment_api.py`, `tests/test_class_insight_api.py`

**Interfaces:**
- Produces, in `app/interfaces/report_starter.py`:
  - `class ReportStartFailed(Exception)`
  - `class ReportStarter(Protocol): async def start(self, user_id: str, session_id: str, lease: datetime.datetime) -> None`
- Produces, on `VivaFeedbackService`:
  - `__init__(..., starter: ReportStarter | None = None)` (keyword, last).
  - `async def generate(self, session_id: str, user_id: str) -> dict`: status or start. Never calls the model.
  - `async def write(self, session_id: str, user_id: str, lease: datetime.datetime) -> None`: the worker's entry. Never raises.

`generate`, in this order (design 5.2):
1. Not completed: `FeedbackUnavailable`.
2. `feedback` set: pass the result on, remember, answer `ready` (unchanged).
3. `feedback_lease_until` in the future: `pending`.
4. `feedback_failed_at` set and younger than `FAILURE_VISIBLE`: clear it with `update_session`, swallow `SessionConflict`, raise `FeedbackFailed`.
5. No transcript: `FeedbackUnavailable`.
6. Set `feedback_lease_until = now + QUEUED_LEASE` and `feedback_failed_at = None`; on `SessionConflict` answer from the winner's stored state as today.
7. `await starter.start(user_id, session_id, lease)`. On any exception: release the lease if it is still ours, log `event=viva_feedback_start_failed error_type=...`, raise `FeedbackFailed`.
8. Answer `pending`.

`write`, in this order (design 5.1 step 4 and 5.3):
1. Load the session; `SessionNotFound`: return.
2. `feedback` set, or `feedback_lease_until != lease`: return.
3. Claim: set `feedback_lease_until = now + RUN_LEASE`, `update_session`; `SessionConflict`: return.
4. No transcript: release the lease without a failure mark; return.
5. Recall memory, evaluate, apply memory: the existing code, moved.
6. Evaluation failed: `_save(..., feedback=None, failed=True)` sets `feedback_failed_at = utc_now()`.
7. Otherwise `_save`, pass the result on, remember. `_save` keeps its fencing on the lease value; give it the run lease.
8. Any exception from steps 1 to 7 (including `SessionNotFound` and `AccountClosed` from a save): log `event=viva_feedback_write_stopped error_type=...` and return.

- [ ] **Step 1: Write failing tests.** A `FakeStarter` records calls; `starter.fail = True` makes it raise. Use the file's existing moto fixtures. Names and assertions:
  - `test_the_first_call_starts_the_worker_and_answers_pending`: status `pending`; one start call whose lease equals the stored `feedback_lease_until`; evaluator not called.
  - `test_a_call_during_a_live_lease_starts_nothing`
  - `test_write_saves_the_report_and_a_later_call_is_ready`: call `generate`, then `write` with the recorded lease, then `generate` answers `ready` with the report; memory `record` called once.
  - `test_the_lease_survives_the_store_round_trip` (Review Focus 1): the lease read back from moto, serialised with `isoformat()` and parsed with `datetime.fromisoformat`, makes `write` proceed.
  - `test_write_with_a_stale_lease_does_nothing` (Review Focus 3): second `write` with the first lease after the claim; evaluator called once in all.
  - `test_write_marks_a_failed_evaluation_and_the_next_call_answers_503_once`: after it, a further `generate` starts a new run.
  - `test_two_calls_after_a_failure_both_answer_503` (Review Focus 2): make `update_session` raise `SessionConflict` on the clear; `FeedbackFailed` raised, not `SessionConflict`.
  - `test_an_old_failure_mark_starts_a_fresh_run`: `feedback_failed_at` 151 s ago.
  - `test_no_transcript_answers_409_and_starts_nothing`
  - `test_write_without_a_transcript_releases_the_lease_and_leaves_no_failure_mark`
  - `test_a_start_that_fails_releases_the_lease_and_answers_503`
  - `test_write_after_the_viva_is_deleted_returns_and_remembers_nothing` (Review Focus 4): delete the session item between claim and save (evaluator side effect); no exception; memory `record` not called.
  - `test_an_expired_run_lease_lets_the_next_call_start_again`
- [ ] **Step 2: Run them, expect FAIL.**
- [ ] **Step 3: Implement.** Rewrite the module docstring to describe the two halves and the three stored states. Then update the existing tests:
  - Tests that assumed `generate` writes the report now call `generate` then `write`.
  - `test_losing_the_lease_race_returns_the_winners_state` now reads the transcript before the lease write: give its store a transcript and drop `store.get.assert_not_awaited()`.
  - `tests/test_assignment_api.py` and `tests/test_class_insight_api.py` drive the route over HTTP and expect the first POST to be `ready`. In both `world` fixtures give the service a test starter whose `start` awaits `service.write(session_id, user_id, lease)` inline, and make `conclude()` / `finish()` POST feedback twice and return the second response. Do not use a background task under `TestClient`: it is cancelled when the request's event loop closes.
- [ ] **Step 4: Run the full suite, expect PASS.**

### Task 3: Starters, worker handler and wiring

**Files:**
- Create: `app/services/report_starters.py`, `app/report_worker.py`
- Modify: `app/core/config.py`, `app/api/deps.py`
- Test: `tests/test_report_worker.py` (new)

**Interfaces:**
- Consumes: `ReportStarter`, `ReportStartFailed`, `VivaFeedbackService.write` (Task 2).
- Produces:
  - `settings.REPORT_WORKER_FUNCTION: str = ""`.
  - `class LambdaReportStarter` with `__init__(self, function_name: str, client)` and `start(...)`: `client.invoke(FunctionName=..., InvocationType="Event", Payload=json bytes of {"user_id", "session_id", "lease": lease.isoformat()})` through `asyncio.to_thread`; a response `StatusCode` other than 202 or any client error raises `ReportStartFailed`.
  - `class InProcessReportStarter` with `__init__(self, write: Callable[[str, str, datetime], Awaitable[None]])`: `start` schedules `write(session_id, user_id, lease)` (the order `VivaFeedbackService.write` takes, not the order `start` takes) with `asyncio.create_task` and keeps a reference until it finishes.
  - `class NoReportStarter`: `start` raises `ReportStartFailed`.
  - `app.api.deps.build_feedback_service(starter: ReportStarter | None) -> VivaFeedbackService` (async): the construction now inside `get_viva_feedback_service`, shared with the worker.
  - `app.api.deps.get_report_starter() -> ReportStarter`: `LambdaReportStarter` when `REPORT_WORKER_FUNCTION` is set; else `NoReportStarter` when the environment variable `AWS_LAMBDA_FUNCTION_NAME` is set; else `InProcessReportStarter` (local development), given a function that awaits `build_feedback_service(None)` and then that service's `write`.
  - `app.report_worker.handler(event: dict, context: object) -> None`: validates the three fields, `asyncio.run`s `build_feedback_service(None)` then `write`. A malformed event is logged (`event=report_worker_bad_event`) and dropped. It never raises.

- [ ] **Step 1: Write failing tests**:
  - `test_the_lambda_starter_sends_ids_and_the_lease_only`: stub client; payload keys are exactly `user_id`, `session_id`, `lease`; `InvocationType == "Event"`.
  - `test_the_lambda_starter_raises_when_the_invoke_is_refused`: client raises `botocore.exceptions.ClientError`; and a `StatusCode` of 500.
  - `test_on_lambda_without_a_worker_the_starter_refuses`: monkeypatch `AWS_LAMBDA_FUNCTION_NAME`, empty setting: `get_report_starter()` is `NoReportStarter`.
  - `test_the_in_process_starter_runs_the_write`: await the scheduled task; the fake `write` received the session id, the user id and the lease, in that order.
  - `test_the_handler_writes_the_report_end_to_end`: moto table named `settings.DYNAMODB_TABLE_NAME` with `app.db.database.get_repository.cache_clear()` before and after, completed session with transcript and a queued lease, stub evaluator through `get_evaluator` monkeypatch; after `handler(event, None)` the stored session has `feedback`.
  - `test_the_handler_drops_a_malformed_event`: `handler({"session_id": 1}, None)` returns `None`, no exception.
- [ ] **Step 2: Run them, expect FAIL.**
- [ ] **Step 3: Implement.** The boto3 Lambda client is built once per process with the region from the environment and `Config(retries={"max_attempts": 2}, connect_timeout=2, read_timeout=5)`.
- [ ] **Step 4: Run the full suite, expect PASS.** Then locally (moto DynamoDB + `uvicorn`): conclude a viva with a written transcript, call feedback until `ready`.

### Task 4: Default model

**Files:**
- Modify: `app/core/config.py`, `infra/app/variables.tf`, `infra/app/dev.tfvars`, `README.md`

- [ ] **Step 1:** Add `evaluation_model = "anthropic:claude-haiku-5-5"` to `infra/app/dev.tfvars`, so the first dev deploy tests the background flow on the model we know. Rollout step 4 removes the line. Change the `EVALUATION_MODEL` default to `anthropic:claude-sonnet-5-6` in all three, and the README lines that describe the model, the 20 second limit and "within a request".
- [ ] **Step 2:** `uv run pytest -q`; fix any test that pins the old default string.

### Task 5: Rate limit per signed-in user

**Files:**
- Modify: `app/api/deps.py`, `app/api/v1/viva.py`
- Test: `tests/test_viva_feedback_service.py` (route tests at the end of the file)

**Interfaces:**
- Produces: `get_active_user` takes `request: Request` and sets `request.state.user_id = user.user_id` before returning. In `viva.py`: `def _user_or_address(request: Request) -> str` returns `request.state.user_id` when present, else `get_remote_address(request)`; the feedback route uses `@limiter.limit("90/minute", key_func=_user_or_address)`.

- [ ] **Step 1: Invoke the `security-auditor` skill** and keep its checklist open for this task.
- [ ] **Step 2: Write failing tests.** Each test calls `app.api.v1.viva.limiter.reset()` before and after (the counter is in process memory and would leak into other tests). Override `get_viva_feedback_service` with a fake whose `generate` answers `pending`; switch user by overriding `get_current_user` with another `user_id`.
  - `test_twenty_five_polls_in_a_row_are_never_rate_limited` (Review Focus 5): 25 POSTs, all 200.
  - `test_the_feedback_limit_is_counted_per_user_not_per_address`: user A makes 90 calls, call 91 is 429; user B from the same address still gets 200.
  - `test_the_limit_key_never_reads_the_token`: with no `request.state.user_id`, the key is the remote address.
- [ ] **Step 3: Run them, expect FAIL.**
- [ ] **Step 4: Implement.** Never parse the bearer token in the key function.
- [ ] **Step 5: Run the full suite, expect PASS.** Record the auditor's findings in the task report.

### Task 6: Terraform, app stack

**Files:**
- Create: `infra/app/report_worker.tf`
- Modify: `infra/app/main.tf`, `infra/app/variables.tf`, `infra/app/tests/app.tftest.hcl`

**Interfaces:**
- Produces: `local.report_worker_function = "${local.name_prefix}-report-worker"`; `local.application_environment` (the API function's settings from `AMBRACE_SSM_PARAMETER_PREFIX` down, plus the native Google merge) used by both functions; the API function adds the five Lambda Web Adapter variables and `REPORT_WORKER_FUNCTION = local.report_worker_function`.

- [ ] **Step 1: Invoke the `terraform-aws-change` skill.**
- [ ] **Step 2: Write `report_worker.tf`**, following `google_sign_in.tf`:
  - `aws_cloudwatch_log_group.report_worker`: `/aws/lambda/${local.report_worker_function}`, `retention_in_days = var.log_retention_in_days`.
  - `aws_lambda_function.report_worker`: same zip and hash, `python3.13`, `arm64`, `handler = "app.report_worker.handler"`, `memory_size = var.lambda_memory_size`, `timeout = 120`, `role = aws_iam_role.lambda_runtime.arn`, no layers, `environment.variables = local.application_environment`, `depends_on` the log group and the same policies and SSM parameters as the API function.
  - `aws_iam_role_policy.lambda_report_worker` on the runtime role: `lambda:InvokeFunction` on the worker's ARN; `logs:CreateLogStream` and `logs:PutLogEvents` on the worker log group's `:*`. Write the worker's ARN as a string built from `local.report_worker_function`, not as `aws_lambda_function.report_worker.arn` (that is a cycle). Add this policy to `depends_on` of both the worker and `aws_lambda_function.backend`.
  - In `app.tftest.hcl` add a run `report_worker_is_wired`: the worker's environment has `DYNAMODB_TABLE_NAME` and no `AWS_LAMBDA_EXEC_WRAPPER`, `PORT` or `AWS_LWA_*` key; the API function's `REPORT_WORKER_FUNCTION` equals the worker's `function_name`, `ambrace-dev-report-worker`; timeout 120; no layers.
- [ ] **Step 3: In `variables.tf`** set the defaults `api_throttling_rate_limit = 50` and `api_throttling_burst_limit = 100`.
- [ ] **Step 4: Verify.** `uv run python scripts/build_lambda.py`, then `terraform fmt -check -recursive`, `terraform validate` and `terraform test` in `infra/app` (`terraform init -backend=false`). Expected: all clean. Do not apply.

### Task 7: Terraform, bootstrap boundary

**Files:**
- Modify: `infra/bootstrap/runtime_boundary.tf`

- [ ] **Step 1:** Add a statement `StartReportWorker`: `lambda:InvokeFunction` on `arn:aws:lambda:${local.aws_region}:${local.account_id}:function:${local.name_prefix}-report-worker` only.
- [ ] **Step 2:** `terraform fmt -check`, `terraform validate` and `terraform test` in `infra/bootstrap`. Do not apply: an administrator applies bootstrap by hand, per account.

### Task 8: Docs and whole-branch checks

**Files:**
- Modify: `README.md`, `docs/background-reports-design.md` (status line), `docs/evaluation-agent-plan.md` only if it states the in-request rule as current.

- [ ] **Step 1:** README: the feedback flow (start, worker, poll), the new setting, the new function, the bootstrap-before-app order for both accounts, and the Anthropic monthly spend limit as a manual console step.
- [ ] **Step 2:** Run all four checks from Global Constraints. Expected: clean, and the test count is higher than 1040.

### Task 9: Web client (`ambrace-webapp`, own branch and PR)

**Files:**
- Modify: `lib/hooks/use-viva-result.ts`, the waiting copy in `Preparing()` in `components/report/viva-report.tsx`
- Test: `tests/prepare-feedback.test.ts`

**Interfaces:**
- Produces: `FIRST_WAIT_MS = 10_000`, `PENDING_WAIT_MS = 5_000`, `MAX_WAIT_MS = 150_000`, `BUSY_WAIT_MS = 10_000`. `prepareFeedback` waits `FIRST_WAIT_MS` after the first `pending`, then `PENDING_WAIT_MS`; on a 429 it waits `BUSY_WAIT_MS` and asks again; it stops as `failed` once `MAX_WAIT_MS` has passed on the clock, answers included. 409 stays `unavailable`; any other error stays `failed`.
- `MAX_REQUESTS` is removed. The loop runs until a deadline `MAX_WAIT_MS` after it started (pending and 429 alike), read from an injected `now`; the last sleep is cut short and one last request is made. `attempts` stays the number of requests made. Replace the existing tests that import `MAX_REQUESTS` or expect 2 000 ms waits.
- The 429 retry covers the app's own rate limit only. A throttle at API Gateway reaches the browser as a network error (no CORS headers) and stays `failed`. Accepted.

- [ ] **Step 1: Write failing tests** with the injected `request` and `sleep`: a 429 forever ends `failed` after 150 000 of sleeps; `pending` then `ready` sleeps 10 000 once; three `pending` sleep 10 000, 5 000, 5 000; a 429 then `ready` is `ready`, not `failed`; `pending` forever ends `failed` after 150 000 of sleeps; 503 is `failed` at once; 409 is `unavailable`.
- [ ] **Step 2: Run, expect FAIL. Implement. Run, expect PASS.**
- [ ] **Step 3:** Waiting copy: "We're preparing your feedback. This usually takes about a minute. You can leave and check back in Your vivas." It must not promise a report is being written. Keep the label "Rewinding your viva" (a test asserts it). Run `npm run lint`, `npm test`; `tests/frozen-engine.test.ts` must pass unchanged.

### Task 10: Android client (`ambrace-mobile`, own branch and PR)

**Files:**
- Modify: `src/lib/hooks/use-viva-result.ts`, the waiting copy in `src/app/(app)/report/[id].tsx`
- Test: `src/lib/hooks/use-viva-result.test.ts`, `src/lib/hooks/use-viva-feedback.test.tsx`

Same interface, constants and tests as Task 9. Do not touch `package.json` scripts (that changes the EAS fingerprint). Verify on the emulator before any commit, per the project rule.

---

## Rollout (after the tasks, each step only when Kaushal asks)

1. Dev: an administrator applies `infra/bootstrap` for the dev account. Then the dev APPLY workflow from the branch. Dev stays on Haiku through `dev.tfvars` (Task 4).
2. Dev checks: one report end to end; a failed run shows "Try again" and recovers; delete during a run; logs appear in the worker's log group; `aws lambda get-account-settings` for the concurrency quota.
3. Dev load check: 40 parallel polls every 2 seconds for a minute against a pending viva; no 429 on `conclude-viva`; DynamoDB shows no throttled reads.
4. Dev on Sonnet: remove the `evaluation_model` line from `dev.tfvars` and APPLY again. Then 5, 10 and 15 minute vivas; read Haiku and Sonnet reports side by side.
5. Publish the web app; ship the Android over-the-air update.
6. Prod: bootstrap by an administrator, then the app through `release`; write one report before telling anyone. Set the Anthropic monthly spend limit.
