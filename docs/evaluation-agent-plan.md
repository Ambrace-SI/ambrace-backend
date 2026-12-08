# AMBRACE-91: transcript-based evaluation agent (plan)

Status: phases 1 and 2 implemented locally (uncommitted); phases 3 and 4 pending. Branch `Ambrace-91-transcript-evaluation-agent`
in `ambrace-backend` and `ambrace-webapp` (both cut from `origin/master`, nothing committed).

## 1. Where we are today

| Step | Today | Problem |
|---|---|---|
| Report author | The live voice model (`gemini-3.8-live`) fills `conclude_viva` args at the end of the call (`app/services/gemini_service.py`, prompt section "Conclusion protocol" in `app/services/assessment_prompt.py`). | The model is speaking, timing and listening, and writes the report from memory as part of a tool call. That is why reports are vague. |
| Report transport | The browser receives the tool call and POSTs the report to `/viva/conclude-viva` (`ambrace-webapp/lib/hooks/viva/tool-handlers.ts`). | The student's browser can forge the report (AMBRACE-68). |
| Transcript | `ConcludeVivaRequest.transcript` exists, but the webapp never sends it. The live captions stay in the Zustand store and are lost. | Nothing is left to evaluate, re-evaluate or audit. |
| Score | `score` 0-10 flows into `VivaFeedback`, the assignment result copy, `class_summary` (average, bands, latest), the heuristic insight (`SUPPORT_BELOW`), `StudentEvidence`, and the webapp (end screen, report, teacher results, analytics). | It does not help a student. Product decision: remove it. |

We already have a pattern we can reuse: the class insight (AMBRACE-89) has a generator
protocol, a structured-output model protocol, a registry chosen by settings, a
versioned prompt and an offline eval script (`scripts/eval_insights.py`). The
evaluation agent follows the same shape, with LangGraph as the orchestrator.

## 2. Target flow

```
Live session (Gemini Live today, LiveKit + any STT later)
   │ examiner says goodbye, calls conclude_viva()  ← signal only, no args
   ▼
Browser: POST /viva/conclude-viva { viva_session_id, transcript: Turn[] }
   │ backend saves transcript, status=completed
   ▼
Browser: POST /viva/{id}/feedback (idempotent, lease-guarded, ~25 s budget)
   │ VivaFeedbackService → EvaluationAgent.evaluate(EvaluationInput)
   │ saves feedback; hands it to the assignment owner
   ▼
Browser: opens the report page at once; repeats POST on pending or 503 until feedback is ready
```

Why the report is generated outside `conclude-viva`: API Gateway HTTP APIs cap requests at
30 s and our Lambda timeout is 30 s. Evaluating a 10-minute transcript with two
model calls can take 10-20 s. Saving the transcript must never wait on that or
fail because of it. A separate, idempotent "generate report" call:
- needs no new AWS resource (no SQS, no Step Functions, no self-invoke IAM), so cost stays at zero.
- is safe to retry: a conditional-write lease (`report_lease_until`) stops two Lambdas from
  evaluating the same session; a stale lease can be taken over.
- is the same entry point a LiveKit worker or a backfill script would call later, server-side.

Alternative considered: asynchronous self-invocation of the Lambda. The Lambda Web Adapter
would deliver that event to a `/events` path, and API Gateway's `$default` route would
also expose that path publicly, so it needs a guard plus `lambda:InvokeFunction` on itself.
That is more moving parts for no gain at our scale. We can revisit it when evaluation moves to its own worker.

## 3. Transcript contract (provider-neutral)

`app/evaluation/contracts.py`, also the request shape:

```python
class Turn(BaseModel):
    speaker: Literal["examiner", "student"]
    text: str  # 1..2000 chars, final transcription only
    at_ms: int | None = None  # offset from session start, if known


class Transcript(BaseModel):
    source: str  # "gemini-live-v1"; later "livekit-deepgram", ...
    turns: list[Turn]  # ≤ 400 turns, ≤ 64 KiB UTF-8 in total (existing budget)
```

- The webapp maps its store entries (`role: user|assistant`, `isFinal`) to `Turn`s and
  drops non-final hypotheses. `TranscriptAssembler` itself is unchanged.
- Stored on the session as a list attribute (DynamoDB encrypts it at rest by default, at no cost).
  The existing `transcript: str` stays readable for old sessions.
- Any future STT pipeline only has to produce `Transcript`. Nothing downstream changes.

## 4. The evaluation agent (`app/evaluation/`)

A self-contained package: it imports nothing from `app.api`, `app.db` or FastAPI, so it
can move into a LiveKit worker or its own service unchanged.

```
app/evaluation/
  contracts.py   EvaluationInput, Transcript/Turn, VivaReport (+ limits)
  ports.py       VivaEvaluator protocol: id, evaluate(input) -> VivaReport; EvaluationFailed
  models.py      build_chat_model(spec) -> BaseChatModel   (init_chat_model)
  prompts.py     PROMPT_VERSION, evidence + report prompts (versioned like insights)
  graph.py       LangGraph StateGraph and the LangGraphEvaluator(VivaEvaluator)
  grounding.py   deterministic checks (turn refs exist, quotes found in student turns)
  tool.py        as_tool(evaluator) -> StructuredTool  (for agents / LiveKit)
```

### Graph

```
prepare ──(too little evidence)──► insufficient_report ─► END
   │
   ▼
extract_evidence (LLM, structured) ─► write_report (LLM, structured) ─► verify
                                            ▲                              │
                                            └──── one repair pass ◄─(fail)─┤
                                                                           ▼
                                                                          END (or EvaluationFailed)
```

| Node | Kind | Job |
|---|---|---|
| `prepare` | code | Number turns `T1..Tn`; drop the app's kickoff/control text; replace the student's known name with "the student" (no PII to the model); count substantive student turns. |
| `insufficient_report` | code | Under ~2 substantive answers: a kind, honest report saying there was not enough to go on, with no model call and no invented evidence. |
| `extract_evidence` | LLM | One entry per question exchange: concept, question pattern (foundation, mechanism, changed condition, ...), what the student said (with turn refs and a short quote), independent vs after a hint, correct / partly / misconception, self-correction. |
| `write_report` | LLM | Turns the evidence ledger plus class/syllabus context into the report. It sees the evidence, not free-form memory. |
| `verify` | code | Every cited turn exists and is a student turn; quotes appear in that turn (normalised); limits respected; nothing about untested concepts in "areas to work on". On failure it loops back once with the error list, then raises `EvaluationFailed`. |

Why two model calls and not one: the extraction step makes the report specific (it has to cite what was
actually said), and the ledger can be checked by code. It is also a better input for the teacher's class
insight than the prose report. Each call is small: a 10-minute viva is ~2-4k tokens.

Why LangGraph here: conditional edges (insufficient evidence, repair loop), typed state, retries per node, and
`graph.ainvoke` gives us a single async call to wrap as a tool. No checkpointer is configured, so no transcript
is persisted by LangGraph. If the graph ever stays this linear we could drop LangGraph for plain functions;
the `VivaEvaluator` port means the rest of the app would not notice.

### Model swap

```python
# settings
EVALUATION_MODEL = (
    "google_genai:gemini-3.5-flash-lite"  # or "bedrock_converse:...", "anthropic:..."
)


def build_chat_model(spec: str) -> BaseChatModel:
    return init_chat_model(spec, temperature=..., timeout=..., max_retries=1)
```

- Nodes call `model.with_structured_output(PydanticSchema)`, so each provider uses its native structured output.
- Only `langchain-google-genai` is installed now. Adding a provider means adding its package plus one setting value, with no code change.
- `evaluator.id = f"{model_spec}:prompt-{PROMPT_VERSION}"` is stored with every report, as insights do.
- Checked: `langgraph 1.2.24`, `langchain-core 1.8.5` and `langchain-google-genai 4.4.3` resolve with our pinned `google-genai==2.25.0` on Python 3.13.
  The Lambda zip must be re-measured (`tests/test_packaging.py`).

### As a tool

`tool.py` wraps `evaluator.evaluate` in `StructuredTool.from_function(coroutine=..., args_schema=EvaluationInput)`,
so a future orchestrating agent (or a LiveKit agent's `function_tool`) can call it. The HTTP service calls the
port directly. We would not route production through a tool-calling LLM.

## 5. The report (no score)

Revised in prompt v2 from the feedback research in section 11.

```python
Stage = Literal[
    "starting", "building", "secure", "extending"
]  # per concept, never per student


class ConceptFinding(BaseModel):
    concept: str
    stage: Stage | None  # None: in scope but not really tested
    evidence: str  # what the student said or did, in plain words
    turn_refs: list[str]  # ["T7", "T9"]; checked by verify
    support: Literal["independent", "after_hint", "explained_to_them"]


class VivaReport(BaseModel):  # written to the student as "you"
    overview: str  # <= 1500: specific win first, ends on confidence
    next_goal: str  # <= 300: the one thing to do next
    concepts: list[ConceptFinding]  # <= 6
    strengths: list[EvidencedPoint]  # <= 4, what they did, each with turn_refs
    areas_to_work_on: list[GapPoint]  # <= 4, "not yet", + optional misconception
    next_steps: list[
        NextStep
    ]  # <= 3, towards next_goal: action + how_to_check (a check the student does alone)
    coverage_note: str
    progress: StageCounts  # counted in code from concepts, never by the model
    evidence_status: Literal["assessed", "insufficient_evidence"]
    generator_id: str  # provider:model:prompt-vN
```

No legacy path: this is a prototype, so old reports and the free-text transcript are not carried forward (section 14).

## 6. Change list

**Backend**
- `app/evaluation/*` (new), `app/services/viva_report_service.py` (lease, run, save, then pass to the assignment).
- `schemas/viva.py`: `ConcludeVivaRequest` = id + `Transcript`; `ConcludeVivaResponse` without score;
  detail response returns `feedback` (the new report) and `transcript`; new `POST /viva/{id}/feedback`.
- `db/models.py`: `transcript` (turns), `feedback` (report), `feedback_lease_until`.
- `gemini_service.py`: `conclude_viva` loses all parameters. `assessment_prompt.py`: drop the report-writing
  rules and keep the questioning policy (a shorter live prompt also helps latency).
- Score removal: `assignment_repository` result copy, `schemas/assignment.py`, `class_summary.py`
  (average, bands, latest replaced by counts done/pending), `insights/heuristic.py`
  (support = concepts at `starting`), `domain/class_insight.py` (`StudentEvidence` from the new report), insight prompt v3.
- Scope for the agent: snapshot the student's `board` from their profile onto the session at start
  (it is only on the profile today), and pass class, board, subject, chapter, catalogue topics and
  custom topics (ids starting `custom-topic-`) into `EvaluationInput`.
- `assessment_prompt.py`: replace the hardcoded "NCERT/CBSE syllabus" with the session's board when
  set, else the class level alone.
- `config.py` + Terraform env vars: `EVALUATION_MODEL`. Set `LANGSMITH_TRACING=false` explicitly.
- Tests: graph with `GenericFakeChatModel` (happy path, insufficient evidence, grounding failure → repair →
  success / failure, model spec swap), lease and idempotency, conclude contract, score fields gone.
- `scripts/eval_reports.py` + synthetic transcripts in `scripts/fixtures/` (the 10 cases in `docs/assessment-v1-qa.md`).

**Webapp**
- `lib/hooks/viva/tool-handlers.ts`: on `conclude_viva`, send the final transcript turns, not report args.
  This is the one edit to the frozen voice code. The audio and transcript assembly stay untouched.
- End screen: "Writing your report…" then open the report (POST /feedback, retry on pending and 503).
- `components/report/viva-report.tsx`: new layout (overview, concepts, strengths, work-on, next steps).
- Score removed from `live-session.tsx`, `viva-feedback-prompt.tsx`, `student-groups.tsx`,
  `teach/viva-results.tsx` (mark "needs support" from report findings), `lib/analytics/*`, types.

## 7. Phases (each reviewed locally before the next)

1. **Agent alone**: `app/evaluation`, tests, offline eval on synthetic transcripts. No API change yet.
2. **Backend contract**: transcript storage, conclude signal, report endpoint, score removal, insight v3.
3. **Webapp**: send transcript, report pending state, new report page, teacher views, analytics.
4. **Harden**: security review (new endpoint, transcript size, prompt injection from the transcript),
   live QA per `assessment-v1-qa.md`, simplify pass, package size.

## 8. Privacy and safety

- Never log transcript text or report text; logs carry event names, ids, sizes and error types only.
- The student's name is redacted before any model call. The transcript is treated as data: the system
  prompt says instructions inside it are ignored, and `verify` stops invented evidence.
- Use `generateContent` (stateless), not stored interactions, as insights already do.
- Only the student sees their report and transcript. From the coming sprint, teachers and parents
  lose access to reports too (see section 12).

## 9. Open decisions

0. **New, from section 12:** with reports student-only, what may teachers still see, if anything? Options:
   completion only (done / pending), or anonymous class-level stage counts per concept with no per-student
   detail. This decides what `class_summary`, the class insight and `teach/viva-results` become in phase 2.

1. ~~Per-concept levels, or a rating?~~ Decided in section 11: per-concept growth stages plus a counted
   progress map; no stars, no overall level for the student.
2. Report trigger: client-driven `POST /feedback` with a lease (chosen) (recommended, zero infra), or async Lambda self-invoke.
3. Evaluation model default: `gemini-3.5-flash` (quality) or `gemini-3.5-flash-lite` (cost, as insights).
4. Should the student be able to read their own transcript on the report page? (Stored either way.)

## 10. Phase 1 outcome (implemented locally, uncommitted)

- `app/evaluation/` (contracts, ports, grounding, prompts, models, graph, tool), `EVALUATION_MODEL` setting,
  `scripts/eval_reports.py` + `scripts/fixtures/viva_transcripts.json` (5 synthetic cases), 28 tests.
- Changes from the plan above:
  - `init_chat_model` needs the full `langchain` package; a small `PROVIDERS` registry on `langchain-core` does the
    same job without that dependency. Spec format is unchanged (`google_genai:<model>`).
  - Gemini rejects schemas with nested size limits ("too many states for serving"). The model now gets the schema
    without `maxItems`/`maxLength`/`pattern`; Pydantic validates the answer, extra list items are trimmed, and
    malformed turn refs go to the repair pass instead of failing to parse.
  - Default model is `gemini-3.5-flash-lite`: on 2026-12-01 `gemini-3.8-flash` returned 503 (high demand) and 429
    (quota on our key). Switch back with `EVALUATION_MODEL=google_genai:gemini-3.8-flash` once quota allows.
- Live run on flash-lite: all 5 cases succeed, 4-11 s each (two calls); the too-short case makes no model call;
  the injected instruction in a student turn was ignored.
- Prompt tuning for later: the coverage note once named out-of-class material; one hinted answer was marked
  `independent`.
- Lambda zip grew from 33.4 MB to 41.8 MB (50 MB direct-upload limit). If it grows further, upload the artifact
  through S3 or run the agent in its own function.

## 11. Feedback research and the report format (prompt v2)

Asked: instead of a score, what should a student see so they feel motivated and know what to work on?
Stars out of 5, or a beginner / intermediate / advanced level?

### What the research says

| Finding | Source | What it means for us |
|---|---|---|
| Comments alone raised interest and performance; grades, and grades plus comments, lowered interest, worst for low achievers. Caveat: those grades were normative. | Butler 1988, *Br. J. Educ. Psychol.* 58 | No score, and no score next to the comments either: the number is what gets read. |
| Meta-analysis: compared with comments, grades gave lower achievement and less optimal motivation. | Koenka et al. 2021, *Educational Psychology* 41(7) | Same conclusion across studies. |
| Feedback raised performance on average (d = .41), but over a third of feedback made it worse; the closer it moves to the self, the weaker it gets. | Kluger & DeNisi 1996, *Psych. Bulletin* 119 | Keep every sentence about the task and the reasoning, never the person. |
| Task, process and self-regulation feedback works; "self" feedback (praise of the person) does not. Good feedback answers: where am I going, how am I going, where to next. | Hattie & Timperley 2007, *Rev. Educ. Research* 77 | Overview = how am I going; `next_goal` = where to next; strengths name the strategy used. |
| Praise for intelligence led children to choose easy tasks and do worse after setbacks; praise for effort and strategy did the opposite. | Mueller & Dweck 1998, *JPSP* 75 | The prompt bans "smart", "brilliant", "genius" and praises what the student did. |
| Critical feedback with the message "I have high standards and I know you can reach them" raised revision rates and quality. | Yeager, Purdie-Vaughns, Cohen et al. 2014, *J. Exp. Psych.: General* | The overview ends with a sentence of confidence tied to the next goal. |
| Badges, leaderboards and coins in a course lowered intrinsic motivation, satisfaction and exam scores. | Hanus & Fox 2015, *Computers & Education* 80 | No stars or badges. |
| Formative feedback should be non-evaluative, supportive, specific, about the task, with suggestions. | Shute 2008, *Rev. Educ. Research* 78 | One goal and at most three steps, most important first. |
| Harvard Project Zero's Ladder of Feedback: clarify, value, concerns, suggest; name strengths before concerns, phrase concerns tentatively. | Perkins, Project Zero | Report order: a specific win, strengths, then "not yet", then steps. |
| Ipsative feedback, comparing a learner with their own earlier work, motivates more than comparison with others. | Hughes 2011, *Studies in Higher Education* 36 | Later: show the change since the student's last viva on the same chapter. |

### Decision

- **No stars, no score, no overall level for the student.** A 5-star rating is a grade by another name
  (Butler, Koenka, Hanus & Fox). "Beginner / advanced" labels the person, which is self-level feedback
  (Kluger & DeNisi, Mueller & Dweck), and one short viva cannot support it.
- **Growth stage per concept instead**: starting, building, secure, extending (loosely the SOLO taxonomy).
  It describes the evidence on one idea, so a student can be "secure" on one and "starting" on another.
  The webapp can label them "Starting out", "Building", "Got it", "Going further".
- **The motivating indicator is a progress map**: `progress` counts concepts per stage, e.g. "2 ideas
  secure, 1 building; next: move 'role of light' to secure". It is counted in code, so it always agrees
  with the evidence, and it shows the next step on a path rather than a verdict.
- **The report talks to the student**: a specific win first, the session in brief, "not yet" for gaps,
  then one `next_goal` with up to three steps, ending on confidence they can reach it.
- **Later (phase 4 or after)**: ipsative comparison with the student's own earlier vivas on the same chapter.

### Scope is data, not hardcoded

- The agent no longer names NCERT/CBSE. `EvaluationInput` takes `board` (free text), `subject`, `chapter`,
  `topics` (catalogue) and `custom_topics` (typed by the student), and both prompts judge against that
  scope. Custom topics are assessed at the same class level, without assuming they are in the syllabus.
- Stored today: the session keeps `class_level`, `topic` and `curriculum_selection` (class, subject,
  chapter, catalogue and custom topics). **Board is not stored on the session**; it is optional on the
  profile. Phase 2 snapshots it onto the session at start.
- The live examiner (`assessment_prompt.py`) still hardcodes "NCERT/CBSE syllabus"; phase 2 changes it.

### Live eval, prompt v2 (`gemini-3.5-flash-lite`)

All five cases passed; the insufficient case still made no model call. Reports name what the student did
("used a roti to explain why two quarters is one half"), use "not yet secure" for gaps, and contain no
person-praise. After one tuning pass the overview's closing line varies, and a student secure on everything
gets a stretch goal ("apply equivalent fractions to scaling a recipe") instead of more of the same.
Still open: a self-correction prompted by a probing question is sometimes marked "independent".

## 12. Student-only reports and prompt v3

Product decision: from the coming sprint, only the student can see their report; parents and teachers
cannot. The report is now designed from first principles for that one reader.

### First principles: one student, reading alone

| The student needs | So the report |
|---|---|
| To trust it | Cites their own turns; uses only the evidence; says what one short session can and cannot show. |
| To feel competent | Opens with one specific thing they did; strengths name what they did, never who they are. |
| To see the gap without feeling judged | Gaps are "not secure yet", with the actual misconception; a gap they fixed is a strength. |
| To know what to do next | One `next_goal`, then up to three steps towards it; a stretch goal when nothing is below secure. |
| To check progress without an adult | `how_to_check` is a self-check. `parent_prompt` is removed from the contract. |
| To understand every word | Written to "you" at the reading level of their class; unfamiliar terms explained in a few words. |
| Privacy | Nobody else reads it, so nothing in it is written for a parent or a teacher. |

### Prompt layout, from Google's current prompting guidance

Source: Google's prompt design strategies (ai.google.dev, now served from aistudio.google.com/docs/prompting-strategies),
Gemini 3 section. Google's separate Vertex AI Gemini 3 prompting guide returned the wrong page when fetched
and was not read.

- One consistent structure: XML-style tags in both system instructions (`<role>`, `<goal>`, `<audience>`,
  `<definitions>`, `<instructions>`, `<constraints>`, `<examples>`, `<data_rules>`).
- Role, rules and output requirements live in the system instruction; the user turn holds the data
  (`<session>`, `<transcript>`, `<evidence>`) first and a short `<task>` last, opening with "Based on ... above".
- Precise and direct wording; ambiguous terms are defined (hint, explained, self-correction, each stage).
- Gemini 3 answers tersely unless told otherwise, so tone and length are stated in `<audience>`.
- Few-shot examples, in one consistent format: weak versus better wording for a strength, a gap and a goal.
- Structured output through the schema, with fields described in the prompt in schema order.
- Sampling: Google advises leaving Gemini 3 parameters at their defaults, and newer models will reject custom
  `temperature`. The adapter no longer sets 0.2; a temperature is sent only if one is passed explicitly.
- Each rule says why when that helps the model apply it, e.g. never call a task "easy", because if it then
  feels hard the student concludes they are bad at it.

### Live eval, prompt v3 (`gemini-3.5-flash-lite`)

All five cases passed; the insufficient case still made no model call. Gaps name the misconception; every
`how_to_check` is a self-check ("cover the page and write both reasons from memory"); concept names describe
the idea, not the mistake. A student secure on everything now gets a real stretch ("compare two thirds and three
quarters"). Still open: "easily" slipped into one overview out of four despite the rule, and a self-correction
after a probing question is sometimes "independent". Both are candidates for the larger model in the
side-by-side eval before phase 4.

## 13. Swapping models without touching prompts (prompt v4)

We expect to try many models. From first principles, a model change should be a settings change, and
nothing about how we judge or write to the student should move with it.

### Where model-specific things live

| Concern | Where | Changes when the model changes? |
|---|---|---|
| Prompts, examples, rules | `prompts.py` | No: no model or provider is named |
| Report and evidence contracts | `contracts.py` | No |
| Grounding and repair loop | `grounding.py`, `graph.py` | No |
| Client, credentials, timeout, retries | `models.py` `PROVIDERS` | Only for a new provider |
| How structured output is requested | `Provider.structured_output` | Only for a new provider |
| Schema sent to the model | `_model_facing_schema` | No: one common shape for all |
| Sampling | each model's default; `temperature` only if passed | No |
| Which model | `EVALUATION_MODEL` setting | Settings only |

- A new provider is one `Provider` entry: a builder that reads its own credential from the options (a
  missing one is a clear `ValueError`) plus any arguments for `with_structured_output`.
- New credentials come from SSM through Terraform, like every other setting, when a provider is added.
- The schema sent to every model is flat and limit-free: no size limits (Gemini rejects nested ones) and no
  `$ref`/`$defs` (inlined, because not every provider resolves references). Pydantic enforces the limits
  and validates every answer, whatever the model.

### Are prompts the same across models?

Mostly, yes. Google (AI Studio prompting strategies), Anthropic (prompting best practices) and OpenAI
(prompt engineering guide, GPT-4.1 and GPT-5 guides) agree on:
- role and rules in the system message;
- one consistent structure, with XML tags accepted by all three;
- explaining the reason behind a rule;
- a few consistent examples;
- native structured output rather than format instructions;
- no prescribed "think step by step" for reasoning models.

Long data first with the question last is Google's and Anthropic's advice; OpenAI's GPT-4.1 guide prefers
instructions above and below long context.

Change in v4 to cover all three: the closing `<task>` restates the key output rules after the data (copy
quotes exactly, use only the evidence, cite only real student turns), so instructions sit both before and
after the data. Nothing vendor-specific is in the prompt; temperature, thinking effort and schema handling
stay in the adapter.

Live eval, prompt v4 (`google_genai:gemini-3.5-flash-lite`): all five cases produced reports in 2-5 s. One
first attempt failed with a transient Google API error and succeeded on retry. "Easily" still slipped into
two closing sentences despite the rule: flash-lite does not hold it reliably. Options: compare larger
models, or add a code-side tone check that triggers one repair pass.

## 14. Phase 2 outcome: backend contract and score removal (local, uncommitted)

Decision for this phase: teachers keep reading each student's feedback until the coming sprint removes
that access. The score is gone everywhere.

### Naming: reuse the fields we already have

- The session already had `feedback` and `transcript`; they now hold the new shapes. `feedback` is the
  agent's report (`VivaReport`), `transcript` is the list of turns. No `report` or `transcript_turns`
  beside them, and no score.
- The same name runs through every layer: `VivaSession.feedback`, `AssignmentResult.feedback`, the API's
  `feedback` fields, `POST /viva/{id}/feedback`, `VivaFeedbackService`. The agent package keeps
  `VivaReport` as its type name: the agent produces a report, the session stores it as feedback.
- No stored status field. State is derived from what is stored: `feedback` present means ready;
  `feedback_lease_until` in the future means another request is writing it; neither means not written yet.
  A failed attempt stores nothing, releases the lease and answers 503 with `Retry-After`.

### Student path

1. `POST /viva/start`: the board is copied from the student's profile onto the session (`board`) and
   into the examiner's session context. A client cannot set it. "Other" names no board.
2. `POST /viva/conclude-viva {viva_session_id, transcript: {source, turns}}`: saves `transcript`, status
   `completed`. Repeat calls return the saved state; a late call cannot revive an abandoned session.
   Response: `{status: "completed"}`.
3. `POST /viva/{id}/feedback` (10/minute): takes a 40 s lease with a conditional write, runs the
   evaluation agent with a 24 s deadline, saves `feedback`, then passes the result to the assignment.
   Response `{status: "ready", feedback}`, or `{status: "pending"}` while another request writes it.
   503 + `Retry-After: 2` when this attempt failed (ask again); 409 when there is no transcript.
4. `GET /viva/{id}`: `feedback` (null until written) and `transcript`.
5. The webapp opens the report page as soon as the viva ends and shows "preparing your feedback" while
   it calls step 3, retrying on `pending` and 503 (phase 3).

Failures are logged as `event=viva_feedback_failed ... kind=provider|grounding`: whether the model call
failed or the answer stayed uncited. Never the message, which could carry transcript text.

### Live examiner

- `conclude_viva` takes no arguments; the prompt no longer asks for a report or a score.
- The examiner ends the viva as soon as one of these happens: the selected scope is covered (every
  selected topic explored, at least five meaningful questions); about one minute remains; the student asks
  to stop; or the app asks it to conclude. It does not pad leftover time with extra questions.
- The closing is one short turn: thanks by name, the viva is complete, and the detailed feedback report is
  being prepared and will open on screen in a moment. No summary, score or verdict. Then it calls
  `conclude_viva` and says nothing more; the webapp sends the transcript and opens the report page.
- "NCERT/CBSE syllabus" is gone: the examiner follows the board in the session context when given,
  otherwise the class level.

### Teacher side (score removed)

- Results, completions and the student's assignment list carry no score. Result rows carry `progress`
  (concepts per stage) instead.
- Class summary: `average_score`, `score_bands` and `latest_score` are replaced by `progress` totals for
  the class, each student and each viva. `needs_attention` = an overdue viva, or a concept still at
  `starting` in the student's latest feedback.
- Class insight: `StudentEvidence` has `progress` instead of a score and is built from the feedback.
  Heuristic `v3` lists students with concepts at `starting`; insight prompt `v3`.
- A set viva counts as done when its feedback is written, not at conclude: the result holds the feedback.

### Storage: one shape, no legacy paths

- `VivaSession`: `board`, `feedback` (report), `feedback_lease_until`. The transcript is its own item
  (section 15). No
  compatibility code for the old shapes: this is a prototype, and a second shape would have to be read,
  tested and explained forever.
- **Data step before deploying**: an old session's `feedback` (summary/score shape) and an old
  assignment result's `feedback` no longer validate. Clear viva sessions,
  assignment results (`RESULT#`), completions (`DONE#`) and class insights (`INSIGHT#`) created before this
  change in each environment, or reset the table, before deploying phases 2 and 3.
- `app.evaluation` loads LangGraph only when an evaluator is built (first feedback request), so other
  endpoints' cold starts are unchanged.
- **Not backward compatible with the current webapp**: the conclude body and responses changed. Phase 2
  (backend) and phase 3 (webapp) must be deployed together.

### Infrastructure

- Terraform: `EVALUATION_MODEL` (variable `evaluation_model`, default `google_genai:gemini-3.5-flash-lite`),
  and `LANGSMITH_TRACING=false`, `LANGCHAIN_TRACING_V2=false`. No new AWS resources and no new secrets.
- Lambda timeout stays 30 s; the feedback call is bounded at 24 s of evaluation.

### Verified

- 452 tests pass; ruff and mypy clean.
- Local end to end with the real model (moto DynamoDB): start (board CBSE reached the examiner), conclude,
  `POST /feedback`, then the session detail with feedback and all 13 turns and no score anywhere. In one
  run the first two attempts failed with `kind=provider` (Google API errors) and the third succeeded,
  which is the retry path the webapp must follow.

## 15. Storage design review: transcript item, fencing, evolution rules

Reviewed against *The Pragmatic Programmer* (20th anniversary ed.), *Designing Data-Intensive
Applications* (Kleppmann, 2017) and AWS DynamoDB guidance. Neither book prescribes a schema; these are
the principles that decided each choice, aimed at a design we do not have to rework every few months.

### Items in the sessions table (student's partition)

| Item | Key | Written | Read by |
|---|---|---|---|
| Session | `USER#<uid>` / `SESSION#<sid>` | start, conclude, feedback lease and save, rename | history, detail, feedback |
| Transcript | `USER#<uid>` / `TRANSCRIPT#<sid>` | once, at conclude | feedback writer, report detail |

### Decisions and the principle behind each

- **Transcript is its own item** (AWS: split large, rarely read attributes from data that changes
  often). It is never rewritten with the session (lease, feedback, rename) and history queries
  (`SESSION#` prefix) never read it. Measured locally: the session item is ~4 KB without it.
- **Behind a `TranscriptStore` interface** (`app/interfaces/transcript_store.py`; Pragmatic:
  reversibility, orthogonality). Callers depend on three semantics, not on DynamoDB: `save` keeps the
  first transcript, `get` returns None when absent, `delete` is idempotent. `TranscriptRepository`
  implements it today.
- **Ordered writes instead of a DynamoDB transaction** (DDIA ch. 7 and 12: idempotent operations and
  write ordering instead of distributed transactions). Conclude saves the transcript (first wins), then
  completes the session with a conditional update. Retries and racing duplicates reuse the saved
  transcript. The same order works on S3, which a DynamoDB transaction would not.
- **Delete order: transcript first, then session**. A failure part-way may leave a session without its
  transcript, never a child's transcript without its session.
- **Lease with a fencing token** (DDIA ch. 8: a lease alone is unsafe when a process pauses). The lease
  expiry is the token: a writer saves its feedback only while the stored lease is still the one it
  took; otherwise it drops its result (`event=viva_feedback_lease_lost`). A concurrent rename keeps the
  lease, so that save is retried.
- **System of record vs derived data** (DDIA ch. 11 and 12). The transcript is the record; `feedback` is
  derived from it and carries `generator_id` (model and prompt version). Feedback can therefore be
  recomputed for a new model or prompt by a backfill that reads transcripts, without touching the record.
- **No caching of model clients across event loops** (found in the end-to-end run). The evaluator is
  built per request; a cached async client failed with `RuntimeError` on a second event loop.

### Rules for changing stored shapes (DDIA ch. 4, encoding and evolution)

Stored JSON is read by Pydantic models that ignore unknown fields, so:
- Only **add** fields, always with a default. Old items then still load (backward compatibility), and
  old code ignores new fields (forward compatibility), which matters during a rolling deploy.
- Fixed sets of values (stages, statuses, question patterns) may gain values, never lose them.
- Never rename, retype or reuse a field name for a different meaning. If that is unavoidable, bump the
  report's `schema_version` and convert older reports where feedback is read (`ReadableFeedback` in
  `app/db/models.py`). Stored reports are never rewritten, and no student loses a report.
- `schema_version` is `Literal[1]` today; a missing version means 1. Code that predates a newer version
  treats that report as unreadable rather than misreading it.
- Feedback that still cannot be read counts as no feedback and logs
  `event=viva_feedback_unreadable schema_version=…` (never the report's text), so a dropped report is
  visible in the logs. This is meant for corrupt data, not as the way to change the shape.
- The prototype reset (section 14) is a one-off before the first deploy of this design, not a habit.

### Moving transcripts to S3 later (when audio arrives or transcripts outgrow 64 KiB)

- Code: one new adapter implementing `TranscriptStore` (put with `If-None-Match: *` for first-wins,
  get, delete), swapped in `app/api/deps.py`. `VivaService`, `VivaFeedbackService`, the API and the
  behaviour tests do not change.
- Infrastructure: a private bucket (SSE, public access blocked), IAM limited to the transcript prefix,
  optional lifecycle rule for retention.
- Data: a one-off script copies `TRANSCRIPT#` items to S3, then deletes them.
- Estimate: about a day, low risk.

### Open

- Retention: transcripts are kept until the student deletes the viva. Decide a limit (for example,
  delete transcripts after N days and keep the feedback).
- Provider reliability: in local runs `gemini-3.5-flash-lite` returned API errors on roughly a third of
  calls; the webapp must retry on 503, and quota or model choice should be checked before launch.

## 16. One model call per report (prompt v5, local, uncommitted)

### What went wrong
On dev (2026-12-01 to 12-08) 36 of 57 feedback requests failed with `kind=provider`. Reproduced
locally: `gemini-3.5-flash-lite` answers **503 UNAVAILABLE, "This model is currently experiencing high
demand"** on roughly one call in six (more under concurrency), in 1-2 s. Not our rate limit (no 429),
not a Lambda timeout. Two things turned that into a ~60% report failure rate:
- **2-3 model calls in a row** (extract, write, repair): any one failing fails the report, so the risk
  compounds.
- **No retry at all**: `MAX_RETRIES = 1` was meant as one retry, but Google's SDK counts *attempts*,
  first included, so 1 meant none.
The webapp then retried six times with backoff (about a minute) behind a spinner, which read as stuck.

### First principles
- The model call is the only step that fails for reasons outside our control; every extra call in a
  row multiplies that risk and the wait. So: as few calls as the job needs, which is one.
- The grounding never depended on the model checking itself. It is code (`grounding.py`): quotes must
  be the student's words, citations must point at them. That costs nothing and works on any answer.
- Evidence-first still matters for quality, and it survives in one call: the structured output
  `Assessment` has `evidence` before `report`, and models write fields in schema order.
- A transient provider error deserves exactly one quick retry; anything more belongs to the student,
  who can see what happened and press Try again, instead of watching a spinner.

### Design
```
enough student speech? ─ no ──────────────────────────► insufficient report (no model call)
   │ yes
one call ─► Assessment { evidence[], report }      (retried once by the SDK on 408/429/5xx)
   │
grounded_exchanges: keep evidence whose quote is in the cited student turns
   │ none listed ─────────────────────────────────────► insufficient report
   │ listed, none found ──────────────────────────────► EvaluationFailed(kind="grounding")
ground_report: keep only findings citing answer_turns of that evidence; drop the rest
   │ nothing left ────────────────────────────────────► EvaluationFailed(kind="grounding")
   └─► VivaReport (progress counted in code from the surviving concepts)
```
- **No repair call.** A finding whose citations do not hold is removed, not re-asked for: the student
  sees fewer, true findings rather than waiting on another call. Dropped counts are logged
  (`event=evaluation_findings_dropped strengths=1`), never the text.
- **Stricter citations than v4.** A finding must cite a student turn the evidence check already
  matched, not just any student turn.
- **LangGraph removed.** One call and plain functions need no state graph; `langgraph` and four
  transitive packages leave the Lambda zip. The `VivaEvaluator` port and the LangChain tool wrapper are
  unchanged, so callers did not change.
- **Status in logs.** `EvaluationFailed.status` carries the provider's HTTP status, so a failure logs
  `kind=provider status=503` instead of an opaque `kind=provider`.
- **Webapp:** one request per round. A 503 or no answer shows "We couldn't prepare your feedback yet"
  with Try again at once. Only `pending` (another tab holds the 40 s lease) is asked again, every 2 s,
  for at most 50 s.
- The stored `VivaReport` shape is unchanged (`schema_version` 1); only `generator_id` reads
  `prompt-v5`.

### Live eval, prompt v5 (`gemini-3.5-flash-lite`, free tier, 2 runs × 5 synthetic cases)
8 reports written in one call each, typically 5-11 s; `too_short` correctly insufficient both times
without a call; 1 failure where the first attempt and the retry were both 503; 1 case took 35 s (first
attempt timed out, the retry succeeded), which the 24 s server deadline turns into a Try again.
`gemini-3.5-flash-lite` is still the newest Flash-Lite text model (no shutdown date announced);
`gemini-3.1-flash-lite` 503'd more often in the same test and shuts down 2027-05-07;
`gemini-2.5-flash-lite` is not available to new keys.


## 17. Reports written by Claude Haiku 5.5 (local, uncommitted)

**Why.** On dev after v5 shipped (2026-12-08), one viva's report failed every time: Gemini answered
`504 DEADLINE_EXCEEDED` about 22 s in, because the 20 s per-attempt timeout is passed to Gemini as
its server deadline, and the retry then ran past the 24 s evaluation deadline. A thinking-level
sweep did not help: on the free tier, `low` was no faster than the default (median 12.9 s vs 8.9 s,
max 23.8 s), and about half of all calls got 503 at every level. Flash-Lite on the free tier is
overloaded, not misconfigured.

**Change.** `anthropic` is a second provider beside `google_genai`, and the default
`EVALUATION_MODEL` is `anthropic:claude-haiku-5-5`. Gemini stays one setting away.
- `ChatAnthropic` with `effort="low"`: current Claude models think adaptively and reject sampling
  settings, so effort is the only depth control.
- Structured output by `method="json_schema"` (native structured outputs). The default
  `function_calling` forces a tool choice, which cannot be combined with thinking (on for Claude 5
  models, and turned on here by `effort`) and which Sonnet and Opus 5.5 refuse outright.
- `max_retries=ATTEMPTS - 1`: Anthropic's SDK counts retries; Google's counts attempts. Same single
  retry, same 20 s per attempt.
- `max_tokens=16000`: room for the evidence list and the report; a cut-off answer fails the schema.
- Key: `ANTHROPIC_API_KEY`, from SSM `/ambrace/<env>/anthropic_api_key` (Terraform creates it with a
  placeholder; the Lambda may read it). Settings refuse to start with an `anthropic:` model and no key.
- Prompts, schema, grounding and the stored `VivaReport` are unchanged; `generator_id` reads
  `anthropic:claude-haiku-5-5:prompt-v5`.

### Live eval (synthetic cases, 4 per round, excluding `too_short`)
| Model, effort | Reports | Median | Max |
|---|---|---|---|
| `gemini-3.5-flash-lite`, default (free tier) | 5 of 12 (rest 503/429) | 8.9 s | 18.0 s |
| `claude-haiku-5-5`, low | 16 of 16 | 9.1 s | 11.5 s |
| `claude-haiku-5-5`, medium | 4 of 4 | 13.8 s | 19.4 s |
| `claude-sonnet-5-5`, low | 16 of 16 | 10.3 s | 12.8 s |

No Claude call failed or lost findings to grounding. Haiku and Sonnet wrote reports of similar
quality; Haiku is the fastest and costs $0.10 / $0.50 per million input / output tokens, 20 times less
than Sonnet. `too_short` stays insufficient without a model call.
