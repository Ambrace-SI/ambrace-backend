"""The transcript evaluation agent: contract, graph behaviour and model seams.

The graph is driven by a scripted `StructuredModel`, so these tests pin what
the agent does with model answers (grounding, repair, short-circuits, privacy)
without any network call.
"""

import asyncio
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, ValidationError

from app.evaluation.contracts import (
    EvaluationInput,
    EvidenceLedger,
    NextStep,
    ReportDraft,
    Transcript,
    VivaReport,
)
from app.evaluation.graph import LangGraphEvaluator
from app.evaluation.grounding import (
    grounded_exchanges,
    number_turns,
    report_problems,
)
from app.evaluation.models import LangChainStructuredModel, build_structured_model
from app.evaluation.ports import EvaluationFailed
from app.evaluation.prompts import EVIDENCE_SYSTEM, PROMPT_VERSION, REPORT_SYSTEM
from app.evaluation.tool import as_tool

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


LEDGER = {
    "exchanges": [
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
}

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


class ScriptedModel:
    """Answers each schema from its own queue and records every request."""

    id = "fake-model"

    def __init__(self, answers: dict[type[BaseModel], list[Any]]):
        self.answers = {schema: list(queue) for schema, queue in answers.items()}
        self.calls: list[tuple[type[BaseModel], str, str]] = []

    async def generate(self, schema, *, system: str, prompt: str):
        self.calls.append((schema, system, prompt))
        answer = self.answers[schema].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return schema.model_validate(answer)

    def prompts_for(self, schema) -> list[str]:
        return [prompt for s, _, prompt in self.calls if s is schema]


def evaluate(model, data=None) -> VivaReport:
    return asyncio.run(LangGraphEvaluator(model).evaluate(data or make_input()))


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


# --- Grounding --------------------------------------------------------------


def test_turns_are_numbered_and_the_student_name_is_redacted():
    turns = number_turns(make_input())
    assert [t.ref for t in turns][:2] == ["T1", "T2"]
    assert "Riya" not in turns[0].text and "the student" in turns[0].text


def test_a_quote_must_appear_in_the_cited_student_turns():
    turns = number_turns(make_input())
    ledger = EvidenceLedger.model_validate(LEDGER)
    invented = ledger.exchanges[0].model_copy(
        update={"student_quote": "chlorophyll traps light"}
    )
    examiner_answer = ledger.exchanges[0].model_copy(update={"answer_turns": ["T1"]})
    kept = grounded_exchanges([*ledger.exchanges, invented, examiner_answer], turns)
    assert kept == ledger.exchanges


def test_quote_matching_ignores_case_and_punctuation():
    turns = number_turns(make_input())
    exchange = EvidenceLedger.model_validate(LEDGER).exchanges[1]
    loose = exchange.model_copy(
        update={"student_quote": "It CANT make food without light!"}
    )
    assert grounded_exchanges([loose], turns) == [loose]


def test_report_problems_name_bad_references():
    turns = number_turns(make_input())
    report = ReportDraft.model_validate(REPORT)
    assert report_problems(report, turns) == []

    bad = REPORT | {
        "strengths": [{"point": "Explained light well.", "turn_refs": ["T3", "T99"]}]
    }
    problems = report_problems(ReportDraft.model_validate(bad), turns)
    assert any("T3" in p and "examiner" in p for p in problems)
    assert any("T99" in p for p in problems)


def test_assessed_findings_need_evidence():
    uncited = REPORT | {
        "concepts": [REPORT["concepts"][0] | {"turn_refs": []}],
    }
    problems = report_problems(
        ReportDraft.model_validate(uncited), number_turns(make_input())
    )
    assert any("Raw materials" in p for p in problems)


# --- Graph ------------------------------------------------------------------


def test_writes_a_grounded_report_from_extracted_evidence():
    model = ScriptedModel({EvidenceLedger: [LEDGER], ReportDraft: [REPORT]})
    report = evaluate(model)

    assert report.evidence_status == "assessed"
    assert report.overview == REPORT["overview"]
    assert report.generator_id == f"fake-model:prompt-{PROMPT_VERSION}"
    assert [schema for schema, _, _ in model.calls] == [EvidenceLedger, ReportDraft]
    # The writer works from the checked evidence.
    assert "Role of light" in model.prompts_for(ReportDraft)[0]


def test_progress_is_counted_from_the_concept_stages():
    model = ScriptedModel({EvidenceLedger: [LEDGER], ReportDraft: [REPORT]})
    report = evaluate(model)

    assert report.progress.model_dump() == {
        "starting": 0,
        "building": 1,
        "secure": 1,
        "extending": 0,
    }


def test_the_session_scope_reaches_both_model_steps():
    data = make_input().model_copy(
        update={"board": "ICSE", "custom_topics": ["Hydroponics"]}
    )
    model = ScriptedModel({EvidenceLedger: [LEDGER], ReportDraft: [REPORT]})
    evaluate(model, data)

    for _, _, prompt in model.calls:
        for value in ("ICSE", "Science", "Nutrition in Plants", "Photosynthesis"):
            assert value in prompt
        assert '"custom_topics": ["Hydroponics"]' in prompt


def test_no_board_or_textbook_is_hardcoded():
    for system in (EVIDENCE_SYSTEM, REPORT_SYSTEM):
        assert "NCERT" not in system and "CBSE" not in system


def test_the_report_is_written_for_the_student_alone():
    assert "parent" not in REPORT_SYSTEM.lower()
    assert "teacher" not in REPORT_SYSTEM.lower()
    assert "parent_prompt" not in NextStep.model_fields


def test_the_task_comes_after_the_data():
    model = ScriptedModel({EvidenceLedger: [LEDGER], ReportDraft: [REPORT]})
    evaluate(model)
    for _, _, prompt in model.calls:
        assert prompt.index("</transcript>") < prompt.index("<task>")
        assert prompt.rstrip().endswith("</task>")


def test_sampling_is_left_to_the_model_default():
    model = build_structured_model(
        "google_genai:gemini-3.5-flash-lite", google_api_key="test-key"
    )
    assert model._chat.temperature is None


def test_the_student_name_never_reaches_the_model():
    model = ScriptedModel({EvidenceLedger: [LEDGER], ReportDraft: [REPORT]})
    evaluate(model)
    for _, system, prompt in model.calls:
        assert "Riya" not in prompt and "Sharma" not in prompt
        assert "Riya" not in system


def test_too_little_student_speech_skips_the_model():
    model = ScriptedModel({})
    report = evaluate(model, make_input(turns=[TURNS[0], ("student", "Hmm, okay.")]))

    assert model.calls == []
    assert report.evidence_status == "insufficient_evidence"
    assert report.progress.model_dump() == dict.fromkeys(
        ("starting", "building", "secure", "extending"), 0
    )
    assert report.concepts == [] and report.strengths == []
    assert report.areas_to_work_on == []


def test_no_grounded_evidence_gives_an_insufficient_report():
    invented = {
        "exchanges": [
            LEDGER["exchanges"][0] | {"student_quote": "chlorophyll is green"}
        ]
    }
    model = ScriptedModel({EvidenceLedger: [invented]})
    report = evaluate(model)

    assert report.evidence_status == "insufficient_evidence"
    assert [schema for schema, _, _ in model.calls] == [EvidenceLedger]


def test_an_ungrounded_report_is_repaired_once():
    citing_examiner = REPORT | {
        "strengths": [{"point": "Explained light well.", "turn_refs": ["T3"]}]
    }
    model = ScriptedModel(
        {EvidenceLedger: [LEDGER], ReportDraft: [citing_examiner, REPORT]}
    )
    report = evaluate(model)

    assert report.strengths[0].turn_refs == ["T2"]
    retry_prompt = model.prompts_for(ReportDraft)[1]
    assert "T3" in retry_prompt and "examiner" in retry_prompt


def test_fails_when_the_repaired_report_is_still_ungrounded():
    citing_unknown = REPORT | {
        "strengths": [{"point": "Explained light well.", "turn_refs": ["T42"]}]
    }
    model = ScriptedModel(
        {EvidenceLedger: [LEDGER], ReportDraft: [citing_unknown, citing_unknown]}
    )
    with pytest.raises(EvaluationFailed, match="grounded") as failure:
        evaluate(model)
    assert failure.value.kind == "grounding"


def test_model_failures_surface_as_evaluation_failed():
    model = ScriptedModel({EvidenceLedger: [EvaluationFailed("provider down")]})
    with pytest.raises(EvaluationFailed) as failure:
        evaluate(model)
    assert failure.value.kind == "provider"


# --- Model seam -------------------------------------------------------------


def test_model_spec_selects_provider_and_model():
    model = build_structured_model(
        "google_genai:gemini-3.8-flash", google_api_key="test-key"
    )
    assert model.id == "google_genai:gemini-3.8-flash"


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
    chat = StubChat(lambda schema: LEDGER)
    model = LangChainStructuredModel(chat, model_id="stub")  # type: ignore[arg-type]

    ledger = asyncio.run(model.generate(EvidenceLedger, system="sys", prompt="p"))

    assert isinstance(ledger, EvidenceLedger)
    assert [m.type for m in chat.messages] == ["system", "human"]


def test_the_model_is_sent_a_schema_without_size_limits():
    """Gemini rejects nested item and length limits as "too many states"; we validate them."""
    sent = {}

    def capture(schema):
        sent["schema"] = schema
        return LEDGER

    model = LangChainStructuredModel(StubChat(capture), model_id="stub")  # type: ignore[arg-type]
    asyncio.run(model.generate(EvidenceLedger, system="s", prompt="p"))

    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for value in node:
                yield from keys(value)

    sent_keys = set(keys(sent["schema"]))
    assert not {"maxItems", "minItems", "maxLength", "minLength", "pattern"} & sent_keys
    assert {"question_pattern", "description", "enum"} <= sent_keys
    # Self-contained: references are inlined, so nested fields are still there.
    assert not {"$ref", "$defs"} & sent_keys
    assert "student_quote" in sent_keys


def test_the_provider_options_reach_with_structured_output():
    sent = {}

    class Capturing(StubChat):
        def with_structured_output(self, schema, **kwargs):
            sent.update(kwargs)
            return super().with_structured_output(schema, **kwargs)

    model = LangChainStructuredModel(
        Capturing(lambda schema: LEDGER),  # type: ignore[arg-type]
        model_id="stub",
        structured_output={"method": "json_schema"},
    )
    asyncio.run(model.generate(EvidenceLedger, system="s", prompt="p"))
    assert sent == {"method": "json_schema"}


def test_a_missing_credential_is_a_clear_error():
    with pytest.raises(ValueError, match="needs the"):
        build_structured_model("google_genai:gemini-3.5-flash-lite", unrelated_key="x")


def test_too_many_items_from_a_model_are_trimmed_not_fatal():
    many = REPORT | {"strengths": [REPORT["strengths"][0]] * 9}
    assert len(ReportDraft.model_validate(many).strengths) == 4


def test_malformed_turn_refs_are_caught_by_grounding_not_parsing():
    odd = REPORT | {
        "strengths": [{"point": "Knew the inputs.", "turn_refs": ["turn 2"]}]
    }
    problems = report_problems(
        ReportDraft.model_validate(odd), number_turns(make_input())
    )
    assert any("turn 2" in p for p in problems)


def test_langchain_adapter_hides_provider_error_details():
    def boom(schema):
        raise RuntimeError("student said something secret")

    model = LangChainStructuredModel(StubChat(boom), model_id="stub")  # type: ignore[arg-type]
    with pytest.raises(EvaluationFailed) as failure:
        asyncio.run(model.generate(EvidenceLedger, system="s", prompt="p"))
    assert "secret" not in str(failure.value)
    assert "RuntimeError" in str(failure.value)


# --- As a tool --------------------------------------------------------------


def test_the_evaluator_is_usable_as_a_langchain_tool():
    model = ScriptedModel({EvidenceLedger: [LEDGER], ReportDraft: [REPORT]})
    tool = as_tool(LangGraphEvaluator(model))

    result = asyncio.run(tool.ainvoke(make_input().model_dump(mode="json")))

    assert tool.name == "evaluate_viva"
    assert result["overview"] == REPORT["overview"]
    assert "score" not in result
