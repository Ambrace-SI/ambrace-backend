"""The transcript evaluation agent: contract, one-call behaviour and model seams.

The evaluator is driven by a scripted `StructuredModel`, so these tests pin
what the agent does with the model's answer (grounding, short-circuits,
privacy) without any network call.
"""

import asyncio
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

from app.evaluation import preload_model_library
from app.evaluation.contracts import (
    Assessment,
    EvaluationInput,
    Exchange,
    KnownConcept,
    NextStep,
    ReportDraft,
    Transcript,
    VivaReport,
)
from app.evaluation.evaluator import TranscriptEvaluator
from app.evaluation.grounding import (
    ground_report,
    grounded_exchanges,
    number_turns,
)
from app.evaluation.models import (
    ATTEMPTS,
    MAX_OUTPUT_TOKENS,
    PROVIDERS,
    REQUEST_TIMEOUT_SECONDS,
    LangChainStructuredModel,
    build_structured_model,
)
from app.evaluation.ports import EvaluationFailed
from app.evaluation.prompts import _TASK, PROMPT_VERSION, SYSTEM
from app.evaluation.tool import as_tool
from app.services.viva_feedback_service import EVALUATION_DEADLINE_SECONDS, RUN_LEASE

TURNS = [
    ("examiner", "Hi Riya! What do plants need to make their food?"),
    ("student", "They need sunlight, water and carbon dioxide from the air."),
    ("examiner", "Good. Why does the plant need sunlight?"),
    (
        "student",
        "Um, I think the roots take food from the soil, so sunlight keeps it warm.",
    ),
    (
        "examiner",
        "If the soil had all the food, why would a plant in a dark cupboard turn pale?",
    ),
    (
        "student",
        "Oh, because it can't make food without light. Light gives the energy to make glucose.",
    ),
    ("examiner", "Thank you Riya, that was a good discussion."),
]


def make_input(
    turns=TURNS, student_name: str | None = "Riya Sharma"
) -> EvaluationInput:
    return EvaluationInput(
        transcript=Transcript(
            source="gemini-live-v1",
            turns=[{"speaker": s, "text": t} for s, t in turns],
        ),
        class_level=7,
        subject="Science",
        chapter="Nutrition in Plants",
        topics=["Photosynthesis"],
        topic="Nutrition in Plants: Photosynthesis",
        student_name=student_name,
    )


EVIDENCE = [
    {
        "concept": "Raw materials of photosynthesis",
        "question_pattern": "foundation",
        "question_turn": "T1",
        "answer_turns": ["T2"],
        "student_quote": "sunlight, water and carbon dioxide",
        "outcome": "correct",
        "support": "independent",
        "misconception": None,
        "self_corrected": False,
        "note": "Named all three inputs without help.",
    },
    {
        "concept": "Role of light",
        "question_pattern": "mechanism",
        "question_turn": "T3",
        "answer_turns": ["T4", "T6"],
        "student_quote": "it can't make food without light",
        "outcome": "correct",
        "support": "after_hint",
        "misconception": "Plants take their food from the soil.",
        "self_corrected": True,
        "note": "Corrected the soil idea after the dark-cupboard prompt.",
    },
]

REPORT = {
    "overview": (
        "The student named what plants need and, after a prompt about a plant kept "
        "in the dark, explained that light gives the energy to make food."
    ),
    "next_goal": "Explain in your own words why a plant cannot make food in the dark.",
    "concepts": [
        {
            "concept": "Raw materials of photosynthesis",
            "stage": "secure",
            "support": "independent",
            "evidence": "Named sunlight, water and carbon dioxide unprompted.",
            "turn_refs": ["T2"],
        },
        {
            "concept": "Role of light",
            "stage": "building",
            "support": "after_hint",
            "evidence": "First said food comes from soil, then corrected it.",
            "turn_refs": ["T4", "T6"],
        },
    ],
    "strengths": [
        {"point": "Knows the raw materials of photosynthesis.", "turn_refs": ["T2"]}
    ],
    "areas_to_work_on": [
        {
            "point": "Why light is needed for making food.",
            "misconception": "Plants take their food from the soil.",
            "turn_refs": ["T4"],
        }
    ],
    "next_steps": [
        {
            "action": "Keep one plant in the dark for three days and compare its leaves.",
            "how_to_check": "Explain why the dark plant's leaves turned pale.",
        }
    ],
    "coverage_note": "One short session on photosynthesis; other modes of nutrition were not discussed.",
}

ANSWER = {"evidence": EVIDENCE, "report": REPORT}


def answer(evidence=EVIDENCE, **report_changes: Any) -> dict:
    return {"evidence": evidence, "report": REPORT | report_changes}


class ScriptedModel:
    """Gives each request the next scripted answer and records every request."""

    id = "fake-model"

    def __init__(self, *answers: Any):
        self.answers = list(answers)
        self.calls: list[tuple[type, str, str]] = []

    async def generate(self, schema, *, system: str, prompt: str):
        self.calls.append((schema, system, prompt))
        reply = self.answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return schema.model_validate(reply)


def evaluate(model, data=None) -> VivaReport:
    return asyncio.run(TranscriptEvaluator(model).evaluate(data or make_input()))


def exchanges(items=EVIDENCE) -> list[Exchange]:
    return [Exchange.model_validate(item) for item in items]


# --- Contract ---------------------------------------------------------------


def test_transcript_rejects_blank_turns_and_unknown_speakers():
    with pytest.raises(ValidationError):
        Transcript(source="x", turns=[{"speaker": "student", "text": "   "}])
    with pytest.raises(ValidationError):
        Transcript(source="x", turns=[{"speaker": "parent", "text": "hi"}])


def test_transcript_is_bounded_in_utf8_bytes():
    turn = {"speaker": "student", "text": "ज" * 1500}  # 3 bytes per character
    with pytest.raises(ValidationError, match="64 KiB"):
        Transcript(source="x", turns=[turn] * 20)


def test_report_has_no_score_field():
    assert "score" not in VivaReport.model_fields
    assert "score" not in ReportDraft.model_json_schema()["properties"]


def test_the_model_writes_the_evidence_before_the_report():
    """Field order is generation order: the evidence is recorded first."""
    assert list(Assessment.model_fields) == ["evidence", "report"]


# --- Grounding --------------------------------------------------------------


def test_turns_are_numbered_and_the_student_name_is_redacted():
    turns = number_turns(make_input())
    assert [t.ref for t in turns][:2] == ["T1", "T2"]
    assert "Riya" not in turns[0].text and "the student" in turns[0].text


@pytest.mark.parametrize(
    ("name", "said", "redacted"),
    [
        # A Devanagari name ends in a vowel sign, where `\\b` finds no boundary.
        ("रिया", "मेरा नाम रिया है", "मेरा नाम the student है"),
        ("रिया शर्मा", "मैं रिया शर्मा हूँ।", "मैं the student हूँ।"),
        ("रिया", "रिया, बताओ", "the student, बताओ"),
        ("Riya Sharma", "I'm Riya's friend", "I'm the student's friend"),
        # A name inside a longer word is a different word.
        ("रिया", "रियाज़ आया", "रियाज़ आया"),
        ("Riya", "Riyaz came", "Riyaz came"),
        # Each part is checked on its own: a surname inside a longer word must
        # not stop the first name being redacted.
        ("रिया शर्मा", "रिया शर्माती है", "the student शर्माती है"),
        ("Riya Sharma", "Riya Sharmaji", "the student Sharmaji"),
        ("Riya Sharma", "Sharma, Riya", "the student, the student"),
    ],
)
def test_the_student_name_is_redacted_as_a_whole_word_in_any_script(
    name, said, redacted
):
    turns = number_turns(make_input(turns=[("student", said)], student_name=name))
    assert turns[0].text == redacted


def test_a_quote_must_appear_in_the_cited_student_turns():
    turns = number_turns(make_input())
    evidence = exchanges()
    invented = evidence[0].model_copy(
        update={"student_quote": "chlorophyll traps light"}
    )
    examiner_answer = evidence[0].model_copy(update={"answer_turns": ["T1"]})
    kept = grounded_exchanges([*evidence, invented, examiner_answer], turns)
    assert kept == evidence


def test_a_quote_joined_from_two_turns_drops_the_exchange():
    """Why the prompt asks for one turn: a tidied, joined quote is not a run of
    the student's words, and losing the exchange loses its concept."""
    turns = number_turns(
        make_input(
            turns=[
                ("examiner", "How do we find the resistance of two in parallel?"),
                (
                    "student",
                    "In parallel also we add. No, wait. One by R is one by R1 plus.",
                ),
                ("examiner", "Go on."),
                ("student", "One by R1 plus one by R2. So total becomes less."),
            ]
        )
    )
    exchange = exchanges()[0].model_copy(
        update={"question_turn": "T1", "answer_turns": ["T2", "T4"]}
    )
    joined = exchange.model_copy(
        update={"student_quote": "One by R is one by R1 plus one by R2"}
    )
    one_turn = exchange.model_copy(update={"student_quote": "One by R1 plus one by R2"})
    with_examiner = one_turn.model_copy(update={"answer_turns": ["T2", "T3", "T4"]})

    assert grounded_exchanges([joined, one_turn, with_examiner], turns) == [one_turn]


def test_the_prompt_asks_for_a_quote_from_one_student_turn():
    rules = " ".join(SYSTEM.split())
    assert "from one of those student turns" in rules
    assert "one unbroken run of words" in rules
    assert "student turns only" in rules
    assert "from one of the student's own turns" in " ".join(_TASK.split())


def test_quote_matching_ignores_case_and_punctuation():
    turns = number_turns(make_input())
    loose = exchanges()[1].model_copy(
        update={"student_quote": "It CANT make food without light!"}
    )
    assert grounded_exchanges([loose], turns) == [loose]


def test_a_grounded_report_is_kept_whole():
    grounded = ground_report(ReportDraft.model_validate(REPORT), exchanges())
    assert grounded.report == ReportDraft.model_validate(REPORT)
    assert grounded.dropped == {}


def test_citations_outside_the_checked_evidence_are_removed():
    """T3 is the examiner, T99 does not exist, T5 is not in any exchange."""
    mixed = REPORT | {
        "strengths": [
            {"point": "Knew the inputs.", "turn_refs": ["T2", "T3", "T99", "T5"]}
        ]
    }
    grounded = ground_report(ReportDraft.model_validate(mixed), exchanges())
    assert grounded.report.strengths[0].turn_refs == ["T2"]
    assert grounded.dropped == {}


def test_a_finding_with_no_supported_citation_is_removed():
    unsupported = REPORT | {
        "strengths": [
            REPORT["strengths"][0],
            {"point": "Explained light well.", "turn_refs": ["T3"]},
        ],
        "areas_to_work_on": [REPORT["areas_to_work_on"][0] | {"turn_refs": []}],
        "concepts": [REPORT["concepts"][0] | {"turn_refs": ["T42"]}],
    }
    grounded = ground_report(ReportDraft.model_validate(unsupported), exchanges())

    assert [s.point for s in grounded.report.strengths] == [
        REPORT["strengths"][0]["point"]
    ]
    assert grounded.report.areas_to_work_on == []
    assert grounded.report.concepts == []
    assert grounded.dropped == {"concepts": 1, "strengths": 1, "areas_to_work_on": 1}


def test_a_concept_that_was_not_tested_needs_no_citation():
    untested = REPORT | {
        "concepts": [
            {
                "concept": "Stomata",
                "stage": None,
                "support": "independent",
                "evidence": "Not asked about in this session.",
                "turn_refs": [],
            }
        ]
    }
    grounded = ground_report(ReportDraft.model_validate(untested), exchanges())
    assert [c.concept for c in grounded.report.concepts] == ["Stomata"]


def test_malformed_turn_refs_are_removed_by_grounding_not_parsing():
    odd = REPORT | {
        "strengths": [{"point": "Knew the inputs.", "turn_refs": ["turn 2", "T2"]}]
    }
    grounded = ground_report(ReportDraft.model_validate(odd), exchanges())
    assert grounded.report.strengths[0].turn_refs == ["T2"]


# --- The evaluator ----------------------------------------------------------


def test_one_model_call_writes_a_grounded_report():
    model = ScriptedModel(ANSWER)
    report = evaluate(model)

    assert len(model.calls) == 1
    assert model.calls[0][0] is Assessment
    assert report.evidence_status == "assessed"
    assert report.overview == REPORT["overview"]
    assert report.generator_id == f"fake-model:prompt-{PROMPT_VERSION}"


def test_progress_is_counted_from_the_concept_stages():
    report = evaluate(ScriptedModel(ANSWER))

    assert report.progress.model_dump() == {
        "starting": 0,
        "building": 1,
        "secure": 1,
        "extending": 0,
    }


def test_progress_counts_only_the_concepts_that_survived_grounding():
    uncited = answer(
        concepts=[REPORT["concepts"][0], REPORT["concepts"][1] | {"turn_refs": ["T3"]}]
    )
    report = evaluate(ScriptedModel(uncited))

    assert [c.concept for c in report.concepts] == ["Raw materials of photosynthesis"]
    assert report.progress.building == 0 and report.progress.secure == 1


def test_unsupported_findings_are_dropped_and_logged_as_counts(caplog):
    bad = answer(strengths=[{"point": "Explained light well.", "turn_refs": ["T3"]}])
    caplog.set_level("WARNING")
    report = evaluate(ScriptedModel(bad))

    assert report.strengths == []
    assert "event=evaluation_findings_dropped strengths=1" in caplog.text
    assert "Explained light well" not in caplog.text


def test_the_session_scope_reaches_the_model():
    data = make_input().model_copy(
        update={"board": "ICSE", "custom_topics": ["Hydroponics"]}
    )
    model = ScriptedModel(ANSWER)
    evaluate(model, data)

    _, _, prompt = model.calls[0]
    for value in ("ICSE", "Science", "Nutrition in Plants", "Photosynthesis"):
        assert value in prompt
    assert '"custom_topics": ["Hydroponics"]' in prompt


def test_known_concepts_reach_the_model_as_session_data():
    model = ScriptedModel(ANSWER)
    known = [KnownConcept(key="c-osmosis", name="Osmosis")]
    evaluate(model, make_input().model_copy(update={"known_concepts": known}))

    _, _, prompt = model.calls[0]
    assert '"known_concepts": [{"key": "c-osmosis", "name": "Osmosis"}]' in prompt


def test_without_known_concepts_the_prompt_does_not_mention_them():
    model = ScriptedModel(ANSWER)
    evaluate(model)
    assert "known_concepts" not in model.calls[0][2]


def test_a_returned_concept_key_survives_grounding():
    keyed = [REPORT["concepts"][0] | {"concept_key": "c-osmosis"}]
    report = evaluate(ScriptedModel(answer(concepts=keyed)))
    assert report.concepts[0].concept_key == "c-osmosis"


def test_no_board_or_textbook_is_hardcoded():
    assert "NCERT" not in SYSTEM and "CBSE" not in SYSTEM


def test_the_report_is_written_for_the_student_alone():
    assert "parent" not in SYSTEM.lower()
    assert "teacher" not in SYSTEM.lower()
    assert "parent_prompt" not in NextStep.model_fields


def test_the_task_comes_after_the_data():
    model = ScriptedModel(ANSWER)
    evaluate(model)
    _, _, prompt = model.calls[0]
    assert prompt.index("</transcript>") < prompt.index("<task>")
    assert prompt.rstrip().endswith("</task>")


def test_sampling_is_left_to_the_model_default():
    model = build_structured_model(
        "google_genai:gemini-3.5-flash-lite", google_api_key="test-key"
    )
    assert model._chat.temperature is None


def test_the_student_name_never_reaches_the_model():
    model = ScriptedModel(ANSWER)
    evaluate(model)
    _, system, prompt = model.calls[0]
    assert "Riya" not in prompt and "Sharma" not in prompt
    assert "Riya" not in system


def test_too_little_student_speech_skips_the_model():
    model = ScriptedModel()
    report = evaluate(model, make_input(turns=[TURNS[0], ("student", "Hmm, okay.")]))

    assert model.calls == []
    assert report.evidence_status == "insufficient_evidence"
    assert report.progress.model_dump() == dict.fromkeys(
        ("starting", "building", "secure", "extending"), 0
    )
    assert report.concepts == [] and report.strengths == []
    assert report.areas_to_work_on == []


def test_no_answered_question_gives_an_insufficient_report():
    report = evaluate(ScriptedModel(answer(evidence=[])))
    assert report.evidence_status == "insufficient_evidence"


def test_a_viva_with_only_unanswered_questions_gives_an_insufficient_report():
    """Seen on dev: every exchange was no_answer and the report cited nothing.

    That is the session, not a model fault, so the student gets the
    insufficient-evidence report instead of "Try again".
    """
    unanswered = [item | {"outcome": "no_answer"} for item in EVIDENCE]
    empty_report = answer(
        evidence=unanswered, concepts=[], strengths=[], areas_to_work_on=[]
    )
    report = evaluate(ScriptedModel(empty_report))
    assert report.evidence_status == "insufficient_evidence"


def test_evidence_that_matches_nothing_said_is_a_grounding_failure():
    """Listed answers that the student never gave are the model's fault, not theirs."""
    invented = [EVIDENCE[0] | {"student_quote": "chlorophyll is green"}]
    with pytest.raises(EvaluationFailed) as failure:
        evaluate(ScriptedModel(answer(evidence=invented)))
    assert failure.value.kind == "grounding"


def test_a_report_with_no_supported_finding_is_a_grounding_failure():
    uncited = answer(
        concepts=[REPORT["concepts"][0] | {"turn_refs": ["T1"]}],
        strengths=[{"point": "Explained light well.", "turn_refs": ["T3"]}],
        areas_to_work_on=[],
    )
    with pytest.raises(EvaluationFailed) as failure:
        evaluate(ScriptedModel(uncited))
    assert failure.value.kind == "grounding"


def test_model_failures_surface_as_evaluation_failed_after_one_call():
    model = ScriptedModel(EvaluationFailed("provider down", status=503))
    with pytest.raises(EvaluationFailed) as failure:
        evaluate(model)
    assert failure.value.kind == "provider"
    assert failure.value.status == 503
    assert len(model.calls) == 1


# --- Model seam -------------------------------------------------------------


def test_model_spec_selects_provider_and_model():
    model = build_structured_model(
        "google_genai:gemini-3.8-flash", google_api_key="test-key"
    )
    assert model.id == "google_genai:gemini-3.8-flash"


def test_a_failed_model_call_is_retried_once():
    """Google's SDK counts attempts, first included, so 2 means one retry."""
    model = build_structured_model(
        "google_genai:gemini-3.5-flash-lite", google_api_key="test-key"
    )
    assert ATTEMPTS == 2
    assert model._chat.max_retries == ATTEMPTS


def test_the_model_timeout_fits_inside_the_evaluation_deadline():
    assert ATTEMPTS * REQUEST_TIMEOUT_SECONDS <= EVALUATION_DEADLINE_SECONDS
    # Room is left under the run lease to save the outcome.
    assert EVALUATION_DEADLINE_SECONDS < RUN_LEASE.total_seconds() - 10


def test_claude_is_retried_once_with_native_structured_output():
    """Anthropic's SDK counts retries, so one retry is max_retries=1. A forced
    tool choice cannot be combined with thinking, so the schema goes through
    native structured outputs, at low effort to keep a report to seconds.
    Checked on the request itself, so a library change cannot drop either."""
    model = build_structured_model(
        "anthropic:claude-haiku-5-5", anthropic_api_key="test-key"
    )
    assert model.id == "anthropic:claude-haiku-5-5"
    assert model._chat.model == "claude-haiku-5-5"
    assert model._chat.max_retries == ATTEMPTS - 1
    assert model._chat.effort == "low"
    assert model._chat.max_tokens == MAX_OUTPUT_TOKENS
    assert model._structured_output == {"method": "json_schema"}

    bound = model._chat.with_structured_output(
        Assessment, **model._structured_output
    ).first  # type: ignore[attr-defined]
    payload = bound.bound._get_request_payload([("human", "hi")], **bound.kwargs)
    assert payload["model"] == "claude-haiku-5-5"
    assert payload["max_tokens"] == MAX_OUTPUT_TOKENS
    assert payload["output_config"]["effort"] == "low"
    assert payload["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in payload


def test_the_report_worker_loads_the_chosen_model_library_at_start_up():
    """Lambda's init phase, not a report, pays for the import."""
    import sys

    import app.report_worker  # noqa: F401
    from app.core.config import settings

    name = settings.EVALUATION_MODEL.partition(":")[0]
    assert PROVIDERS[name].module in sys.modules


def test_preloading_an_unknown_provider_is_left_to_build_evaluator():
    preload_model_library("openai_unknown:gpt")


def test_claude_needs_its_own_key():
    with pytest.raises(ValueError, match="anthropic_api_key"):
        build_structured_model("anthropic:claude-haiku-5-5", google_api_key="k")


@pytest.mark.parametrize("spec", ["gemini-3.8-flash", "openai_unknown:gpt", ":model"])
def test_unknown_or_malformed_model_specs_are_rejected(spec):
    with pytest.raises(ValueError):
        build_structured_model(spec, google_api_key="test-key")


class StubChat:
    """Stands in for a LangChain chat model's structured-output runnable."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.messages = None

    def with_structured_output(self, schema, **kwargs):
        def run(messages):
            self.messages = messages
            return self.behaviour(schema)

        return RunnableLambda(run)


def test_langchain_adapter_returns_the_schema_instance():
    chat = StubChat(lambda schema: ANSWER)
    model = LangChainStructuredModel(chat, model_id="stub")  # type: ignore[arg-type]

    result = asyncio.run(model.generate(Assessment, system="sys", prompt="p"))

    assert isinstance(result, Assessment)
    assert [m.type for m in chat.messages] == ["system", "human"]


def keys(node):
    """Every key anywhere in a JSON schema."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from keys(value)


def test_the_model_is_sent_a_schema_without_size_limits():
    """Gemini rejects nested item and length limits as "too many states"; we validate them."""
    sent = {}

    def capture(schema):
        sent["schema"] = schema
        return ANSWER

    model = LangChainStructuredModel(StubChat(capture), model_id="stub")  # type: ignore[arg-type]
    asyncio.run(model.generate(Assessment, system="s", prompt="p"))

    sent_keys = set(keys(sent["schema"]))
    assert not {"maxItems", "minItems", "maxLength", "minLength", "pattern"} & sent_keys
    assert {"question_pattern", "description", "enum"} <= sent_keys
    # Self-contained: references are inlined, so nested fields are still there.
    assert not {"$ref", "$defs"} & sent_keys
    assert {"student_quote", "next_goal", "turn_refs"} <= sent_keys
    # Evidence first, then the report, in the schema the model fills.
    assert list(sent["schema"]["properties"]) == ["evidence", "report"]


def test_the_model_is_never_offered_previous_stages():
    """Earlier stages are written by code, so the model cannot be anchored by them."""
    sent = {}

    def capture(schema):
        sent["schema"] = schema
        return ANSWER

    model = LangChainStructuredModel(StubChat(capture), model_id="stub")  # type: ignore[arg-type]
    asyncio.run(model.generate(Assessment, system="s", prompt="p"))

    sent_keys = set(keys(sent["schema"]))
    assert "previous_stages" not in sent_keys
    assert "concept_key" in sent_keys


def test_a_report_written_before_memory_still_reads():
    stored = REPORT | {
        "schema_version": 1,
        "evidence_status": "assessed",
        "progress": {"starting": 0, "building": 1, "secure": 1, "extending": 0},
        "generator_id": "google_genai:gemini-3.8-flash:prompt-v6",
    }
    report = VivaReport.model_validate(stored)

    assert report.previous_stages is None
    assert [c.concept_key for c in report.concepts] == [None, None]


def test_the_provider_options_reach_with_structured_output():
    sent = {}

    class Capturing(StubChat):
        def with_structured_output(self, schema, **kwargs):
            sent.update(kwargs)
            return super().with_structured_output(schema, **kwargs)

    model = LangChainStructuredModel(
        Capturing(lambda schema: ANSWER),  # type: ignore[arg-type]
        model_id="stub",
        structured_output={"method": "json_schema"},
    )
    asyncio.run(model.generate(Assessment, system="s", prompt="p"))
    assert sent == {"method": "json_schema"}


def test_a_missing_credential_is_a_clear_error():
    with pytest.raises(ValueError, match="needs the"):
        build_structured_model("google_genai:gemini-3.5-flash-lite", unrelated_key="x")


def test_too_many_items_from_a_model_are_trimmed_not_fatal():
    many = REPORT | {"strengths": [REPORT["strengths"][0]] * 9}
    assert len(ReportDraft.model_validate(many).strengths) == 4


def test_langchain_adapter_hides_provider_error_details():
    def boom(schema):
        raise RuntimeError("student said something secret")

    model = LangChainStructuredModel(StubChat(boom), model_id="stub")  # type: ignore[arg-type]
    with pytest.raises(EvaluationFailed) as failure:
        asyncio.run(model.generate(Assessment, system="s", prompt="p"))
    assert "secret" not in str(failure.value)
    assert "RuntimeError" in str(failure.value)
    assert failure.value.status is None


def test_the_provider_status_is_kept_from_a_wrapped_error():
    """LangChain re-raises Google's error as its own type, with Google's as the cause."""

    class ProviderError(Exception):
        code = 503

    def overloaded(schema):
        try:
            raise ProviderError("This model is experiencing high demand")
        except ProviderError as cause:
            raise RuntimeError("wrapped") from cause

    model = LangChainStructuredModel(StubChat(overloaded), model_id="stub")  # type: ignore[arg-type]
    with pytest.raises(EvaluationFailed) as failure:
        asyncio.run(model.generate(Assessment, system="s", prompt="p"))
    assert failure.value.status == 503
    assert failure.value.kind == "provider"


# --- As a tool --------------------------------------------------------------


@pytest.mark.parametrize(
    "quote",
    [
        "पौध",  # part of "पौधे"
        "है",  # part of "हैं"
        "plant",  # part of "plants"
        "...",  # nothing left after normalising
    ],
)
def test_a_quote_must_be_whole_words_the_student_said(quote):
    turns = number_turns(
        make_input(
            turns=[
                ("examiner", "Plants ko khana banane ke liye kya chahiye?"),
                ("student", "पौधे खाना बनाते हैं, plants need light."),
            ]
        )
    )
    claimed = exchanges()[0].model_copy(
        update={"question_turn": "T1", "answer_turns": ["T2"], "student_quote": quote}
    )
    assert grounded_exchanges([claimed], turns) == []


def test_the_evaluator_is_usable_as_a_langchain_tool():
    tool = as_tool(TranscriptEvaluator(ScriptedModel(ANSWER)))

    result = asyncio.run(tool.ainvoke(make_input().model_dump(mode="json")))

    assert tool.name == "evaluate_viva"
    assert result["overview"] == REPORT["overview"]
    assert "score" not in result


def test_hindi_and_hinglish_quotes_match_only_the_words_said():
    """Devanagari vowel signs are part of a word: "पौधे" must not shrink to "प ध"."""
    turns = number_turns(
        make_input(
            turns=[
                ("examiner", "Plants ko khana banane ke liye kya chahiye?"),
                ("student", "पौधे सूरज की रोशनी से खाना बनाते हैं, using chlorophyll."),
            ]
        )
    )
    quote = exchanges()[0].model_copy(
        update={"question_turn": "T1", "answer_turns": ["T2"]}
    )
    said = quote.model_copy(update={"student_quote": "सूरज की रोशनी से खाना"})
    mixed = quote.model_copy(update={"student_quote": "बनाते हैं using CHLOROPHYLL"})
    # Same consonants, different vowel signs: a different word.
    other_word = quote.model_copy(update={"student_quote": "पढ़े"})
    assert grounded_exchanges([said, mixed, other_word], turns) == [said, mixed]
