# Ambrace Backend

FastAPI service behind the Ambrace AI viva (oral assessment) product. It starts a
viva session, mints a short-lived, constrained Gemini Live token for the browser,
stores the session and its transcript, and writes the student's feedback from
the transcript. It also runs the teacher side: groups, set vivas, results and
the class insight. The browser talks to Gemini directly; this service never
proxies audio.

Ported from the Veenoe prototype, which used Clerk for sign-in; Ambrace uses
Amazon Cognito. Since AMBRACE-91 the live examiner no longer writes the report
or a score: a separate evaluation agent writes feedback, and there is no score.

## How it runs

| Piece | Choice |
|---|---|
| Runtime | AWS Lambda, Python 3.13, arm64, zip package |
| HTTP | API Gateway HTTP API → Lambda Web Adapter → uvicorn |
| Report writing | a second function, `ambrace-<env>-report-worker`: same zip, plain Python handler, no web address, 120 s; only the runtime role may invoke it, and the API starts it |
| Data | DynamoDB, two tables per environment: `ambrace-<env>-sessions` and `ambrace-<env>-memory` (learner records) |
| Secrets | SSM Parameter Store SecureString under `/ambrace/<env>/` |
| Auth | Amazon Cognito access tokens, verified in the app |
| Region | `ap-south-1` (Mumbai), one AWS account per environment |

## Layout

```
app/
  api/            HTTP routes (viva, me, curriculum, groups, assignments)
  core/auth/      Cognito token verification and FastAPI auth dependencies
  core/           settings and SSM runtime configuration
  services/       viva lifecycle, Gemini Live token and prompt, profile, groups,
                  set vivas, class summary, feedback, learner memory, class insight
                  (insights/)
  evaluation/     the feedback agent: one structured model call, then citation checks in code
  interfaces/     protocols the services depend on (LLM client, transcript store,
                  insight generator, learner memory)
  domain/         curriculum, class-insight and learner-record rules
  report_worker.py  handler of the function that writes viva reports
  curriculum/     the catalog (data/), its loader, scope resolution and the
                  topics drawn for a whole-chapter viva
  db/             DynamoDB repositories (sessions, transcripts, profiles, groups,
                  assignments, insights, learner records)
infra/
  bootstrap/      applied once per account by an admin (state, GitHub OIDC, deploy role)
  app/            everything else, applied only by GitHub Actions
scripts/          Lambda packaging, class insight evaluation
tests/            pytest suite (no AWS access needed)
docs/             Gemini Live contract, QA notes, domains and DNS, student memory design
```

## Authentication status

Protected routes require a Cognito **access token** as `Authorization: Bearer …`.
The token's signature, expiry, issuer, `token_use` and `client_id` are checked.

Each environment has its own Cognito user pool (`infra/app/cognito.tf`). People
sign in with an email and password or with Google, and the web app or the
mobile app sends the resulting access token to this API.

- **Two app clients:** `web` for ambrace-webapp (hosted pages, https
  callbacks, code flow with PKCE) and `mobile` for ambrace-mobile. Both are
  public clients (no secret) with SRP for passwords and the same token
  lifetimes. The mobile client has no hosted pages or redirect addresses: the
  app never opens a browser. The API accepts tokens from exactly these two:
  `COGNITO_APP_CLIENT_ID` (web, unchanged) and `COGNITO_MOBILE_APP_CLIENT_ID`.
  The mobile client's id is the `cognito_mobile_app_client_id` output and goes
  into the app's `EXPO_PUBLIC_COGNITO_CLIENT_ID`.
- **Cost:** the pool uses the Lite feature plan (free up to 10,000 monthly
  active users, Google sign-ins included), Cognito's built-in email sender
  (50 emails a day per AWS account) and no MFA text messages.
- **Google credentials:** the deployment creates one SecureString parameter,
  `/ambrace/<env>/google_oauth`, with a placeholder. An operator replaces its
  value with the JSON `{"client_id":"...","client_secret":"..."}` from the
  Google OAuth client and then **runs the deployment again**, which passes the
  values to Cognito. Until then Google sign-in does not work and the deployment
  log shows a warning; email and password sign-in works regardless. A malformed
  value stops the deployment with a clear error. Rotation is the same two steps.
- **One account on the web (AMBRACE-118):** the first time a Google account
  signs in on the web, Cognito's pre sign-up trigger
  (`app/google_sign_in/pre_sign_up.py`, function
  `ambrace-<env>-google-web-link`) links it to the email/password user with
  the same address, if there is one. Only for a verified Gmail address (a
  Google Workspace address cannot be recognised here and still gets its own
  account), and only when that user is confirmed, enabled and has no Google
  account linked. Cognito ends the sign-in that made the link with an error;
  the next one reaches the linked account. If the link cannot be made, or
  Cognito cannot be asked, that sign-in is refused instead of making a second
  user. So for a moment during the first APPLY, after the trigger is attached
  and before its role may read the pool, a first-time Google sign-in on the
  web fails and works when tried again. Every sign-up in the pool passes
  through this trigger. Not covered: signing up with a password for an address
  that already has a Google account still makes a second account.
- **Google sign-in in the Android app (AMBRACE-119):** the app gets a Google ID
  token from Android's own account sheet; no browser opens.
  `POST /api/v1/auth/google` (public, `app/services/google_sign_in_service.py`)
  checks the token and answers with the Cognito user to sign in as: the Google
  account's own web user if it has one, else the email/password user with the
  same verified email (Google is linked to it), else a new user with Google
  linked. Accounts are matched by email only for Gmail and Google Workspace
  addresses, where Google runs the mailbox. Sign-in never deletes or replaces
  a user: an account that is unconfirmed, switched off, waiting for a password
  reset or linked to another Google account is left as it is and answers
  `409`, and the person uses their email and password. Every step can be
  repeated, so a sign-in that failed half way is finished by the next one. The
  app then signs in through Cognito's custom flow, whose three
  Lambda triggers (`app/google_sign_in/triggers.py`, function
  `ambrace-<env>-google-sign-in`) check the token again, that its Google
  account id belongs to that user, and that the user is in normal standing.
  The app asks Google for each token with a fresh nonce and a token is
  accepted for five minutes; it is short-lived, not single-use. The route has
  its own API Gateway throttle (10 requests a second). Only the `mobile` client
  allows the custom flow; the web client and web sign-in are untouched. Switched on per
  environment by `google_android_client_ids` (the Google Cloud OAuth clients
  of type Android, one per app signing key); while that list is empty none of
  it is deployed and the endpoint answers `404`.

When run locally without `COGNITO_USER_POOL_ID` and `COGNITO_APP_CLIENT_ID`, the
API fails closed: `/` and `/health` work, every protected route returns `401`.

## User profile and onboarding

After signing in, the web app asks the student for a few details once and
stores them through this API. The user is always the one in the access token;
a profile cannot be read or written for anyone else.

| Route | Purpose |
|---|---|
| `GET /api/v1/me` | Always `200`. Returns `user_id`, `onboarding_complete` and `profile` (`null` until onboarding is done). |
| `PUT /api/v1/me` | Creates or replaces the profile and returns the same shape. A student may send `subject_ids` (at most 12); leaving it out keeps the saved list. |
| `PATCH /api/v1/me` | Changes only the details sent, one or more of `phone_number`, `preferred_language` and `subject_ids`, and returns the same shape. An app's copy of the profile may be old, so use this, not `PUT`, for a detail that changes on its own. `409` if there is no profile, or if the student is no longer in `expected_class_level`: fetch the profile and ask again. That field is required with `subject_ids` and names the class whose subjects were on screen. |
| `POST /api/v1/me/consent` | Records the consent box for an existing profile and changes nothing else. Send the `account_type` whose sentence was shown and `consent_version`; `409` if the account is no longer of that type. |
| `GET /api/v1/me/learning` | What the user has shown so far, chapter by chapter (see "Student memory"). Optional `?subject_id=`. Their own records only, with no account-type check. |
| `DELETE /api/v1/me` | Deletes the account: `204`. A `503` means "retry". |

Deleting an account (Google Play requires it) removes everything under
`USER#<uid>`, the user's member entries, results and the class insights built
from them in other people's groups, every group a teacher owns, and everything
under `USER#<uid>` in the memory table. After that
it signs the user out of Cognito and deletes the Cognito user (`AdminDeleteUser`,
so it works for Google users too). Data goes first, and each step treats
"already gone" as done, so a second call, or one after a failure part-way,
finishes the job. A `DELETED#<sha256(uid)>` item is written first and kept. With
it, an access token issued before the deletion gets `401 ACCOUNT_DELETED`
everywhere except `DELETE /me` (access tokens are checked offline and stay valid
for up to an hour). That check reads strongly consistently. A request that
was already past it when deletion began is stopped at its writes, by a
condition DynamoDB checks when the write commits, never by timing
(`app/db/account_fence.py`):

- Every write that creates something for the user (starting or concluding a
  viva, saving the profile, joining or creating a group, finishing a set viva,
  writing a learner record) is a transaction that also checks the `DELETED#`
  item is absent.
- Group-side writes (setting a viva, recording a result, saving a class
  insight) check that the group still exists.
- The class insight is derived from several students' reports. Each set viva
  counts the results removed from it (`result_removals`), and an insight is
  saved only if none was removed after it read them; otherwise the request
  gets `503` and a retry builds it from the results that are left.

Two overlapping deletes are safe: one may get `503`, and its retry finishes.
Only counts are logged (`event=account_deleted`).

What a client (web or app) must do:

- Retry on `503` or `504` until the call returns `204`. A large account can take
  more than one 30-second request on the table's small write capacity; each call
  continues where the last one stopped.
- Treat `401` with code `ACCOUNT_DELETED` on any other route as "deletion not
  finished": call `DELETE /api/v1/me` again with the same token, then sign out.
  Until that call returns `204`, the Cognito user may still exist.
- `429` means more than 5 calls a minute; wait and retry.

Before deploying this, apply `infra/bootstrap` (the runtime boundary allows the
two Cognito admin actions), then the app stack.

Profile fields:

- `name`: required, up to 100 characters.
- `phone_number`: required (a WhatsApp number), stored as E.164. A bare
  10-digit number is read as an Indian mobile. Profiles saved before it existed
  load with `null`, and the web app asks for it. Never logged or copied into groups.
- `consent_version`: sent when the person ticks the consent box in onboarding: a
  student that they are 18 or older or that a parent or guardian has agreed, a
  teacher that they are 18 or older. Stored with the server's time
  (`consent_at`) beside the profile, one per account type, so no profile save
  can change it and the first time stands. After a switch between student and
  teacher it is `null` until that side's sentence is agreed to. `null` on older
  profiles, which the apps ask once, through `POST /me/consent`. It is a
  self-declaration: nobody's age or relationship is verified.
- `account_type`: `student` (the default) or `teacher`. `parent` is refused with `422`: it is reserved for a future role with its own permissions. A profile already stored as `parent` still loads with a teacher's permissions (`is_educator`) and can switch to `teacher` at any time.
  - Switching between student and teacher returns `409`, with a message saying what to do first, while anything depends on the current side. A student must have left their groups first; a teacher must have deleted theirs.
  - Saving a profile also updates the copies of the name (and type) that groups keep for their lists.
- `class_level`: a whole number from 5 to 12. Required for a student, refused for a teacher. Their classes belong to their groups.
- `board`: optional, one of `CBSE`, `ICSE`, `STATE_BOARD` or `OTHER`.
- `school_name` and `school_address`: optional.

Unknown fields and control characters are rejected; an address may contain
line breaks. Profiles saved before account types existed read as students.
Responses carry `Cache-Control: no-store`.

The profile is one item in the sessions table (`pk = USER#<id>`,
`sk = PROFILE`), so it needs no extra table, index or permission. The
`/api/v1/viva/start` request is unchanged: the web app passes the name and
class from the profile.

## Curriculum catalog and viva scope

The catalog (classes 5 to 12, NCERT) is JSON under `app/curriculum/data`: one
file per subject, shipped inside the Lambda zip and read into memory on first
use. There is no table and no extra AWS resource. Rebuild it with
`uv run python scripts/build_curriculum.py <source.json>`. IDs are permanent:
`ids.lock` only grows, and a test fails when a locked ID stops resolving.

| Route | What it does |
|---|---|
| `GET /api/v1/me` | For a student, also returns `curriculum`: the `catalog_version` and the subjects of their class. |
| `GET /api/v1/curriculum/classes/{class}` | The `catalog_version` and the subjects of one class (id, name, streams). A student gets these with `GET /me`; this is for a teacher, whose classes belong to their groups. |
| `GET /api/v1/curriculum/{version}/classes/{class}/subjects/{id}` | The chapters and topics of one subject. The address carries the catalog version, so the answer never changes and browsers keep it (`immutable`); any other version is a `404`. |

A viva covers one chapter. Its scope is sent as IDs in `curriculum_scope`
(`subject_id`, `chapter_id`, optional `topic_ids` and `custom_topics`). The
server names everything from the catalog and refuses unknown or retired IDs
with `422`. No topics means the whole chapter: the server then draws a few of
the chapter's topics that fit the viva (3, 6 or 9 for 5, 10 or 15 minutes) and
stores them on the session, so the examiner and the report read the same list.
Topics are drawn only for a subject marked `topics_complete` in its file;
until a subject's real NCERT topics are imported, its chapters are assessed
whole. The real topics come from the syllabus research (one JSON file per
chapter, kept outside this repo): `uv run python scripts/build_curriculum.py
<source.json> <research-dir>` lays them over the subjects the research covers,
retires the loose topics they replace, sets class 11 and 12 streams, and
prints every research file it left out. To update one class of the shipped
catalog and leave the others as they are, use `uv run python
scripts/build_curriculum.py --class 12 <research-dir>`; run it on the catalog
from before that class's research was imported. Chapters CBSE dropped, renamed
or added are listed in `scripts/curriculum_research.py`. The older `curriculum_selection` (one
chapter, names from the client) is still accepted for released apps.

## Groups (teachers)

A teacher (an "educator") creates groups. Students join a group with its six-character code
or link. Joining is the student's consent to share their results with the
group's owner, so an educator can never add a student directly.

Permissions come from relationships, not a global role: the owner of a group
manages it. This leaves room for schools, with organisation admins, later.

| Route | Who | Purpose |
|---|---|---|
| `POST /api/v1/groups` | educator | Create a group (`name`, `class_level`; the class is required for a teacher). |
| `GET /api/v1/groups` | educator | My groups, with member count and join code. |
| `GET /api/v1/groups/{id}` | owner | The group and its roster. |
| `PATCH /api/v1/groups/{id}` | owner | Rename. |
| `DELETE /api/v1/groups/{id}` | owner | Delete the group, its code and every membership. |
| `POST /api/v1/groups/{id}/join-code` | owner | Replace the code. The old code stops working at once. |
| `DELETE /api/v1/groups/{id}/members/{student}` | owner | Remove a student. |
| `GET /api/v1/groups/invite/{code}` | signed in | Preview a group before joining, with `already_member`. 20 per minute. |
| `POST /api/v1/groups/join` | student | Join with `{"code": ...}`. Repeating it changes nothing and returns `already_member: true`. 5 per minute. |
| `GET /api/v1/groups/joined` | student | Groups I belong to. No roster and no code. |
| `DELETE /api/v1/groups/joined/{id}` | student | Leave. |

A group that is missing and a group someone else owns both return `404`, so
ids cannot be probed. Limits are 200 students per group and 50 groups per
educator.

Storage stays in the sessions table with no index:

- `GROUP#<id>/META` holds the group itself.
- `GROUP#<id>/MEMBER#<student>` is one row per student in the group.
- `USER#<owner>/OWNS#<id>` lets an educator list their groups.
- `USER#<student>/MEMBEROF#<id>` lets a student list the groups they joined.
- `JOINCODE#<code>/JOINCODE` finds a group from its code.

Both sides of a relationship are written in one transaction. Transactions are
authorised through the item actions the Lambda already has, plus
`dynamodb:BatchGetItem` and `dynamodb:ConditionCheckItem`.

## Set vivas (assignments)

A group's owner sets a viva for one chapter (with optional topics) and an
optional due day. Students in the group see it and start it. The viva is built
on the server from the assignment, so a student cannot change its scope.

| Route | Who | Purpose |
|---|---|---|
| `POST /api/v1/groups/{id}/assignments` | owner | Set a viva: `curriculum_scope` (one chapter by ID; the group needs a class) or the older `curriculum_selection` (one chapter), and optional `due_on`. The class must match the group's class, if it has one. |
| `GET /api/v1/groups/{id}/assignments` | owner | The group's vivas, newest first, with `completed_count` (current members who finished). |
| `DELETE /api/v1/groups/{id}/assignments/{aid}` | owner | Remove a viva and every result recorded for it. |
| `GET /api/v1/groups/assigned` | student | Vivas set in all my groups: not done first, soonest due first, with the `session_id` of my report once done. |
| `POST /api/v1/groups/{id}/assignments/{aid}/start` | student in the group | Start it. Returns the same answer as `/viva/start`, so the browser's voice engine is unchanged. 5 per minute. |

When the feedback for a viva started from an assignment is written, the
**first** finished attempt is recorded for the owner: the report only, never
the transcript. Later attempts are the student's own practice. Nothing is
recorded once the viva has been removed or the student has left the group. A
failure to record is logged (`event=assignment_result_record_failed`) and never
fails the student's own feedback; asking for the feedback again retries it.

Storage stays in the sessions table:

- `GROUP#<id>/ASSIGN#<aid>` holds the set viva.
- `GROUP#<id>/RESULT#<aid>#<student>` holds the student's report, for the owner.
- `USER#<student>/DONE#<id>#<aid>` records the completion on the student's side.
- The session itself gains an optional `assignment` reference.

## Results and the class summary

Only the group's owner reads these; anyone else gets 404. They hold the report
only: there is no transcript to return. There is no score anywhere: progress is
counted from the reports' concept stages (`starting`, `building`, `secure`,
`extending`).

| Route | Purpose |
|---|---|
| `GET /api/v1/groups/{id}/assignments/{aid}/results` | Every student against one viva (`done` with their stage counts, or `not_started`). A student who left after finishing stays, with `in_group: false`. |
| `GET /api/v1/groups/{id}/assignments/{aid}/results/{student}` | That student's feedback report (see "Viva and feedback"). 404 until they finish. |
| `GET /api/v1/groups/{id}/summary` | The class at a glance: completion (`completed` of `expected`), stage totals for the class, for each viva and for each student, and each student's overdue count. |
| `GET /api/v1/groups/{id}/assignments/{aid}/insight` | The saved class insight, or how many results are still needed before one can be written. |
| `POST /api/v1/groups/{id}/assignments/{aid}/insight` | Write the class insight now. 5 per minute. |

The summary is plain arithmetic (`app/services/class_summary.py`) over the
group's current members, so every number can be checked. A student
`needs_attention` when a viva is past its due day and not done, or when their
latest report still has a concept at `starting`. A viva due before someone
joined is never overdue for them.

The class insight is written only when the teacher asks, once 3 students have
finished (or everyone, in a group smaller than 3). It is saved as
`GROUP#<id>/INSIGHT#<aid>` and reused until the results change. The generator
is chosen by `CLASS_INSIGHT_PROVIDER` (`gemini`, or `heuristic`, which needs no
model) and `CLASS_INSIGHT_MODEL`; `scripts/eval_insights.py` compares providers.

## Viva and feedback

| Route | Purpose |
|---|---|
| `POST /api/v1/viva/start` | Start a viva; returns the session and a constrained Gemini Live token. 5 per minute. |
| `POST /api/v1/viva/conclude-viva` | End a viva with its transcript. The transcript is saved once (first wins), then the session is completed. |
| `POST /api/v1/viva/{id}/feedback` | Return the feedback, or start writing it from the saved transcript. Safe to repeat: `pending` means it is still being written, so ask again; `503` with `Retry-After` means the last attempt failed or could not be started, and asking again starts another; `409` means there is no transcript. 90 per minute per signed-in user. |
| `GET /api/v1/viva/history` | My vivas, paged with `limit` and `cursor`. |
| `GET /api/v1/viva/{id}` | One viva with its feedback. |
| `PATCH /api/v1/viva/{id}/rename`, `POST /api/v1/viva/{id}/abandon`, `DELETE /api/v1/viva/{id}` | Manage my own vivas. |

The live examiner only examines: its `conclude_viva` tool takes no arguments,
and the viva ends once the chosen scope is covered. The board comes from the
student's profile.

Feedback is written by the agent in `app/evaluation/`: one structured model
call returns the evidence and then the report written from it, retried once on
a transient provider error. Code then keeps only evidence quoting the student's
own words and only findings that cite it. The model is `EVALUATION_MODEL`, as
`provider:model` (default Claude Sonnet 5.6, `anthropic:claude-sonnet-5-6`).
A report holds an overview, a next goal, up to six concepts each at a growth
stage, strengths, areas to work on, next steps, a coverage note and the stage
counts (`progress`). It is written to the student alone.

A report is written outside the web request, which API Gateway ends at 30
seconds (design: [docs/background-reports-design.md](docs/background-reports-design.md)):

1. **Start.** `POST /viva/{id}/feedback` finds no report and nobody writing
   one. It checks the transcript exists, takes a 20-second queued lease on the
   session, starts the report worker with `{user_id, session_id, lease}` (an
   asynchronous invoke, never the transcript) and answers `pending`.
2. **Worker.** `app/report_worker.py` claims the lease, replacing it with a
   130-second run lease, so a start delivered twice or late stops without a
   model call; a claim that only lost a write to a rename is retried. It
   evaluates the transcript (50 seconds per model attempt, 105 for the whole
   evaluation), saves the report, passes a set viva's result on and updates
   memory. If the evaluation or anything else after the claim fails, it leaves
   a failure mark and releases the lease. It checks that the account is still
   open before the claim and again just before the model call, so a transcript
   is not sent to the model once account deletion has begun.
3. **Poll.** The client asks the same route again until it answers `ready`. A
   failure mark less than 150 seconds old is answered once with `503`. A start
   that was lost or a run that died is started again by the next call after its
   lease runs out.

No queue and no new table. The API Gateway throttle (50 requests a second,
burst 100) leaves room for a class polling at once. The worker logs to
`/aws/lambda/ambrace-<env>-report-worker`: event names and error types only.

The transcript is its own write-once item, `USER#<id>/TRANSCRIPT#<session>`,
behind the `TranscriptStore` interface so it can move to S3 later. Educators
never see it.

### Student memory

The design is in [docs/student-memory-design.md](docs/student-memory-design.md).
Each student has one learner record per chapter in the memory table,
`USER#<id>/LEARN#<subject>#<class>#<chapter>`. It is built by code from saved
reports; no extra model call is made.

- **Remembered:** for each concept, its name, and the stage and support shown in
  the last five vivas that tested it, with their dates and session ids; the
  chapter's names; and which vivas fed the record. At most 40 concepts.
- **Not remembered:** transcripts, quotes, feedback text, misconceptions or
  goals. Nothing is recorded for a viva on a typed topic or on a chapter the
  server catalog does not know, for a report with too little evidence, or for a
  concept with no stage. Reports written while memory was off, or whose memory
  read failed, are not added later.
- **Report:** for a self-started viva, evaluation is given the keys and names of
  the chapter's remembered concepts, never their stages. A set viva is evaluated
  without them, because its report is copied to the group owner, and code matches
  its concepts to the record by name. A report may carry `previous_stages`
  (`{concept_key: stage}`), written by code: where the student was on each
  concept before this viva. The group owner's copy of a set viva result has it,
  and every finding's `concept_key`, cleared.
- **Examiner:** a self-started viva's token includes a short `prior_learning`
  block for the chapter. A set viva gets none. Set vivas are still recorded.
- **Failure:** viva start and report writing carry on without memory if it is
  slow (1 s to read, 3 s to record) or fails; only an event name and error type
  are logged. A record that was not written is retried only if
  `POST /viva/{id}/feedback` is called again for that viva, which the apps do
  only while they do not yet have the report.
- **Deleting a viva** removes what it taught the record. One known limit: if a
  report is recorded while its viva is being deleted and the clean-up pass after
  the delete fails or never runs, that viva's stages stay until the account is
  deleted.
- **Rolling back:** once the memory table holds items, back the feature out only
  with `learner_memory_enabled = false`. Do not deploy a build older than this
  release, and do not clear `MEMORY_TABLE_NAME`, without first emptying the
  memory table (it is derived data). An older build, or a build with no table
  set, does not run the forget paths, so memory would outlive a deleted viva or
  account.

## Local development

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.13 and the exact
dependency versions recorded in `uv.lock`; there is no separate install step.

```powershell
Copy-Item .env.example .env
```

Fill in `.env`, then:

```powershell
uv run uvicorn app.main:app --reload --port 8080
```

Dependencies are declared in `pyproject.toml`. After changing them, run
`uv lock` and commit `uv.lock`.

`.env.example` points at DynamoDB Local on port 8000. Leave
`AMBRACE_SSM_PARAMETER_PREFIX` unset locally so settings come from `.env`.
Leave `REPORT_WORKER_FUNCTION` unset too: reports are then written by a
background task in the API process.

## Tests and checks

```powershell
uv run python scripts/build_lambda.py
```

```powershell
uv run pytest
```

The packaging tests inspect the built zip, so build first.

Code quality (the same commands CI runs; versions are locked in `uv.lock`):

```powershell
uv run ruff format .
```

```powershell
uv run ruff check --fix .
```

```powershell
uv run mypy
```

Terraform checks need no AWS credentials:

```powershell
terraform fmt -check -recursive infra
```

```powershell
terraform -chdir=infra/app init -backend=false
```

```powershell
terraform -chdir=infra/app test
```

The same steps run in GitHub Actions on every pull request (`checks.yml`), which
also lints Terraform with TFLint and the workflow files with actionlint. Two
scans are advisory and do not block a merge yet: Trivy (Terraform
misconfigurations) and zizmor (workflow security).

## Deploying

Nothing is deployed from a laptop. GitHub Actions assumes an AWS role through
OIDC; there are no stored AWS keys.

| Workflow | Trigger | Effect |
|---|---|---|
| `checks.yml` | every pull request, pushes to `master` | tests, package, Terraform checks |
| `deploy-dev.yml` | manual (PLAN / APPLY), from `master` or an `Ambrace-*` branch | deploys to the dev account |
| `deploy-prod.yml` | manual (PLAN / APPLY), from the `release` branch only | deploys to the prod account after a reviewer approves |

Nothing deploys on a push or a merge. `_deploy.yml` holds the steps both
pipelines share, so dev and prod are deployed the same way.

**Branches:** work lands on `master` through pull requests and is deployed to
dev by hand. To release, merge `master` into `release` and run
`deploy-prod.yml` from `release`. Production runs the code *and the workflow
files* as they exist on `release`, so a pipeline change on `master` cannot
reach production until it is promoted.

Each deploy runs the tests against the exact artifact, plans, refuses any plan
that deletes or replaces a resource, applies, then smoke-tests the live API
(health, database, 401 on anonymous and forged callers, CORS) and confirms a
second plan is empty.

The one-time account setup is in [infra/bootstrap/README.md](infra/bootstrap/README.md).

**Background reports need bootstrap first, in each account.** Before the app
stack that adds the report worker is deployed to dev, an administrator applies
`infra/bootstrap` for the dev account, because the runtime boundary must allow
the API to invoke the worker. Do the same for the prod account before
releasing to prod. If the app goes first, the apply still succeeds and every
report answers `503`.

### After the first deploy of an environment

1. **Set the real Gemini API key.** Terraform creates
   `/ambrace/<env>/google_api_key` with a placeholder. Replace the value in the
   AWS console (Systems Manager → Parameter Store), keeping type SecureString.
   Lambda reads it at cold start, so redeploy or wait for a new instance.
2. **Set the real Anthropic API key** the same way, in
   `/ambrace/<env>/anthropic_api_key`. Viva reports are written by Claude
   (`EVALUATION_MODEL`); until it is set, every report fails with a 401.
   The deploy that creates this parameter also switches reports to Claude,
   so on an environment that already serves reports, set the key right after
   that apply, or keep `evaluation_model` on Gemini in its tfvars until it is
   set.
3. **Set a monthly spend limit on the Anthropic workspace** the key belongs
   to, by hand in the Anthropic console (limits are per workspace, not per
   key, so give prod and dev a workspace each). Nothing in the app caps model spend per viva or per day.
4. **Add the API DNS record** shown in the deploy log
   ([docs/domains-and-dns.md](docs/domains-and-dns.md)). Until then the API is
   reachable on its default `execute-api` URL.

## Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `DYNAMODB_TABLE_NAME` | Terraform | sessions table |
| `MEMORY_TABLE_NAME` | Terraform | memory table; unset means no memory at all |
| `LEARNER_MEMORY_ENABLED` | Terraform (`learner_memory_enabled`, default `false`) | one flag for recording, the report's stage change, examiner recall and the progress route; deletion works either way. Before setting it to `true` in prod, both gates must pass: the live-model check of concept matching, and the dev check that the examiner never mentions an earlier session. With it off, the release still changes two prompts for every viva (evaluator prompt v7 with the optional `concept_key`, and the examiner's "Earlier vivas" paragraph and bullet), so run the examiner QA pass ([docs/assessment-v1-qa.md](docs/assessment-v1-qa.md)) before the first deploy |
| `AMBRACE_SSM_PARAMETER_PREFIX` | Terraform | where to read secrets; unset locally |
| `GOOGLE_API_KEY` | SSM (`google_api_key`) | Gemini API key |
| `ANTHROPIC_API_KEY` | SSM (`anthropic_api_key`) | Claude API key, needed when `EVALUATION_MODEL` is `anthropic:…` |
| `GEMINI_LIVE_MODEL` | Terraform | Gemini Live model name |
| `VIVA_SESSION_DURATION_MINUTES` | Terraform | 5, 10 or 15 (default 5) |
| `CLASS_INSIGHT_PROVIDER`, `CLASS_INSIGHT_MODEL` | Terraform | class insight generator (`gemini` or `heuristic`) and its model |
| `EVALUATION_MODEL` | Terraform | model that writes viva reports from transcripts, as `provider:model` (default `anthropic:claude-sonnet-5-6`; `dev.tfvars` keeps dev on Haiku while the worker flow is tested) |
| `REPORT_WORKER_FUNCTION` | Terraform (API function) | name of the function that writes reports. Unset off Lambda: written in-process. Unset on Lambda: every report start answers `503` |
| `LANGSMITH_TRACING`, `LANGCHAIN_TRACING_V2` | Terraform (`false`) | never send transcripts to LangSmith |
| `CORS_ORIGINS` | Terraform | exact browser origins, comma-separated, no wildcards |
| `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID` | Terraform (from the user pool and its web app client) | set together, or both empty (fail closed) |
| `COGNITO_MOBILE_APP_CLIENT_ID` | Terraform (the mobile app client) | optional; its tokens are accepted as well |
| `GOOGLE_OAUTH_WEB_CLIENT_ID`, `GOOGLE_ANDROID_CLIENT_IDS` | Terraform (the user pool's Google client, and `google_android_client_ids`) | public ids; either unset switches native Google sign-in off |

## Privacy

Candidate audio never reaches this service. Transcripts, prompts and profile
details (name, school, address, phone number) are never logged; logs carry event names and
safe metadata only.

Student memory is deleted with the viva it came from (see the known limit under
"Student memory") and with the account. Both happen even while
`LEARNER_MEMORY_ENABLED` is off.
