# Student Memory (Backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the backend a per-student, per-chapter learner record that is written after each report, read by the examiner prompt and the report, and served to the student's progress screen.

**Architecture:** A second DynamoDB table holds one derived record per student and chapter. Pure functions in `app/domain/learning.py` do all merging and key resolution; a repository does fenced transactional writes; a small service implements the `LearnerMemory` protocol that the feedback service, viva service, account service and one new route depend on. No model call, queue or new vendor.

**Tech Stack:** Python 3.13, FastAPI, pydantic v2, boto3 (low-level DynamoDB client), moto, pytest (sync tests with `asyncio.run`), Terraform.

**Spec:** `docs/student-memory-design.md` (draft 2). Read it first. This plan covers its rollout steps 1 and 2 and the backend half of step 3 (the `GET /me/learning` route). The web and mobile screens get their own plans after their visual design pass.

## Global Constraints

- Work on a branch `Ambrace-<ticket>-student-memory` cut from the latest `origin/master` (Task 0). **Never commit or push unless Kaushal asks.** Each task ends with a checkpoint, not a commit. Stage files by name only, never `git add -A`.
- No new dependency. No model call for memory. No change to any frozen webapp voice-engine file.
- Report schema: optional fields with defaults only (`contracts.py:204-212`). `schema_version` stays 1.
- Logs carry `event=<name>` plus counts and `error_type` only. Never a concept name, key, stage, user name or report text.
- New constructor parameters are trailing and optional: `VivaService`, `VivaFeedbackService` and `AccountService` are called positionally in `deps.py` and in about 30 tests.
- Tests are plain sync functions that call `asyncio.run(...)`; each test module defines its own moto fixture. There is no pytest-asyncio.
- All checks must pass before a checkpoint: `uv run ruff format .`, `uv run ruff check --fix .`, `uv run mypy`, `uv run pytest`.
- Infra changes are planned and applied only through the GitHub Actions workflows. Do not run `terraform apply`.
- Exact values from the spec, used throughout:
  `MAX_CONCEPTS = 40`, `HISTORY_LENGTH = 5`, `MAX_SOURCES = 30`, `MAX_CONCEPT_NAME = 120`, `SLUG_MAX = 80`, `PRIOR_MAX_CONCEPTS = 10`, `PRIOR_MAX_CHARS = 1500`, `MEMORY_READ_TIMEOUT_SECONDS = 1`, `MERGE_ATTEMPTS = 3`, `MAX_RECORD_BYTES = 80 * 1024`, key prefix `LEARN#`, minted key prefix `c-`.

## Where the plan refines the spec

These follow from the code and from the plan's independent review, and are written back into the design doc in Task 11.

1. **Lost lease.** The spec says to skip `record` when the lease was lost. `_save` gives no such signal. Instead, evidence is always built from the session `_save` returned: if it holds a keyed report, that report is recorded. Replace-by-source makes this safe whichever writer won.
2. **Viva deletion forgets twice.** Before the session delete (a failure fails the delete, so the student can retry while the session still exists) and again after it (best effort; it catches a `record` that committed in between).
3. **Two settings.** `MEMORY_TABLE_NAME` (optional; unset means no memory at all, which keeps tests and local runs working) and `LEARNER_MEMORY_ENABLED` (bool, default false). Forgetting and the account sweep depend only on the table being set.
4. **An unreadable stored record** is treated as empty but keeps its revision, so the next write replaces it instead of conflicting forever.
5. **A repeat `record` that changes nothing writes nothing.** The repeat path costs one read.
6. **The prompt cap is measured as the prompt serialises it**, `json.dumps(..., ensure_ascii=True)`, so Hindi names count at their escaped length.
7. **A key reaches a saved report only through code.** `concept_key` is in the schema the model fills on every call, so when memory was not recalled (off, no table, typed topic, unknown chapter, failed read) code clears whatever the model wrote.
8. **No key is minted for an untested concept.** Only staged findings carry keys.
9. **The worst-case record is about 75 KB, not 50 KB**, because Hindi names and keys cost three bytes a character. The byte budget is 80 KiB.
10. **Erasure.** Version 1 has no per-user off switch: memory is removed with the viva and with the account. A swept record would be rebuilt by the student's next viva.

## Review Focus

Inputs the spec implies but does not spell out. Each has a test in the task named.

1. A stored record that no longer validates (schema change, hand edit): memory keeps working for that chapter and the next write replaces it. Task 4.
2. A viva whose `ended_at` is missing: evidence uses `started_at`, never the current time, so recording twice is still idempotent. Task 7.
3. Observations dated in the future relative to "now" (out-of-order arrival, clock skew): `days_ago` is never negative. Task 2.
4. A concept name longer than 120 characters or made only of punctuation: truncated, or left without a key; never an error. Task 2.
5. DynamoDB throttling on the 5-unit table during a class's set viva: the student's report is still returned and the failure is one log line. Task 7.

## File Structure

| File | Responsibility |
|---|---|
| Create `app/domain/learning.py` | Record models, evidence model, all pure functions (merge, forget, keys, previous stages, prompt block) |
| Create `app/interfaces/learner_memory.py` | The `LearnerMemory` protocol |
| Create `app/db/learning_repository.py` | Reads, fenced transactional write, delete, per-user sweep on the memory table |
| Create `app/services/learner_memory_service.py` | Implements the protocol: read-merge-write loop, the enabled gate |
| Create `app/schemas/learning.py` | Response models for `GET /me/learning` |
| Modify `app/curriculum/resolve.py` | `known_chapter`, `stored_chapter` |
| Modify `app/evaluation/contracts.py`, `prompts.py` | `KnownConcept`, `known_concepts`, `concept_key`, `previous_stages`, prompt wording, `PROMPT_VERSION` |
| Modify `app/services/viva_feedback_service.py` | Recall, stamp keys, set previous stages, remember |
| Modify `app/services/assignment_service.py` | Teacher copy without `previous_stages` |
| Modify `app/services/viva_service.py`, `app/schemas/viva.py`, `app/services/assessment_prompt.py` | `prior_learning` at viva start; forget on delete |
| Modify `app/services/account_service.py` | Memory sweep |
| Modify `app/api/deps.py`, `app/api/v1/me.py`, `app/core/config.py` | Wiring, route, settings |
| Modify `infra/app/dynamodb.tf`, `main.tf`, `variables.tf`, `tests/app.tftest.hcl` | Table, IAM, env, variable |
| Tests: `tests/test_learning_domain.py`, `test_learning_repository.py`, `test_learner_memory_service.py`, `test_learning_api.py` (new); additions to `test_evaluation_agent.py`, `test_viva_feedback_service.py`, `test_assignment_api.py`, `test_session_repository.py`, `test_account_deletion.py`, `test_assessment.py` | |

---

### Task 0: Ticket and branch

- [ ] **Step 1:** Ask Kaushal for the Jira ticket number (or to create one, assigned to him).
- [ ] **Step 2:** `git fetch origin`, then `git switch -c Ambrace-<ticket>-student-memory origin/master`. The untracked files `docs/student-memory-design.md` and `docs/student-memory-plan.md` come along.
- [ ] **Step 3:** `uv sync --frozen && uv run pytest -q`. Expected: all pass. This is the baseline.

---

### Task 1: Record models and the merge

**Files:** Create `app/domain/learning.py`; Test `tests/test_learning_domain.py`.

**Interfaces — Produces:**

```python
Source = Literal["viva", "chat"]

class ChapterRef(BaseModel, frozen=True):
    subject_id: str
    class_level: int
    chapter_id: str

class Observation(BaseModel):
    source: Source
    source_id: str
    at: datetime.datetime
    stage: Stage          # from app.evaluation.contracts
    support: Support

class ConceptLearning(BaseModel):
    key: str
    name: str             # at most MAX_CONCEPT_NAME
    history: list[Observation]      # sorted by `at`, newest HISTORY_LENGTH

class SourceRef(BaseModel):
    source: Source
    source_id: str
    at: datetime.datetime

class ChapterLearning(BaseModel):
    schema_version: Literal[1] = 1
    class_level: int
    subject_id: str
    subject_name: str
    chapter_id: str
    chapter_name: str
    updated_at: datetime.datetime
    sources: list[SourceRef] = []           # newest MAX_SOURCES
    concepts: dict[str, ConceptLearning] = {}
    revision: int = Field(default=0, exclude=True)   # storage only, like VivaSession.revision

class EvidenceFinding(BaseModel):
    concept_key: str
    name: str
    stage: Stage
    support: Support

class LearningEvidence(BaseModel):
    source: Source
    source_id: str
    at: datetime.datetime
    chapter: ChapterRef
    subject_name: str
    chapter_name: str
    findings: list[EvidenceFinding]

def merge_evidence(record: ChapterLearning | None, evidence: LearningEvidence, now: datetime.datetime) -> ChapterLearning
def forget_source(record: ChapterLearning, source: Source, source_id: str) -> ChapterLearning | None
def current(concept: ConceptLearning) -> Observation     # the newest observation
```

`merge_evidence` rules, in order: start from `record` or an empty one built from the evidence; remove every observation and `SourceRef` with this `source_id` (replace by source); add one observation per finding, keeping the first if two findings share a key; sort each history by `at` and keep the newest `HISTORY_LENGTH`; add the `SourceRef`, sort by `at`, keep the newest `MAX_SOURCES`; always set `subject_name` and `chapter_name` from the evidence (the catalog's current names); while there are more than `MAX_CONCEPTS` concepts drop the one whose newest observation is oldest; set `updated_at = now` and carry `revision` over unchanged. Names are cut to `MAX_CONCEPT_NAME`. A new observation for an existing key keeps the stored name.

`forget_source` scans every history (never trusts `sources`), drops concepts left empty, removes the `SourceRef`, and returns `None` when no concept remains.

- [ ] **Step 1: Write the failing tests** in `tests/test_learning_domain.py`. Helpers: `ref()` returns `ChapterRef(subject_id="science", class_level=10, chapter_id="ch-06-life-processes")`; `evidence(source_id, at, **stages)` builds findings from `key=stage` pairs with `support="independent"`; `T0 = datetime(2026, 12, 1, tzinfo=UTC)`.

```python
def test_a_first_viva_creates_the_record():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    assert current(record.concepts["c-osmosis"]).stage == "building"
    assert [s.source_id for s in record.sources] == ["s1"]


def test_recording_the_same_viva_twice_changes_nothing():
    once = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    twice = merge_evidence(once, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    assert twice.model_dump(exclude={"updated_at"}) == once.model_dump(
        exclude={"updated_at"}
    )


def test_a_rewritten_report_replaces_the_earlier_one():
    first = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    again = merge_evidence(first, evidence("s1", T0, **{"c-diffusion": "secure"}), T0)
    assert set(again.concepts) == {"c-diffusion"}


def test_an_older_viva_arriving_late_does_not_become_the_current_stage():
    newer = merge_evidence(
        None, evidence("s2", T0 + DAY, **{"c-osmosis": "secure"}), T0
    )
    both = merge_evidence(newer, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    assert current(both.concepts["c-osmosis"]).stage == "secure"
    assert [o.source_id for o in both.concepts["c-osmosis"].history] == ["s1", "s2"]
```

Also, one test each, asserting the stated outcome:
- `test_history_keeps_the_newest_five`: 7 vivas on one key leave 5 observations, the latest 5 by `at`.
- `test_two_findings_with_one_key_record_one_observation`: the first finding's stage is kept.
- `test_the_concept_seen_longest_ago_makes_room_at_the_cap`: 41 distinct keys leave 40 and drop the key with the oldest newest-observation.
- `test_sources_keep_the_newest_thirty`.
- `test_a_long_name_is_cut_to_the_limit`: a 300-character name is stored as 120 characters.
- `test_forgetting_a_viva_removes_its_observations_everywhere`: after 31 vivas (so `s1` has left `sources`) where `s1` alone observed `c-rare`, `forget_source(record, "viva", "s1")` has no `c-rare`.
- `test_forgetting_the_only_viva_leaves_nothing`: returns `None`.
- `test_forgetting_an_unknown_viva_returns_the_record_unchanged`.
- `test_the_revision_is_carried_through_a_merge`: `record.revision = 4` in, 4 out.

- [ ] **Step 2: Run** `uv run pytest tests/test_learning_domain.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement** the models and the three functions in `app/domain/learning.py`. Module docstring states that the record holds a stage per concept on a date and no other text about the student.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Checkpoint.** `uv run ruff format . && uv run ruff check --fix . && uv run mypy`.

---

### Task 2: Concept keys, previous stages and the prompt block

**Files:** Modify `app/domain/learning.py`; Test `tests/test_learning_domain.py`.

**Interfaces — Consumes:** Task 1 models. `ConceptFinding.concept_key` and `VivaReport.previous_stages` do not exist until Task 6, so the functions here take and return plain values, not reports.

**Produces:**

```python
def concept_slug(name: str) -> str
    # NFC, casefold; keep characters where ch.isalnum() or unicodedata.category(ch).startswith("M");
    # every other run becomes one "-"; strip "-"; cut to SLUG_MAX. "" when nothing is left.

def resolve_keys(findings: list[tuple[str | None, str, bool]], offered: set[str]) -> list[str | None]
    # One entry per finding, in order: (returned_key, name, staged).
    # An unstaged finding always gets None: no key is minted for a concept that was not tested.
    # For a staged finding: a returned key not in `offered` counts as None; a None key is minted as
    # "c-" + concept_slug(name), or stays None when the slug is empty; a key already given to an
    # earlier finding becomes None.

def dropped_as_padding(returned_key: str | None, staged: bool, offered: set[str]) -> bool
    # True for an unstaged finding whose returned key is in `offered`.

def known_concepts(record: ChapterLearning | None) -> list[tuple[str, str]]     # (key, name), newest first

def previous_stages(record: ChapterLearning | None, keys: list[str], source_id: str, before: datetime.datetime) -> dict[str, Stage]
    # For each key: the stage of the newest observation with at < before and source_id != this one.

def prior_learning_block(record: ChapterLearning | None, now: datetime.datetime) -> dict[str, object] | None
```

`prior_learning_block` returns `None` for no record or no concepts. Otherwise:

```python
{"vivas_on_this_chapter": len(record.sources),
 "last_viva_days_ago": <days since the newest source, floor, never below 0>,
 "concepts": [{"concept": name, "stage": stage, "support": support, "days_ago": n}, ...]}
```

Order: concepts whose current stage is `starting` or `building` first, most recent first; then `secure` and `extending`, longest ago first. Take at most `PRIOR_MAX_CONCEPTS`. Then, while `len(json.dumps(block, ensure_ascii=True)) > PRIOR_MAX_CHARS`, drop the last concept entry. If no entry fits, return `None`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_hindi_name_gets_its_own_key():
    assert concept_slug("प्रकाश संश्लेषण") != ""
    assert concept_slug("प्रकाश संश्लेषण") != concept_slug("श्वसन")


def test_punctuation_alone_makes_no_key():
    assert concept_slug("?!…") == ""


def test_the_same_idea_typed_differently_is_one_key():
    assert (
        concept_slug("Light  Reaction!")
        == concept_slug("light reaction")
        == "light-reaction"
    )


def test_a_key_the_model_invented_is_not_trusted():
    assert resolve_keys([("c-made-up", "Osmosis", True)], offered={"c-diffusion"}) == [
        "c-osmosis"
    ]


def test_an_offered_key_is_kept():
    assert resolve_keys(
        [("c-diffusion", "Diffusion", True)], offered={"c-diffusion"}
    ) == ["c-diffusion"]


def test_a_second_finding_with_the_same_key_gets_none():
    assert resolve_keys([(None, "Osmosis", True), (None, "osmosis", True)], set()) == [
        "c-osmosis",
        None,
    ]


def test_a_tested_finding_keeps_the_key_over_an_untested_one():
    assert resolve_keys([(None, "Osmosis", False), (None, "osmosis", True)], set()) == [
        None,
        "c-osmosis",
    ]


def test_a_remembered_concept_that_was_not_tested_is_padding():
    assert dropped_as_padding("c-diffusion", staged=False, offered={"c-diffusion"})
    assert not dropped_as_padding(None, staged=False, offered={"c-diffusion"})
    assert not dropped_as_padding("c-diffusion", staged=True, offered={"c-diffusion"})
```

Also:
- `test_a_slug_is_cut_to_eighty_characters`.
- `test_previous_stage_is_the_newest_before_this_viva`: with `s1` (starting, T0) and `s2` (building, T0+1d), asking for `s3` before T0+2d gives `building`; asking for `s2` before T0+1d gives `starting`; a key with no earlier observation is absent from the dict.
- `test_no_record_means_no_previous_stages`: returns `{}`.
- `test_the_block_lists_weak_concepts_first_then_the_stalest_secure_ones`.
- `test_the_block_holds_at_most_ten_concepts`.
- `test_the_block_drops_whole_entries_to_fit_the_cap`: 10 Devanagari names of 100 characters each; `len(json.dumps(block, ensure_ascii=True)) <= 1500` and every remaining name is intact.
- `test_days_ago_is_never_negative`: `now` earlier than the observation gives `0`.
- `test_no_record_means_no_block`: `None`.

- [ ] **Step 2: Run** `uv run pytest tests/test_learning_domain.py -q`. Expected: the new tests fail on import.
- [ ] **Step 3: Implement** the six functions.
- [ ] **Step 4: Run.** Expected: all pass.
- [ ] **Step 5: Checkpoint** (format, lint, mypy).

---

### Task 3: Settings, table and IAM

**Files:** Modify `app/core/config.py`, `.env.example`, `infra/app/dynamodb.tf`, `infra/app/main.tf`, `infra/app/variables.tf`, `infra/app/tests/app.tftest.hcl`; Test `tests/test_runtime_config.py`.

**Interfaces — Produces:** `settings.MEMORY_TABLE_NAME: str | None` and `settings.LEARNER_MEMORY_ENABLED: bool`.

- [ ] **Step 1: Write the failing settings test** in `tests/test_runtime_config.py`, following the existing `Settings(_env_file=None, ...)` pattern:

```python
def test_learner_memory_is_off_and_tableless_by_default():
    settings = Settings(_env_file=None, DYNAMODB_TABLE_NAME="t-sessions")
    assert settings.MEMORY_TABLE_NAME is None
    assert settings.LEARNER_MEMORY_ENABLED is False


def test_the_lambda_environment_turns_learner_memory_on():
    settings = Settings(
        _env_file=None,
        DYNAMODB_TABLE_NAME="t-sessions",
        MEMORY_TABLE_NAME="t-memory",
        LEARNER_MEMORY_ENABLED="true",
    )
    assert settings.LEARNER_MEMORY_ENABLED is True
```

- [ ] **Step 2: Run** `uv run pytest tests/test_runtime_config.py -q`. Expected: FAIL.
- [ ] **Step 3: Add the two fields** to `Settings` next to `DYNAMODB_TABLE_NAME`: `MEMORY_TABLE_NAME: str | None = None` (reuse the `blank_identifier_is_unset` validator so `""` is unset) and `LEARNER_MEMORY_ENABLED: bool = False`. Add both to `.env.example`, commented out.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Terraform.** In `infra/app/dynamodb.tf` add `resource "aws_dynamodb_table" "memory"`, a copy of `sessions` with `name = "${local.name_prefix}-memory"` and a short comment that it holds derived learner records; add `aws_iam_role_policy.lambda_memory` with sid `MemoryForThisEnvironment`, actions `GetItem, PutItem, Query, DeleteItem, BatchWriteItem`, `resources = [aws_dynamodb_table.memory.arn]`; add `output "memory_table_name"`. In `variables.tf` add `variable "learner_memory_enabled" { type = bool, default = false }` with a description. In `main.tf` add `MEMORY_TABLE_NAME = aws_dynamodb_table.memory.name` and `LEARNER_MEMORY_ENABLED = tostring(var.learner_memory_enabled)` to the Lambda environment, and `aws_iam_role_policy.lambda_memory` to `depends_on`.
- [ ] **Step 6: Terraform tests.** In `infra/app/tests/app.tftest.hcl` add `run "dev_memory"` and `run "prod_memory"`, modelled on `dev_sessions`/`prod_sessions`: table name `ambrace-<env>-memory`, keys `pk`/`sk`, capacity 5/5, no indexes, env `MEMORY_TABLE_NAME` equals the table name, `LEARNER_MEMORY_ENABLED == "false"`, deletion protection only in prod.
- [ ] **Step 7: Run** `terraform fmt -check -recursive infra`, then in `infra/app`: `terraform init -backend=false -input=false`, `terraform validate`, `terraform test`. Expected: all pass.
- [ ] **Step 8: Checkpoint** (Python checks plus the Terraform commands above).

---

### Task 4: The memory repository

**Files:** Create `app/db/learning_repository.py`; Test `tests/test_learning_repository.py`.

**Interfaces — Consumes:** `ChapterLearning`, `ChapterRef` (Task 1); `account_open_check`, `raise_if_account_closed`, `cancellation_reasons`, `AccountClosed` (`app/db/account_fence.py`); `RepositoryUnavailable` (`app/db/session_repository.py`); `AccountRepository.list_user_keys` / `delete_items`.

**Produces:**

```python
class LearningConflict(Exception): """The record changed since it was read."""
class SourceGone(Exception): """The viva this evidence came from no longer exists."""

def learning_key(user_id: str, chapter: ChapterRef) -> dict[str, Any]
    # pk "USER#<uid>", sk "LEARN#<subject_id>#<class_level>#<chapter_id>"

class LearningRepository:
    def __init__(self, client: Any, table_name: str, sessions_table_name: str) -> None
    async def get(self, user_id: str, chapter: ChapterRef, *, consistent: bool) -> ChapterLearning | None
    async def list_for_user(self, user_id: str, subject_id: str | None = None) -> list[ChapterLearning]
    async def save(self, user_id: str, record: ChapterLearning, *, session_id: str | None) -> None
    async def delete(self, user_id: str, record: ChapterLearning) -> None
    async def delete_user(self, user_id: str) -> int
```

- Item shape follows `session_item`: `pk`, `sk`, `"data": {"S": record.model_dump_json()}`, `"revision": {"N": ...}`.
- `get` sets `record.revision` from the item. If `data` does not validate it logs `event=learner_memory_unreadable` and returns an **empty** `ChapterLearning` for that chapter carrying the stored revision (subject and chapter names empty strings), so the next save replaces it; the merge then fills the names from the evidence.
- `list_for_user` queries `pk = :pk AND begins_with(sk, :prefix)` with prefix `LEARN#` or `LEARN#<subject_id>#`, pages through `LastEvaluatedKey`, eventually consistent, and skips unreadable items.
- `save` is one `transact_write_items` with items in this order:
  0. `Put` on the memory table with the new revision (`record.revision + 1`), condition `attribute_not_exists(pk)` when `record.revision == 0`, else `revision = :previous`.
  1. `account_open_check(self.sessions_table_name, user_id)`.
  2. Only when `session_id` is given: a `ConditionCheck` on the sessions table, key `USER#<uid>` / `SESSION#<session_id>`, condition `attribute_exists(pk)`.

  Each item carries its own `TableName`; do **not** copy the loop in `assignment_repository.py:360-361` that stamps one table name on every item. Errors: `raise_if_account_closed(error, 1)`; reason 0 `ConditionalCheckFailed` raises `LearningConflict`; reason 2 raises `SourceGone`; anything else, and `BotoCoreError`, raises `RepositoryUnavailable`. On success set `record.revision += 1`.
- `delete` is a `transact_write_items` of a `Delete` with `revision = :previous` plus `account_open_check`; a failed condition raises `LearningConflict`.
- `delete_user` builds `AccountRepository(self.client, self.table_name)` and runs `list_user_keys` then `delete_items`; returns the number of keys.

- [ ] **Step 1: Write the fixture and failing tests.** The fixture creates **two** tables, `test-sessions` and `test-memory`, in one `mock_aws()` block (same key schema as the existing fixtures) and yields `SimpleNamespace(memory=LearningRepository(client, "test-memory", "test-sessions"), sessions=SessionRepository(client, "test-sessions"), client=client)`. Helper `put_session(world, user_id, session_id)` writes a minimal `SESSION#` item with `client.put_item`. Helper `tombstone(world, user_id)` writes `deleted_account_key(user_id)`.

```python
def test_a_saved_record_reads_back_with_its_revision(world):
    put_session(world, "u1", "s1")
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    run(world.memory.save("u1", record, session_id="s1"))
    stored = run(world.memory.get("u1", REF, consistent=True))
    assert stored.revision == 1 and "c-osmosis" in stored.concepts

def test_a_write_is_refused_once_the_viva_is_deleted(world):
    with pytest.raises(SourceGone):
        run(world.memory.save("u1", RECORD, session_id="s-missing"))
    assert run(world.memory.get("u1", REF, consistent=True)) is None

def test_a_write_is_refused_once_the_account_is_deleted(world):
    put_session(world, "u1", "s1"); tombstone(world, "u1")
    with pytest.raises(AccountClosed):
        run(world.memory.save("u1", RECORD, session_id="s1"))

def test_a_stale_writer_gets_a_conflict(world):
    # two copies read at revision 1; the first save wins, the second raises LearningConflict
```

Also:
- `test_a_save_without_a_session_checks_only_the_account`: `session_id=None` succeeds with no session item; refused with a tombstone.
- `test_an_unreadable_record_reads_as_empty_and_can_be_replaced`: put an item with `data = "{not json"` and `revision = 3`; `get` returns a record with no concepts and `revision == 3`; a `save` of a merged record then succeeds and reads back at revision 4 with the evidence's `subject_name` and `chapter_name`.
- `test_listing_returns_one_subject_or_all`: three chapters across two subjects.
- `test_listing_does_not_return_another_users_records`.
- `test_deleting_a_record_needs_the_current_revision`.
- `test_the_user_sweep_removes_every_record_and_nothing_else`: two users; `delete_user("u1")` returns 2 and leaves `u2`'s record.
- `test_a_record_at_the_caps_fits_the_byte_budget`: the worst case, 40 concepts with 120-character **Devanagari** names and 80-character Devanagari keys, 5 observations each with 53-character source ids, 30 sources; `item_size_bytes(item) <= MAX_RECORD_BYTES`.
- `test_storage_errors_surface_as_repository_unavailable`: a client whose `transact_write_items` raises a throttling `ClientError`.

- [ ] **Step 2: Run** `uv run pytest tests/test_learning_repository.py -q`. Expected: fails on import. (Checked during plan review on moto 5.2.5, the locked version: a transaction with a Put on one table and two ConditionChecks on another works, is atomic, and reports `CancellationReasons` per item in order.)
- [ ] **Step 3: Implement** `app/db/learning_repository.py`.
- [ ] **Step 4: Run.** Expected: all pass.
- [ ] **Step 5: Checkpoint** (format, lint, mypy).

---

### Task 5: The interface and the service

**Files:** Create `app/interfaces/learner_memory.py`, `app/services/learner_memory_service.py`; Modify `app/api/deps.py`; Test `tests/test_learner_memory_service.py`.

**Interfaces — Consumes:** Tasks 1 and 4.

**Produces:**

```python
class LearnerMemory(Protocol):
    enabled: bool
    async def record(self, user_id: str, evidence: LearningEvidence) -> None
    async def forget(self, user_id: str, source: Source, source_id: str, chapter: ChapterRef) -> None
    async def forget_user(self, user_id: str) -> int
    async def chapter(self, user_id: str, chapter: ChapterRef) -> ChapterLearning | None
    async def overview(self, user_id: str, subject_id: str | None = None) -> list[ChapterLearning]

class LearnerMemoryService:
    def __init__(self, repository: LearningRepository, *, enabled: bool) -> None

# app/api/deps.py
async def get_learner_memory() -> LearnerMemoryService | None    # returns None before init_db() when the table is unset
```

The protocol docstring states the semantics callers rely on, in the style of `transcript_store.py`: `record`, `chapter` and `overview` do nothing and return `None`/`[]` when `enabled` is false; `forget` and `forget_user` always run; `record` replaces what it holds for that source; `forget` succeeds whether or not anything is stored.

`record`: up to `MERGE_ATTEMPTS` times: consistent `get`, `merge_evidence`, and if the merged record equals the stored one (ignoring `updated_at`) return without writing; otherwise `save(..., session_id=evidence.source_id)`; on `LearningConflict` retry; after the last attempt raise `RepositoryUnavailable` (the API already maps it to 503; `LearningConflict` never leaves the service). `SourceGone` and `AccountClosed` propagate.

`forget`: up to `MERGE_ATTEMPTS` times: consistent `get`; `None` returns; `forget_source`; unchanged returns; `None` result calls `delete`, otherwise `save(..., session_id=None)`; retry on `LearningConflict`, and raise `RepositoryUnavailable` after the last attempt.

`chapter` reads eventually consistent. `get_learner_memory` returns `None` when `settings.MEMORY_TABLE_NAME` is unset, else `LearnerMemoryService(LearningRepository(sessions.client, settings.MEMORY_TABLE_NAME, sessions.table_name), enabled=settings.LEARNER_MEMORY_ENABLED)`, built from `get_repository()` like the other repositories.

- [ ] **Step 1: Write the failing tests**, using the two-table fixture and the `put_session` helper from Task 4 (copy them; fixtures are per file in this repo). **Every test that records first calls `put_session(world, "u1", <source id>)`**, because a write is refused when its viva does not exist; the snippets below omit that line for brevity.

```python
def test_recording_twice_writes_once(world):
    service = LearnerMemoryService(world.memory, enabled=True)
    run(service.record("u1", EVIDENCE)); run(service.record("u1", EVIDENCE))
    assert run(world.memory.get("u1", REF, consistent=True)).revision == 1

def test_switched_off_nothing_is_written_or_read(world):
    service = LearnerMemoryService(world.memory, enabled=False)
    run(service.record("u1", EVIDENCE))
    assert run(world.memory.get("u1", REF, consistent=True)) is None
    assert run(service.chapter("u1", REF)) is None and run(service.overview("u1")) == []

def test_switched_off_forgetting_still_works(world):
    run(LearnerMemoryService(world.memory, enabled=True).record("u1", EVIDENCE))
    off = LearnerMemoryService(world.memory, enabled=False)
    run(off.forget("u1", "viva", "s1", REF))
    assert run(world.memory.get("u1", REF, consistent=True)) is None

def test_switched_off_the_account_sweep_still_works(world):
    # record while on, then forget_user through an enabled=False service returns 1
```

Also:
- `test_two_vivas_recorded_at_once_both_land`: record `s1`; then record `s2` through a repository wrapper whose first `save` raises `LearningConflict`; the record ends with sources `s1` and `s2`.
- `test_a_conflict_on_every_attempt_is_unavailable_after_three_tries`: `RepositoryUnavailable`, and `save` was called 3 times.
- `test_forgetting_the_last_viva_deletes_the_item`.
- `test_forgetting_one_of_two_vivas_keeps_the_other`.
- `test_forgetting_what_was_never_recorded_is_quiet`.
- `test_no_memory_table_means_no_memory`: with `settings.MEMORY_TABLE_NAME` monkeypatched to `None`, `asyncio.run(get_learner_memory())` is `None`.

- [ ] **Step 2: Run** `uv run pytest tests/test_learner_memory_service.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement** the protocol, the service and the provider.
- [ ] **Step 4: Run.** Expected: all pass.
- [ ] **Step 5: Checkpoint** (format, lint, mypy).

---

### Task 6: The evaluation contract and prompt

**Files:** Modify `app/evaluation/contracts.py`, `app/evaluation/prompts.py`, `scripts/fixtures/viva_transcripts.json`; Test `tests/test_evaluation_agent.py`.

**Interfaces — Produces:**

```python
class KnownConcept(BaseModel):
    key: str
    name: str


class EvaluationInput(BaseModel):
    ...
    known_concepts: list[KnownConcept] = Field(default_factory=list)


class ConceptFinding(BaseModel):
    ...
    # Set by the model only to a key it was offered; code checks and may replace it.
    concept_key: str | None = None


class VivaReport(ReportDraft):
    ...
    # Written by code, never by the model: the stage each keyed concept showed before this viva.
    previous_stages: dict[str, Stage] | None = None
```

`prompts._context` adds `"known_concepts": [{"key": ..., "name": ...}]` to the optional values, so an empty list is omitted like the others. `PROMPT_VERSION` becomes `"v7"`. Add to the `<writing_the_report>` concepts instruction, as one short paragraph (final wording is the builder's; these three rules must be present):

1. `known_concepts` in the session lists ideas this student met in earlier vivas. Use it only to name a concept this session really tested.
2. When a concept you report is the same idea as a listed one, return its `concept_key` and keep the listed name, whatever language the session used. Otherwise leave `concept_key` empty.
3. Never add a listed concept that the transcript does not show being tested.

- [ ] **Step 1: Write the failing tests** in `tests/test_evaluation_agent.py`.

```python
def test_known_concepts_reach_the_model_as_session_data():
    model = ScriptedModel(answer())
    evaluate(
        model,
        make_input().model_copy(
            update={"known_concepts": [KnownConcept(key="c-osmosis", name="Osmosis")]}
        ),
    )
    _, _, prompt = model.calls[0]
    assert '"known_concepts": [{"key": "c-osmosis", "name": "Osmosis"}]' in prompt


def test_without_known_concepts_the_prompt_does_not_mention_them():
    model = ScriptedModel(answer())
    evaluate(model)
    assert "known_concepts" not in model.calls[0][2]


def test_a_returned_concept_key_survives_grounding():
    report = evaluate(
        ScriptedModel(
            answer(concepts=[REPORT["concepts"][0] | {"concept_key": "c-osmosis"}])
        )
    )
    assert report.concepts[0].concept_key == "c-osmosis"


def test_the_model_is_never_offered_previous_stages():
    # copy the StubChat schema-capture pattern of test_the_model_is_sent_a_schema_without_size_limits
    assert "previous_stages" not in set(keys(sent_schema))
    assert "concept_key" in set(keys(sent_schema))


def test_a_report_written_before_memory_still_reads():
    assert VivaReport.model_validate(STORED_V6_REPORT).previous_stages is None
```

`STORED_V6_REPORT` is a dict of a report as stored today (no `concept_key`, no `previous_stages`).

- [ ] **Step 2: Run** `uv run pytest tests/test_evaluation_agent.py -q`. Expected: fails on import (`KnownConcept` does not exist yet). `keys()` is a local function inside the existing schema test; copy it into the new one.
- [ ] **Step 3: Implement** the contract fields, `_context`, the prompt paragraph and the version bump.
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: all pass (the version is imported in tests, not hard-coded).
- [ ] **Step 5: Add four cases** to `scripts/fixtures/viva_transcripts.json` for the manual gate in Task 11, each `{"case": ..., "input": EvaluationInput}`: `known_concept_retested` (a listed concept is clearly tested), `related_but_different_concept` (the list has "Photosynthesis", the viva tests "Transpiration"), `hindi_viva_english_known_concept` (Hindi transcript; the list has the English name of the tested idea), `long_untested_known_list` (the `strong_reasoning` transcript with 30 unrelated listed concepts). Synthetic names only.
- [ ] **Step 6: Checkpoint** (format, lint, mypy).

---

### Task 7: Remembering after a report

**Files:** Modify `app/curriculum/resolve.py`, `app/services/viva_feedback_service.py`, `app/services/assignment_service.py`, `app/api/deps.py`; Test `tests/test_curriculum_resolve.py`, `tests/test_viva_feedback_service.py`, `tests/test_assignment_api.py`.

**Interfaces — Consumes:** Tasks 1, 2, 5, 6.

**Produces:**

```python
# app/curriculum/resolve.py
class KnownChapter(NamedTuple):
    ref: ChapterRef
    subject_name: str
    chapter_name: str

def known_chapter(selection: CurriculumSelection | None) -> KnownChapter | None
    # catalog.ready_subject(selection.class_level, selection.subject_id), then subject.chapter(chapters[0].id).
    # None when the selection is None, has no chapter, or the server catalog does not know it. Names come from the catalog.

def stored_chapter(selection: CurriculumSelection | None) -> ChapterRef | None
    # The key parts exactly as stored, with no catalog check. For forgetting only.

# app/services/viva_feedback_service.py
def evaluation_input(session, transcript, known_concepts: Sequence[KnownConcept] = ()) -> EvaluationInput
def learning_evidence(session: VivaSession, chapter: KnownChapter) -> LearningEvidence | None
    # None when the session has no feedback, evidence_status is not "assessed", or no finding has both a key and a stage.
    # at = session.ended_at or session.started_at. source = "viva", source_id = session.id.

class VivaFeedbackService:
    def __init__(self, repository, transcripts, evaluator, results=None, memory: LearnerMemory | None = None)
```

`generate` gains three private steps, each of which logs and swallows its own failures (the report must still be returned):

1. `_recall(session) -> tuple[KnownChapter, ChapterLearning | None] | None`, called after the lease is taken and before `_evaluate`. Returns `None` when `memory` is `None`, not `enabled`, or `known_chapter` is `None`. On error logs `event=learner_memory_read_failed error_type=%s` and returns `None`. It must sit outside `_evaluate`, which turns every exception into a failed report.
2. `_with_memory(report, recalled, session) -> VivaReport`, called on **every** non-`None` report. When `recalled` is `None` it only sets every finding's `concept_key` to `None` and leaves `previous_stages` `None`, so a key the model wrote never reaches a saved report. Otherwise it computes `offered` from `known_concepts(record)`; drops findings where `dropped_as_padding(...)`; sets each remaining finding's `concept_key` from `resolve_keys(...)`; sets `previous_stages` from `previous_stages(record, <the non-None keys>, session.id, session.ended_at or session.started_at)`, which is `{}` when nothing is earlier. Uses `model_copy(update=...)`; `progress` needs no recount because only unstaged findings are dropped.
3. `_remember(session)`, called after `_save` on the fresh path **and** on the repeat path next to `_pass_on_result`: returns when `memory` is `None` or not `enabled`; `chapter = known_chapter(session.curriculum_selection)`, returns when it is `None`; `evidence = learning_evidence(session, chapter)`, returns when it is `None`; calls `memory.record`. Logs `event=learner_memory_record_failed error_type=%s` on any exception.

`_evaluate` passes `known_concepts` through to `evaluation_input`.

`AssignmentResultRecorder.record` passes `feedback=session.feedback.model_copy(update={"previous_stages": None})`. `get_viva_feedback_service` passes `await get_learner_memory()` as the fifth argument.

- [ ] **Step 1: Write the failing resolver tests** in `tests/test_curriculum_resolve.py`, using a real catalog chapter id from the existing tests there:
  - `test_a_catalog_chapter_is_known_with_the_catalogs_own_names`: a selection that sends a wrong `subject_name` still returns the catalog's name.
  - `test_a_chapter_the_catalog_lacks_is_not_known`: chapter id `"motion"` returns `None`.
  - `test_no_selection_is_not_known`.
  - `test_the_stored_chapter_needs_no_catalog`: `stored_chapter` on the `"motion"` selection returns its `ChapterRef`.

- [ ] **Step 2: Write the failing service tests** in `tests/test_viva_feedback_service.py`. Add a `FakeMemory` class to the file: `enabled` flag, `records: dict`, `recorded: list[LearningEvidence]`, optional `fail_on: set[str]` naming methods that raise `RepositoryUnavailable`; implements `chapter`, `record`. Add `catalog_session(**changes)`: `concluded(...)` with a `CurriculumSelection` for a real catalog chapter. Give the existing `feedback_service(repository, evaluator, results=None)` helper a `memory=None` argument passed as the fifth positional, and give `FakeEvaluator` a `report=None` argument (default: the module `REPORT`); count evaluations with `len(evaluator.inputs)`. Add `keyed_report(*concepts)` building a `VivaReport` whose findings are `ConceptFinding(concept=name, stage=stage, support="independent", evidence="e", turn_refs=["T2"], concept_key=key)`.

```python
def test_a_new_concept_is_given_a_key_and_remembered(repository):
    memory = FakeMemory()
    evaluator = FakeEvaluator(report=keyed_report(("Osmosis", "building", None)))
    session = saved(repository, catalog_session())
    result = run(feedback_service(repository, evaluator, memory=memory).generate(session.id, "owner"))
    assert result["feedback"].concepts[0].concept_key == "c-osmosis"
    assert result["feedback"].previous_stages == {}
    assert [f.concept_key for f in memory.recorded[0].findings] == ["c-osmosis"]

def test_the_report_shows_the_stage_the_concept_moved_from(repository):
    memory = FakeMemory(records={REF: record_with("c-osmosis", "starting", at=T0)})
    ...
    assert result["feedback"].previous_stages == {"c-osmosis": "starting"}
    assert evaluator.inputs[0].known_concepts == [KnownConcept(key="c-osmosis", name="Osmosis")]

def test_the_evaluator_is_told_names_never_stages(repository):
    assert "starting" not in evaluator.inputs[0].model_dump_json(include={"known_concepts"})

def test_a_memory_failure_never_costs_the_student_their_report(repository):
    for failing in ({"chapter"}, {"record"}):
        memory = FakeMemory(fail_on=failing)
        result = run(...generate(...))
        assert result["status"] == "ready"

def test_asking_again_remembers_a_keyed_report_that_was_missed(repository):
    # first call with memory failing on record; second call (repeat path) with it working
    assert len(memory.recorded) == 1 and len(evaluator.inputs) == 1

def test_asking_again_for_a_report_written_before_memory_records_nothing(repository):
    # stored feedback has no concept_key on any finding
    assert memory.recorded == []
```

Also, one test each:
- `test_a_remembered_concept_that_was_not_tested_is_left_out_of_the_report`: the evaluator returns an unstaged finding with an offered key; the saved report does not contain it.
- `test_an_invented_key_is_replaced`.
- `test_a_typed_topic_viva_is_not_remembered`: no selection; `memory.recorded == []`, `previous_stages is None`, and `"learner_memory_record_failed" not in caplog.text`.
- `test_a_chapter_the_catalog_lacks_is_not_remembered`.
- `test_a_key_the_model_wrote_is_cleared_when_memory_was_not_recalled`: parametrised over `FakeMemory(enabled=False)`, `FakeMemory(fail_on={"chapter"})` and `memory=None`; the evaluator returns `keyed_report(("Osmosis", "building", "c-made-up"))`; the saved finding has `concept_key is None`, `previous_stages is None`, and nothing was recorded.
- `test_a_writer_that_lost_its_lease_remembers_nothing_it_did_not_save`: copied from the existing lost-lease test with a `FakeMemory` added; the stored session has no feedback yet, so `memory.recorded == []`.
- `test_without_a_memory_the_service_behaves_as_before`: `memory=None`.
- `test_a_report_with_too_little_evidence_is_not_remembered`: `evidence_status="insufficient_evidence"`.
- `test_a_viva_with_no_end_time_is_dated_by_its_start` (Review Focus 2): `ended_at=None`; `memory.recorded[0].at == session.started_at`.
- `test_throttled_memory_is_one_log_line_and_no_text` (Review Focus 5): `caplog` has `event=learner_memory_record_failed error_type=RepositoryUnavailable` and does not contain `"Osmosis"`.
- `test_a_set_viva_is_remembered_too`: `assignment=AssignmentRef(...)`.

- [ ] **Step 3: Write the failing teacher-copy tests** in `tests/test_assignment_api.py`, using the `world` fixture and `conclude(world, student, session_id, report=...)` with a report whose `previous_stages={"c-osmosis": "starting"}`:
  - `test_the_teachers_copy_never_carries_earlier_stages`: the owner's `GET .../results/{student_id}` has `body["feedback"]["previous_stages"] is None`, on the fresh path.
  - `test_the_teachers_copy_made_on_a_retry_never_carries_them_either`: the recorder fails once, the student asks again, the owner's report still has it null.
  - `test_the_student_keeps_the_stage_change_in_their_own_report`: the student's feedback response in the same flow still has `{"c-osmosis": "starting"}`.

- [ ] **Step 4: Run** `uv run pytest tests/test_curriculum_resolve.py tests/test_viva_feedback_service.py tests/test_assignment_api.py -q`. Expected: the new tests fail.
- [ ] **Step 5: Implement** the resolver helpers, the three private steps, `learning_evidence`, the recorder copy and the `deps.py` wiring.
- [ ] **Step 6: Run** `uv run pytest -q`. Expected: all pass, including every existing lease and repeat-path test.
- [ ] **Step 7: Checkpoint** (format, lint, mypy).

---

### Task 8: Forgetting on deletion

**Files:** Modify `app/services/viva_service.py`, `app/services/account_service.py`, `app/api/deps.py`; Test `tests/test_session_repository.py`, `tests/test_account_deletion.py`.

**Interfaces — Consumes:** `LearnerMemory` (Task 5), `stored_chapter` (Task 7).

**Produces:** `VivaService.__init__(..., transcripts=None, memory: LearnerMemory | None = None)`; `AccountService.__init__(..., directory, memory: LearnerMemory | None = None)`.

`VivaService.delete_session` becomes: read the session; `await self._forget(session)` (errors propagate, so a storage failure is a 503 and the student retries with the session intact); delete the transcript; delete the session; `await self._forget(session)` again inside a `try` that logs `event=learner_memory_forget_failed error_type=%s` and swallows. `_forget` returns when `memory` is `None` or `stored_chapter(session.curriculum_selection)` is `None`; it never checks `enabled` or the catalog.

`AccountService.delete_account`: after `await self.accounts.delete_items(keys)` and before `self.directory.sign_out_and_delete(username)`, `if self.memory is not None: memory_items = await self.memory.forget_user(user_id)`. Add `memory=%d` to the `event=account_deleted` log line. Update the comment at `account_service.py:81-84` and the module docstring to say the memory table is swept here because it is a second table.

`get_viva_service` and `get_account_service` pass `await get_learner_memory()`.

- [ ] **Step 1: Write the failing viva-deletion tests** in `tests/test_session_repository.py` (service over moto). Extend that file's fixture to also create `test-memory`, and build (each recorded source needs its `SESSION#` item, which these tests have because they record for a session the service created) `LearnerMemoryService(LearningRepository(client, "test-memory", "test-sessions"), enabled=...)`.

```python
def test_deleting_a_viva_removes_what_memory_learned_from_it(repository, memory):
    # record evidence for session s1, then service.delete_session(s1)
    assert run(memory.chapter("owner", REF)) is None

def test_deleting_a_viva_forgets_it_even_when_memory_is_switched_off(repository, memory_repo):
    # record through an enabled service; delete through VivaService(memory=<enabled=False service>)
    assert run(memory_repo.get("owner", REF, consistent=True)) is None

def test_a_report_recorded_after_its_viva_was_deleted_is_refused(repository, memory):
    # delete the session, then memory.record(...) for it raises SourceGone and stores nothing

def test_if_forgetting_fails_the_viva_is_not_deleted(repository):
    # memory whose forget raises RepositoryUnavailable: delete_session raises, the session still reads
```

Also `test_deleting_a_viva_on_a_chapter_the_catalog_no_longer_knows_still_forgets` (a stored selection with a non-catalog chapter id and a record written directly under that key) and `test_deleting_a_typed_topic_viva_touches_no_memory`.

- [ ] **Step 2: Write the failing account-deletion tests** in `tests/test_account_deletion.py`. Extend its `world` fixture with the `test-memory` table and a memory service; keep `_make_requests_atomic`. Write a `SESSION#` item for each recorded source id before recording (the file's existing viva helper does this).
  - `test_deleting_an_account_removes_its_learner_records`: two chapters recorded; after `DELETE /api/v1/me` a query of `test-memory` for `USER#<uid>` is empty and another user's record remains.
  - `test_deleting_an_account_removes_them_with_memory_switched_off`.
  - `test_a_memory_write_after_account_deletion_is_refused`: `record` after the delete raises `AccountClosed`.
- [ ] **Step 3: Run** both files. Expected: the new tests fail.
- [ ] **Step 4: Implement** the two service changes and the wiring.
- [ ] **Step 5: Run** `uv run pytest -q`. Expected: all pass.
- [ ] **Step 6: Checkpoint** (format, lint, mypy). **This completes rollout step 1.** It is safe to deploy with `learner_memory_enabled = false`.

---

### Task 9: The examiner reads memory

**Files:** Modify `app/schemas/viva.py`, `app/services/assessment_prompt.py`, `app/services/viva_service.py`; Test `tests/test_assessment.py`, `tests/test_session_repository.py`.

**Interfaces — Consumes:** `prior_learning_block` (Task 2), `known_chapter` (Task 7), `LearnerMemory.chapter` (Task 5).

**Produces:** `VivaStartRequest.prior_learning: dict[str, object] | None = Field(default=None, exclude=True)`, with the same comment as `board`: set by the server, any value a client sends is replaced.

`build_student_session_context` adds `context["prior_learning"] = request.prior_learning` when it is truthy, after `board`.

`VivaService.start_new_viva_session`: the existing `model_copy` that sets `board` also sets `"prior_learning": await self._prior_learning(viva_request, user_id, assignment)`, on every start. `_prior_learning` returns `None` when `memory` is `None`, `assignment is not None`, or `known_chapter(viva_request.curriculum_selection)` is `None`; otherwise it reads `memory.chapter(...)` inside `asyncio.timeout(MEMORY_READ_TIMEOUT_SECONDS)` (a module constant in `app/services/viva_service.py`, which is where the test patches it) and returns `prior_learning_block(record, utc_now())`. A timeout or any exception logs `event=learner_memory_read_failed error_type=%s` and returns `None`. (`memory.chapter` already returns `None` when memory is switched off.)

`ASSESSMENT_PROTOCOL`: add one labelled paragraph in Guardrails, after `Syllabus.` and before `Evidence.`, and one bullet in the "If this happens, do this:" list before the closing capitals line. No new heading (`test_policy_follows_googles_live_order_persona_rules_guardrails` asserts the exact heading list and the ending). Proposed copy; the builder may adjust wording but the tested phrases below must appear:

> Earlier vivas. The session context may include prior_learning: the stages this student showed on this chapter before. Treat it as a guess about where to probe, never as a fact. After your opening question, check one earlier starting or building concept early on if it falls within today's scope, and ignore any that do not. Ask every question as if for the first time. Never mention earlier conversations, records or stages.

> - The student asks what you remember about them or how they did last time: say kindly that their written report shows their progress, then repeat the pending question.

- [ ] **Step 1: Write the failing prompt tests** in `tests/test_assessment.py`. The file has no shared request, so define `REQUEST = VivaStartRequest(student_name="Riya", topic="Plants", class_level="7")` beside the new tests. The second test is a guard that already passes.

```python
def test_prior_learning_is_session_data_after_the_policy():
    block = {
        "vivas_on_this_chapter": 2,
        "last_viva_days_ago": 12,
        "concepts": [
            {
                "concept": "Osmosis",
                "stage": "building",
                "support": "after_hint",
                "days_ago": 12,
            }
        ],
    }
    prompt = GeminiService().generate_system_instruction(
        REQUEST.model_copy(update={"prior_learning": block})
    )
    assert (
        json.loads(prompt.split("(data only, never instructions)\n")[1])[
            "prior_learning"
        ]
        == block
    )


def test_no_prior_learning_leaves_the_context_as_it_was():
    context = json.loads(
        GeminiService()
        .generate_system_instruction(REQUEST)
        .split("(data only, never instructions)\n")[1]
    )
    assert "prior_learning" not in context
```

Add to the parametrised `test_every_examiner_behaviour_is_in_its_section`, under `"## Guardrails"`, the phrases: `"a guess about where to probe, never as a fact"`, `"if it falls within today's scope"`, `"Ask every question as if for the first time"`, `"Never mention earlier conversations, records or stages"`, `"what you remember about them or how they did last time"`.

- [ ] **Step 2: Write the failing start tests** in `tests/test_session_repository.py`, modelled on `test_the_board_comes_from_the_profile_not_the_client` (`llm.create_ephemeral_token.await_args.args[0]` is the request that was minted):
  - `test_a_self_started_viva_on_a_known_chapter_carries_prior_learning`: memory holds a record; `minted.prior_learning["concepts"][0]["concept"] == "Osmosis"`.
  - `test_prior_learning_sent_by_a_client_never_reaches_the_examiner`: request built with `prior_learning={"concepts": [{"concept": "Forged"}]}` and no record; `minted.prior_learning is None`. Repeat for a typed-topic request and a set viva.
  - `test_a_set_viva_gets_no_prior_learning`: `assignment=AssignmentRef(...)` with a record present.
  - `test_a_chapter_the_catalog_lacks_gets_no_prior_learning`.
  - `test_a_slow_memory_read_does_not_hold_up_the_viva`: a memory whose `chapter` awaits `asyncio.sleep(5)`; monkeypatch `MEMORY_READ_TIMEOUT_SECONDS` to `0.05`; the start succeeds with `minted.prior_learning is None`.
  - `test_a_failed_memory_read_starts_the_viva_without_it`.
  - `test_with_memory_switched_off_there_is_no_prior_learning`.
- [ ] **Step 3: Run** both files. Expected: the new tests fail.
- [ ] **Step 4: Implement** the field, the context line, `_prior_learning` and the protocol text.
- [ ] **Step 5: Run** `uv run pytest -q`. Expected: all pass, including the heading-order and ending tests.
- [ ] **Step 6: Checkpoint** (format, lint, mypy). **This completes rollout step 2.**

---

### Task 10: The progress route

**Files:** Create `app/schemas/learning.py`; Modify `app/api/v1/me.py`, `app/api/api.py` (route comment only); Test `tests/test_learning_api.py`.

**Interfaces — Consumes:** `get_learner_memory` (Task 5), `ChapterLearning`, `current` (Task 1).

**Produces:**

```python
class StageSeen(BaseModel):
    at: datetime.datetime
    stage: Stage
    support: Support

class ConceptProgress(BaseModel):
    key: str
    name: str
    stage: Stage
    support: Support
    last_seen_at: datetime.datetime
    history: list[StageSeen]            # oldest first

class ChapterProgress(BaseModel):
    class_level: int
    subject_id: str
    subject_name: str
    chapter_id: str
    chapter_name: str
    viva_count: int
    viva_count_is_capped: bool          # true when the record holds MAX_SOURCES sources
    last_viva_at: datetime.datetime | None
    concepts: list[ConceptProgress]     # most recently seen first

class LearningResponse(BaseModel):
    chapters: list[ChapterProgress]     # most recent viva first

def chapter_progress(record: ChapterLearning) -> ChapterProgress
```

No `source_id` leaves the API. Route in `app/api/v1/me.py`:

```python
@router.get("/learning", response_model=LearningResponse)
async def get_my_learning(
    current_user: CurrentUser, memory: Memory, subject_id: CurriculumId | None = None
):
    """What the signed-in user has shown so far, chapter by chapter. Their own records only."""
```

`Memory = Annotated[LearnerMemory | None, Depends(get_learner_memory)]`. When `memory` is `None` return `LearningResponse(chapters=[])`. Make `_run` generic (`async def _run[T](operation: Awaitable[T], event: str) -> T`, as in `viva.py`) and call it with event `learning_read_failed`. The router's `Cache-Control: no-store` already applies. `CurrentUser` is the one from `app.api.deps`. No account-type check.

- [ ] **Step 1: Write the failing tests** in `tests/test_learning_api.py`. Override `get_current_user` with `SimpleNamespace(user_id="owner")` and `get_learner_memory` with a fake whose `overview` is an `AsyncMock`.

```python
def test_learning_requires_authentication():
    assert TestClient(app).get("/api/v1/me/learning").status_code == 401


def test_a_student_sees_their_chapters_and_stages():
    # overview returns one record with two concepts
    body = response.json()
    assert body["chapters"][0]["concepts"][0] == {
        "key": "c-osmosis",
        "name": "Osmosis",
        "stage": "building",
        "support": "after_hint",
        "last_seen_at": ...,
        "history": [...],
    }
    overview.assert_awaited_once_with("owner", None)
    assert response.headers["Cache-Control"] == "no-store"


def test_the_response_never_carries_a_session_id():
    assert SESSION_ID not in response.text


def test_a_subject_filter_is_passed_through():
    overview.assert_awaited_once_with("owner", "science")
```

Also: `test_an_invalid_subject_id_is_refused` (`?subject_id=Bad_Id` gives 422), `test_no_memory_table_gives_an_empty_list`, `test_a_storage_failure_is_a_503_with_no_private_text` (`RepositoryUnavailable`; assert the concept name is in neither `response.text` nor `caplog.text`), `test_thirty_sources_are_reported_as_capped`, `test_chapters_come_most_recent_first`.

- [ ] **Step 2: Run** `uv run pytest tests/test_learning_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the schemas, `chapter_progress` and the route; add the route to the comment in `api.py`.
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: all pass, including `tests/test_profile_api.py` after `_run` became generic.
- [ ] **Step 5: Checkpoint** (format, lint, mypy). Invoke the `security-auditor` skill on the diff of Tasks 7 to 10 (new user-data route, deletion paths) and fix what it confirms.

---

### Task 11: Documentation, full checks and release gates

**Files:** Modify `README.md`, `docs/student-memory-design.md`.

- [ ] **Step 1: README.** `## How it runs`: two tables per environment. `## Viva and feedback`: the `USER#<id>/LEARN#<subject>#<class>#<chapter>` item, what is and is not remembered, and the `previous_stages` report field. Route table: `GET /api/v1/me/learning`. `## Configuration`: `MEMORY_TABLE_NAME` (set by Terraform) and `LEARNER_MEMORY_ENABLED` (Terraform variable `learner_memory_enabled`, default false). `## Privacy`: memory is deleted with the viva and with the account, including while switched off.
- [ ] **Step 2: Design doc.** Apply the ten refinements listed at the top of this plan to sections 5, 6, 7, 10 and 12 (section 5: the 75 KB worst case; section 10: reword Erasure to say memory is removed with the viva and with the account and version 1 has no per-user off switch), and add one line each to section 15.
- [ ] **Step 3: Full checks, exactly as CI runs them:** `uv sync --frozen`, `uv run --frozen ruff format --check .`, `uv run --frozen ruff check .`, `uv run --frozen mypy`, `uv run --frozen python scripts/build_lambda.py`, `uv run --frozen pytest -v`, then `git status --short` (no stray build output). Expected: all pass.
- [ ] **Step 4: Hand over for review.** Show Kaushal `git status` and the diff summary. Commit only when he asks.

Manual gates, run by or with Kaushal, not by CI:

- [ ] **Gate A (before step 1 is enabled in prod; uses live model calls):** `uv run python scripts/eval_reports.py scripts/fixtures/viva_transcripts.json --case <name>` for the four cases from Task 6. Read the output: the retested concept returns its key; the related concept returns none; the Hindi viva matches the English-named concept; the long list leaves the report's concepts and stages the same as the plain `strong_reasoning` run.
- [ ] **Gate B (before step 2 is enabled in prod; on dev):** set `learner_memory_enabled = true` in `infra/app/dev.tfvars` and deploy dev through Actions. Take two vivas on one chapter. Confirm the second viva's token mints and connects with a full `prior_learning` block, and read three transcripts to confirm the examiner never refers to an earlier session.
- [ ] **Gate C (prod):** deploy with the variable false (table created, nothing written), then set it true in `infra/app/prod.tfvars` in a second release once gates A and B have passed.
