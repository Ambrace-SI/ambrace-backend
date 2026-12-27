# Student memory: design

Status: 26 December 2026. The backend (rollout steps 1 and 2, and the
`GET /me/learning` route) is built under AMBRACE-126 and not yet released. The
web and mobile screens are not built. Revised after an independent review and
again after the build (section 15).

## 1. Intent

Ambrace forgets a student after every viva. The examiner asks as if it had
never met them, and the student has no view of how they are doing over time.

This design gives the platform a memory of each student's learning: which
concepts they have been asked about, the growth stage they showed, and when.
Version 1 uses it in three places:

1. The examiner starts the next viva on a chapter knowing what happened before.
2. The report shows what changed since last time.
3. The student gets a progress screen.

A study chatbot is planned for later sprints, with the viva as one of its
tools. This design must not block it and must not build it.

## 2. Goals, non-goals, anti-goals

Goals
- One learner record per student and chapter, updated after each report.
- The examiner prompt uses it for self-started vivas.
- A progress API and screen (web first, mobile after).
- Memory sits behind one interface with source-neutral input, so a chatbot can
  read and feed the learner record later without a migration.
- $0 added AWS cost. No new vendor. Data stays in the Ambrace AWS account.

"Students only" means: nobody but the account holder can read a record, and
the screen is linked only from the student app. It is not an account-type
gate. A teacher who takes a viva gets a record in their own partition, which
is harmless and avoids a hidden record nobody can see or delete.

Non-goals for version 1
- Teacher or parent views of memory. What educators may see is still open in
  `evaluation-agent-plan.md` section 9.
- Memory-driven topic picking. Whole-chapter vivas keep today's random draw.
  It would apply to 15 catalog subjects only and needs the evaluator to
  attribute each concept to a catalog topic; deferred until the progress data
  shows it is worth it. Adding an optional `topic_id` later needs no migration.
- Chat memory (free-form facts, conversation threads), vector or semantic
  search, model-written summaries, background workers, LangGraph.
- Memory for vivas started from a typed topic with no catalog chapter.
- A "reset my progress" control. Deleting a viva or the account already
  removes what was learned from it.
- Decay or forgetting-curve maths. The record keeps dates; readers decide what
  "stale" means.
- Backfill of reports written before launch.

Anti-goals (a failure even if it works)
- Labelling a child. Memory holds a stage per concept on a date, never a trait,
  ability, rank or score. The "Never infer intelligence" sentence in the
  Evidence paragraph of `assessment_prompt.py` applies to every reader of
  memory.
- Biasing the evaluator. The model that writes a report never sees earlier
  stages, and the examiner never mentions earlier sessions, so nothing about
  the past reaches the transcript the evaluator reads.
- Leaking a student's self-started work to a teacher through a set viva's
  result copy.
- Memory that survives account deletion or viva deletion, including while the
  feature is switched off.

## 3. Constraints

- One backend Lambda, 30 s limit, no queues or streams. Memory work happens
  inside existing requests.
- The Gemini Live system instruction is locked into the single-use token at
  viva start and cannot change mid-session. Memory can only enter the prompt at
  `POST /viva/start`.
- The webapp voice engine files are checksum-frozen. This design changes none
  of them.
- The report schema evolves by optional fields only (the `VivaReport` docstring
  in `contracts.py`). Any field on `ConceptFinding` is part of the `Assessment`
  schema the model fills (`TranscriptEvaluator.evaluate`), so a field the model
  must not write cannot live there.
- Never log concept text, names or report text. Nothing from memory goes to
  PostHog, which runs autocapture and session recording.
- Only 15 catalog subjects have complete topic lists. Report concepts are free
  text, in English, Hindi or Hinglish.
- Subject and chapter IDs repeat across classes (for example
  `mathematics / ch-13-statistics` in classes 10 and 11), so a chapter is
  identified by class, subject and chapter together. Catalog IDs are permanent:
  `ids.lock` only grows and the build fails if a locked ID stops resolving.
- A viva covers one chapter: the evaluator already reads `chapters[0]` only.

## 4. Approaches considered

1. **Own learner record in DynamoDB, updated by code (chosen).** The reports
   are already structured, a student has tens of vivas rather than thousands of
   memories, and every lookup is by student and chapter. No model call, no new
   processor.
2. **A memory product (Supermemory, Mem0, Zep/Graphiti, AgentCore Memory,
   Google Memory Bank).** Built to recall facts from long free-form chat. They
   need an extraction model and a vector or graph store for data we already
   hold as structure, add a processor for children's data, and cost money.
   Supermemory's engine is a closed binary (free to 10,000 documents); only its
   clients are MIT. Rejected for the learner record.
3. **LangGraph store and LangMem.** They store what they are given and recall
   it; they do not produce stage records. Not a substitute for the learner
   record. They are the likely in-account choice for chat threads later
   (section 9).
4. **No stored memory: read recent reports at viva start and summarise.**
   No new table, but it reads full session items on every start, cannot match
   free-text concepts across vivas, and gives the progress screen nothing to
   query. Rejected.

Kaushal chose approach 1, with memory in its own table.

## 5. Storage

### Table

A second table per environment, `ambrace-<env>-memory`, defined next to the
sessions table in `infra/app/dynamodb.tf` with the same shape: `pk`/`sk`
strings, provisioned 5 RCU / 5 WCU, no GSI, TTL, streams or PITR, deletion
protection in prod. The Lambda role gets a second policy scoped to this table.
The runtime boundary already covers `ambrace-<env>-*` tables. The table name
reaches the app as `MEMORY_TABLE_NAME` (section 12).

Why a separate table (decided by Kaushal): it is derived data that can be
dropped and rebuilt, with capacity isolated from sessions. The price, stated
plainly: one table, one IAM statement, one setting, a cross-table transaction
and a second account-deletion sweep. Keeping the items in the sessions table
would have got the sweep for free.

### Keys

| pk | sk | Item |
|---|---|---|
| `USER#<uid>` | `LEARN#<subject_id>#<class_level>#<chapter_id>` | one chapter's learner record |

- Class level is in the key because chapter IDs repeat across classes. Subject
  comes first so one subject's records are one key prefix.
- Every key part comes from the server catalog, never from what a client sent.
- `LEARN#` records belong to the server's single catalog (`ncert-cbse`). A
  second catalog, if one ever ships, gets its own prefix.

Each item has `data` (one JSON string) and `revision` (a number for optimistic
locking), the same attributes as the sessions table. Here `revision` is a random
token set by each write, not a counter. A record is deleted when its last viva
is forgotten and may be created again; a counter would restart, and a writer
still holding the deleted record could match it and bring the deleted viva back.

### The chapter record

```
ChapterLearning
  schema_version: 1
  class_level, subject_id, subject_name, chapter_id, chapter_name
  updated_at
  sources: [SourceRef]              # newest 30
  sources_trimmed: bool             # true once a source was dropped at the cap
  concepts: {key: ConceptLearning}  # at most 40

ConceptLearning
  key            # "c-<slug>", minted by code
  name           # display name, at most 120 chars
  history: [Observation]   # 1 to 5: the newest, oldest first

Observation
  source: "viva"           # "chat" later
  source_id                # the viva session id
  at                       # when the viva ended
  stage: starting|building|secure|extending
  support: independent|after_hint|explained_to_them

SourceRef: source, source_id, at
```

A concept's current stage is its newest observation; it is not stored twice.
A concept always has at least one observation. Histories and `sources` are
ordered by `(at, source, source_id)`, so two entries with the same time always
come out in the same order.

A stored record that no longer validates (a schema change, a hand edit, a
missing `data` attribute) reads as empty but keeps its revision, so the next
write replaces it instead of conflicting forever. The progress route leaves it
out.

The record holds no free text about the student beyond concept names: no
misconceptions, goals or next steps. Those stay in the reports.

Size and capacity, measured not guessed: a session id is 53 characters, so one
observation is about 160 bytes and a viva adds about 1 KB. A typical record is
5 to 10 KB; the worst case at the caps is about 75 KB, because a Hindi
character costs three bytes in names and keys. The byte budget is 80 KiB. Every
write is a
transaction, which DynamoDB bills at twice the item size, so a typical write
costs 10 to 20 write units against 5 provisioned, paid from burst capacity.
A class of 30 finishing a set viva together fits; sustained load beyond that
is throttled, and the lever is raising this table's capacity. Reads at viva
start and on the progress route are eventually consistent (half the cost);
only the read that feeds a merge is strongly consistent. A test asserts that a
record at the caps serialises under that budget; it is not checked on each
write.

### Concept identity

This is what makes memory work across vivas, since concepts are free text.

- Before a report is written, the feedback service reads the chapter record.
  For a self-started viva it passes the evaluator `known_concepts`:
  `{key, name}` for each concept already in the record. Names only, never
  stages. Catalog topics are not offered as keys: a topic is a syllabus
  heading, a concept is a specific idea.
- A set viva's evaluator is offered no known concepts, because its report is
  copied to whoever set it. Its concepts are matched in code by name (section 7).
- `ConceptFinding` gains an optional `concept_key`. The evaluator prompt says:
  the list is only for naming a concept this session really tested; when a
  concept you report is the same as a listed one, return its key and keep the
  listed name whatever language the session used; otherwise leave it empty.
- Code then resolves every finding's key, before the report is saved:
  - A returned key that was not offered is treated as empty.
  - For an empty key, code mints `c-<slug>`. The slug is built from Unicode
    letters, digits and combining marks after NFC and casefold, at most 80
    characters, so Hindi names slug correctly. An empty slug mints no key.
  - A finding with no stage gets no key: only a tested concept is keyed.
  - If two findings in one report resolve to the same key, the first keeps it
    and the others are left without a key.
  - A finding with no stage whose key came from the record is dropped from the
    report. The list must not pad a report with concepts that were not tested.
- The resolved key is stamped on the finding and saved with the report.
- A key reaches a saved report only through this code. `concept_key` is in the
  schema the model fills on every call, so when memory was not recalled (off, no
  table, typed topic, unknown chapter, failed read) or could not be applied,
  code clears whatever the model wrote.
- At 40 concepts, the concept with the oldest newest-observation is dropped.

This keeps `app/evaluation` standalone: it gets a list in and returns a key,
and never touches storage. The prompt and schema change, so `PROMPT_VERSION`
is bumped.

## 6. The interface

`app/interfaces/learner_memory.py`, a protocol the rest of the app depends on:

```
record(user_id, evidence: LearningEvidence) -> None
forget(user_id, source, source_id, chapter: ChapterRef) -> None
chapter(user_id, chapter: ChapterRef) -> ChapterLearning | None
overview(user_id, subject_id=None) -> list[ChapterLearning]
forget_user(user_id) -> int         # account deletion
enabled: bool

ChapterRef: subject_id, class_level, chapter_id

LearningEvidence
  source, source_id, at
  chapter: ChapterRef, plus subject and chapter names
  findings: [{concept_key, name, stage, support}]
```

`LearningEvidence` is deliberately not a `VivaReport`. A small pure function
turns a session and its saved report into evidence; a chatbot can build the
same shape from its own source.

Callers do not wait long for memory. The limits are in
`app/interfaces/learner_memory.py`: a read at feedback or viva start gets 1 s
(`MEMORY_READ_TIMEOUT_SECONDS`) and `record` gets 3 s
(`MEMORY_WRITE_TIMEOUT_SECONDS`). A timeout is handled like any other memory
failure. The storage call already under way cannot be cancelled, so a
timed-out write may still commit; recording the same evidence again is safe.

Layers, following the existing ones:
- `app/domain/learning.py`: the models above and the pure merge functions.
- `app/db/learning_repository.py`: reads, the fenced transactional write, the
  per-user sweep.
- `app/services/learner_memory_service.py`: implements the protocol.

### Merge rules (pure code, no model)

- `record` replaces by source: it first removes every observation carrying
  that `source_id`, then merges the evidence. Recording the same evidence twice
  gives the same record, and a regenerated report replaces the old one.
- A repeat `record` that would change nothing writes nothing: it costs one
  read.
- Skip reports with `evidence_status = insufficient_evidence`.
- A finding with no stage, or no key, changes nothing.
- At most one observation per concept per source.
- Keep each history sorted by `at`, newest 5. Reports can arrive out of order,
  because feedback is generated on request; sorting makes arrival order
  irrelevant.
- `forget` removes that source's observations by scanning the concept
  histories, never by trusting `sources`; drops concepts left with no history;
  removes the `sources` entry; deletes the item when nothing remains.
- `sources` exists for the viva count only. At 30 or more vivas the screen shows
  "30+": the record keeps the newest 30 sources, so 30 is shown as a floor.
- Once a source is dropped at that cap, `sources_trimmed` stays true, so the
  count is still reported as a floor after a deletion takes it below 30.
- Write with the revision condition; on a conflict, re-read and merge again,
  at most three attempts. A DynamoDB `TransactionConflict` (two writers at the
  same instant) is retried the same way as a stale revision.

### The deletion fences

A memory write that adds evidence is one `TransactWriteItems` carrying two
condition checks on the sessions table beside the memory put (a `forget` write
carries only the first):

1. `account_open_check(sessions_table, user_id)`: refused once the account is
   marked deleted.
2. `attribute_exists(pk)` on the viva's `SESSION#` item: refused once the viva
   is deleted.

DynamoDB transactions span tables in one account and Region, and the role
already has `ConditionCheckItem` on the sessions table.

- **Account deletion**: `AccountService` adds a query-and-batch-delete of
  `pk = USER#<uid>` on the memory table, next to the existing item sweep and
  before the Cognito user is removed.
- **Viva deletion** forgets twice:
  1. `forget` while the session still exists. If it fails, the delete fails and
     the student can retry. This errs toward erasure: if a later step fails,
     the viva remains but its memory is gone, and a retry finishes the delete.
  2. Delete the transcript and the session.
  3. `forget` again, best effort, to catch a `record` that committed after
     step 1. A later `record` is refused by check 2.

  `forget` builds its key from the session's stored IDs and is never gated on
  the catalog or on the feature setting; a miss is an empty read in the user's
  own partition.

  **Known limit, accepted:** if a report is recorded between step 1 and the
  session delete, and step 3 fails or never runs (a storage failure, or the
  process dies after the session delete), that viva's stages stay in the record
  until the account is deleted.

## 7. Where memory is written and read

### When memory applies to a session

One pure helper looks the stored selection's subject, class and chapter up in
the server catalog and returns the `ChapterRef`, or nothing. It is in-memory,
with no I/O, and is used at viva start and at feedback time. No new field on
the session. Typed-topic vivas and selections the server catalog does not know
(`_scoped` in `viva_service.py` passes those through as sent) return nothing and
are not remembered.

### Write: after a report is saved

`VivaFeedbackService` gets a learner-memory dependency beside `results`. The
order inside `generate`, when memory applies:

1. Read the chapter record (it supplies `known_concepts`, for a self-started
   viva only).
2. Evaluate.
3. Resolve concept keys and set `previous_stages` in code (below).
4. `_save` the report.
5. `record` the evidence, built from the session `_save` returned. `_save`
   does not say whether the lease was lost, and does not need to: if the stored
   report has keys, that report is recorded. Replace-by-source makes this safe
   whichever writer won.

Step 5 also runs on the repeat path, like `_pass_on_result`, but only for a
report whose findings carry `concept_key`. That covers a request cut off by
the 30 s limit between save and record (the client shows a retry, and the
retry lands on the repeat path), and it keeps reports written before launch or
while the setting was off out of memory, because they carry no keys.

A failure in step 1, 3 or 5 is logged without content and swallowed: the
student's report must still be returned.
- A failed read (step 1) saves a report with no keys, so that viva is never
  remembered.
- A failure while applying memory to the report (step 3) logs
  `event=learner_memory_apply_failed`, clears the keys, and the report is still
  saved.
- A failed `record` (step 5) is retried only if the feedback route is called
  again for that viva. Today's web and mobile apps call it only while they do
  not have the report, so opening a saved report later does not retry it.

A viva whose record never succeeds is missing from memory; the report itself is
intact.

Set vivas are recorded too. They are the student's own learning.

A set viva is evaluated without memory. The evaluator keeps the name of a listed
concept, so a listed private name, and the language of the viva it came from,
would reach the teacher's copy. The record is still read: code mints each key
from the finding's own name, and when that key is already in the record the
student's own report still shows the earlier stage. The accepted cost: a set
viva that words a concept differently, or in another language, adds a separate
concept to the student's progress.

### Read 1: the report shows change

`VivaReport` gains an optional, code-written field beside `progress` and
`generator_id`:

```
previous_stages: {concept_key: stage} | None
```

After the model returns and keys are resolved, code sets it from the record
read in step 1: for each keyed finding, the stage of that concept's newest
observation older than this viva. It is `None` when memory was not recalled
(off, no table, a chapter memory does not apply to, a failed read, or a failure
while applying it) and `{}`
when memory was recalled and no concept has an earlier stage. It is not on
`ConceptFinding`, so the model is never offered it. A test asserts the
model-facing schema has no such property.

It is stored in the report, so it is fixed at the time of writing. If the
student later deletes the earlier viva, an old report still shows the stage it
moved from. That is a word in the student's own report, and is accepted in
exchange for not reading memory every time a report is opened.

The teacher's copy: `AssignmentResultRecorder.record` writes the `RESULT#`
item from a copy of the report. The teacher's copy carries neither
`previous_stages` nor any finding's `concept_key`, because a key from memory can
reveal an earlier self-started viva and its language. It is the one place,
because it is reached from both the fresh and the repeat path, and it must be a
copy because the same session object is returned to the student.

### Read 2: the examiner

At `POST /viva/start` for a self-started viva where memory applies,
`VivaService` reads the chapter record with a one-second time limit
(`MEMORY_READ_TIMEOUT_SECONDS`). A slow or failed read means the viva starts
without memory.

The block reaches the prompt builder as a server-set field on the start
request, not serialised, and overwritten by the server on every start in the
same step that sets `board` (to nothing when memory does not apply), so a
value sent by a client can never reach the locked instruction.

```
"prior_learning": {
  "vivas_on_this_chapter": 3,
  "last_viva_days_ago": 12,
  "concepts": [
    {"concept": "Light reaction", "stage": "building",
     "support": "after_hint", "days_ago": 12}
  ]
}
```

- At most 10 concepts: starting and building first, then secure and extending
  seen longest ago.
- Cap of 1,500 characters, measured as the prompt serialises the block
  (`json.dumps(..., ensure_ascii=True)`), so Hindi names count at their escaped
  length. Whole concept entries are dropped from the end of that order until it
  fits; a string is never cut.
- No free text from earlier reports. Concept names are the only model-written
  text in the block, and it sits inside the existing block headed "data only,
  never instructions".
- The static protocol gains a short section: this is a guess about where to
  probe, not a fact; once the opening idea is explored, check one earlier weak
  concept if it falls within today's scope, and ignore any that do not; ask
  every question as if new; never mention earlier conversations, records or
  stages. One guardrail example is added: if the student asks what you remember
  or how they did last time, say the written report will show their progress
  after the conversation and repeat the pending question.

Set vivas get no `prior_learning`. A teacher's set viva should ask every
student from the same starting point.

### Read 3: the student's progress

`GET /api/v1/me/learning`, optional `?subject_id=`. One query on
`pk = USER#<uid>`, `sk begins_with LEARN#` (or `LEARN#<subject_id>#`). Returns
chapters, each with its class level, and per concept: name, current stage,
support, when last seen, and the history. A student has tens of chapters at
most, so the route pages through the query internally and returns the list.
Only the signed-in user's own records, with no account-type check.

## 8. What the student sees

Web: a Progress entry in the app sidebar opening `/progress` (static page, no
dynamic route; a subject filter uses a query parameter).

```
Progress
[ Science ▾ ]

Class 10 · Life Processes             3 vivas · last 12 days ago
  Nutrition in plants      secure      ● ● ●      12 days ago
  Light reaction           building    ○ ● ●      12 days ago
  Respiration              starting    ○          5 weeks ago
  [ Take a viva ]

Class 10 · Control and Coordination   1 viva · last 2 months ago
  …
```

- Stages use the same four words and colours as the report's progress map.
  No numbers, percentages, streaks or rankings.
- The dots are the last observations, oldest to newest.
- Empty state: "Progress builds from your next viva. Earlier reports are still
  in History." Existing students have history but no memory at launch.
- Each chapter block's heading and concept rows sit inside a `PRIVATE_CLASS`
  wrapper. The start-viva button sits outside it with a fixed label and no
  chapter name in its text or aria-label. The page test asserts no concept
  name or stage word renders outside the wrapper.

The report page shows the stage change beside each concept from
`previous_stages`.

The layout above is a starting sketch. The visual design, and the mobile
screens in `ambrace-mobile`, get their own design pass.

## 9. Ready for the chatbot

Nothing here is built now. This is the check that version 1 does not block it.

- The chatbot calls `chapter` and `overview` as a tool to know where the
  student stands, and starts a viva as another tool.
- If chat should update learning, it submits `LearningEvidence` with
  `source = "chat"`. Whether chat counts as evidence of a stage is a product
  decision for then.
- Chat threads and things a student tells the chatbot are a different kind of
  data and get their own store, chosen with the chatbot. LangGraph's DynamoDB
  checkpointer and store are the in-account candidate; they own their table
  and key layout, so that work must add its own account-deletion sweep.
- Recall by meaning, if ever needed, is a new interface, not a method on this
  one. The learner record stays the source of truth for stages.

## 10. Privacy and safety

- Data stays in DynamoDB in `ap-south-1` in the Ambrace account. No new
  processor.
- The public privacy policy already lists keeping feedback "so you can see
  your history and progress". No new purpose is added. (Separately found: the
  policy does not name Anthropic, which the default evaluator uses. Outside
  this design.)
- Erasure: memory is removed with the viva (section 6, including its known
  limit) and with the account, whether or not the feature is on. Version 1 has
  no per-user off switch: a record swept on its own would be rebuilt by the
  student's next viva.
- Consent: decide whether the consent wording changes for memory, and bump
  `CONSENT_VERSION` only if it does.
- India's DPDP rules on children take effect on 13 May 2027: verifiable
  parental consent for all processing of a child's data, and limits on
  tracking and behavioural monitoring. Today's consent is a self-attested
  checkbox, and it is not settled whether an edtech platform gets the school
  exemption. Both are product-wide questions for legal advice before that
  date, tracked outside this design.
- Logs carry event names, counts and error types only.
- A new user-data route and changes to the deletion path mean the
  `security-auditor` review applies.

## 11. Testing

- Pure merge functions: replace-by-source repeat, out-of-order arrival, caps,
  forget by history scan, one observation per concept per source.
- Key resolution: offered key kept, invented key dropped, duplicate key in one
  report, Devanagari slug, empty slug, unstaged remembered concept dropped.
- Repository on moto: write refused once the account tombstone exists, write
  refused once the session is gone, revision conflict retry, per-user sweep,
  byte budget at the caps.
- Feedback service: record after a fresh save; record on repeat only for a
  keyed report; lost lease skips; a memory failure still returns the report;
  a key the model wrote is cleared when memory was not recalled; the schema sent
  to the model has no `previous_stages`; the `RESULT#` copy has
  `previous_stages` and every `concept_key` cleared on both call paths, and the
  student's response keeps both.
- Viva start: prompt contains `prior_learning` for a self-started viva; not
  for a set viva, a typed topic, an unrecognised selection, a slow read, or
  when a client sends the field itself; the cap drops whole entries.
- Deletion: viva deletion and account deletion remove memory, with the
  setting on and with it off.
- Webapp (Vitest): the progress page states, including empty and the privacy
  wrapper.
- Before step 1 reaches prod, with `scripts/eval_reports.py`: a known concept
  comes back with its key; a related but different concept comes back without
  one; a Hindi viva matches an English-named concept; a long `known_concepts`
  list of untested concepts leaves the report's concepts and stages unchanged.
- Before step 2 reaches prod, on dev: a viva with a full 1,500-character block
  mints a token and connects (no size limit for the locked instruction is
  documented), and a read of a few transcripts confirms the examiner never
  refers to an earlier session.

## 12. Rollout

Two settings, both set by Terraform:
- `MEMORY_TABLE_NAME`: optional. Unset means no memory at all, which keeps
  tests and local runs working.
- `LEARNER_MEMORY_ENABLED`: from the variable `learner_memory_enabled`, default
  false. It gates `record`, the reads at feedback and at viva start, and the GET
  route (which returns an empty list when off).

`forget` and the account sweep depend only on the table being set, so switching
the feature off never strands data. Backend ships before the webapp.

**One flag, two gates.** `learner_memory_enabled` turns on recording, the
report's stage change, examiner recall and the progress route together. Both
pre-prod gates in section 11 must pass before it is set to true in prod: the
live-model check of concept matching, and the dev check that the examiner never
mentions an earlier session.

**What ships with the flag off.** This release still changes two prompts for
every viva: the evaluator prompt is v7, with the optional `concept_key` field,
and the examiner protocol has the "Earlier vivas" paragraph and its guardrail
bullet. So run the examiner QA pass (`docs/assessment-v1-qa.md`) before the
first deploy, not only before the flag is turned on.

**Rolling back.** Once the memory table holds items, back the feature out only
with `learner_memory_enabled = false`. Do not deploy a build older than this
release, and do not clear `MEMORY_TABLE_NAME`, without first emptying the memory
table (it is derived data). An older build, or a build with no table set, does
not run the forget paths, so memory would outlive a deleted viva or account.

1. Table, repository, merge, concept keys (with the `PROMPT_VERSION` bump),
   write after feedback, `previous_stages`, both deletion paths.
2. Examiner read: `prior_learning` in the prompt.
3. Web: `GET /me/learning`, the progress page, and the stage change on the
   report page.
4. Mobile: the progress screen and the stage change on the report screen.

Each step is releasable on its own.

## 13. Left to the builder

- Names of settings, files and functions beyond those given here.
- The wording of the protocol section, checked against `assessment-v1-qa.md`.
- The slug length cap and the byte budget figure.
- Component structure and styling of the progress page within the sketch.

## 14. Open, not blocking version 1

- Whether teachers ever see a student's progress, and under what consent.
- Whether typed-topic vivas should be remembered, and under what key.
- Memory-driven topic picking, once there is progress data to judge it by.
- DPDP legal position on children's data and parental consent.

## 15. Review history

Draft 1 was reviewed by five independent reviewers (storage, evaluator and
concept identity, examiner prompt, privacy and deletion, scope and delivery),
each checked by a second reviewer who tried to refute the findings against the
code. Changes made as a result:

- The feature setting no longer switches off deletion.
- Memory writes are also fenced on the viva still existing, and viva deletion
  removes the session before forgetting.
- `previous_stage` moved off the model-written finding to a code-written
  report field, cleared in the one place the teacher's copy is made.
- Catalog topics are no longer offered as concept keys. Topic attribution and
  memory-driven topic picking were cut from version 1.
- Keys are resolved and stamped before the report is saved; the repeat path
  records keyed reports, replacing the "one lost write is never retried" rule.
- `record` replaces by source instead of skipping a known source.
- Slugs are Unicode-aware; duplicate keys and padded untested concepts are
  handled in code.
- The examiner block lost its free text from earlier reports and the "spend
  less time on secure concepts" guidance, and gained a time limit, a stated
  cap rule and a server-set channel.
- The record no longer stores misconceptions, goals or next steps.
- Item size and write cost were corrected (about ten times the first
  estimate).
- The chatbot section no longer claims chat data will be prefixes in this
  table or that semantic recall fits this interface.
- The account-type check on the progress route was dropped.

The implementation plan's independent review and the build then changed:

- A lost lease is not detected: whatever keyed report `_save` returned is
  recorded.
- Viva deletion forgets twice, before and after the session delete.
- Memory has two settings, the table name and the feature flag.
- An unreadable stored record reads as empty but keeps its revision.
- A repeat `record` that changes nothing writes nothing.
- The prompt cap is measured with `ensure_ascii=True`.
- A concept key reaches a saved report only through code.
- No key is minted for an untested concept.
- The worst-case record is about 75 KB, not 50 KB; the byte budget is 80 KiB.
- Erasure is with the viva and the account; there is no per-user off switch.
- Memory calls are time-bounded: 1 s to read, 3 s to record.
- A `TransactionConflict` is retried like a stale revision.
- A concept holds at least one observation, and a record that fails validation
  is replaced on the next write.
- Histories and sources are ordered by `(at, source, source_id)`.
- The case where a deleted viva's stages can remain is stated as a known limit.
- A failure while applying memory clears the keys and still saves the report.

The final review of the whole branch then changed:

- The teacher's copy drops each finding's `concept_key` as well as
  `previous_stages`.
- Eviction at 40 concepts breaks ties by key, so recording the same evidence
  again gives the same record.
- The rollback rule is written down: back out with the flag, and empty the
  memory table before running an older build or clearing `MEMORY_TABLE_NAME`.
- Section 12 states that one flag turns on everything behind two gates, and
  that two prompt changes ship even with the flag off.

An external review of the pull request then found three faults, each reproduced
and fixed:

- A writer holding a stale copy could bring back a deleted viva, because the
  revision restarted at 1 when a record was deleted and created again. The
  revision is now a random token set by each write.
- A set viva's evaluator was offered the student's private concept names, which
  could reach the teacher's copy. Set vivas are now evaluated without memory and
  matched in code by name.
- After more than 30 vivas, a deletion made the count look exact when it was too
  low. The record now remembers that sources were dropped at the cap.
