"""Deterministic checks that keep the report tied to what the student actually said.

Model answers cite turns as T1, T2, ... These functions number the turns, then
reject evidence whose citations or quotes cannot be found. Code, not a model,
has the last word on whether evidence exists.
"""

import re
from dataclasses import dataclass

from app.evaluation.contracts import EvaluationInput, Exchange, ReportDraft

# Below this, there is not enough of the student's own explanation to judge.
MIN_STUDENT_TURNS = 2
MIN_STUDENT_WORDS = 15

STUDENT_PLACEHOLDER = "the student"


@dataclass(frozen=True)
class NumberedTurn:
    ref: str
    speaker: str
    text: str


def number_turns(data: EvaluationInput) -> list[NumberedTurn]:
    """Number turns from T1 and redact the student's name before any model sees them."""
    redact = _name_redactor(data.student_name)
    return [
        NumberedTurn(ref=f"T{i}", speaker=turn.speaker, text=redact(turn.text))
        for i, turn in enumerate(data.transcript.turns, start=1)
    ]


def has_enough_student_speech(turns: list[NumberedTurn]) -> bool:
    student = [t for t in turns if t.speaker == "student"]
    words = sum(len(t.text.split()) for t in student)
    return len(student) >= MIN_STUDENT_TURNS and words >= MIN_STUDENT_WORDS


def grounded_exchanges(
    exchanges: list[Exchange], turns: list[NumberedTurn]
) -> list[Exchange]:
    """Keep exchanges whose question is the examiner's and whose quote is the student's."""
    by_ref = {t.ref: t for t in turns}
    kept = []
    for exchange in exchanges:
        question = by_ref.get(exchange.question_turn)
        answers = [by_ref.get(ref) for ref in exchange.answer_turns]
        if question is None or question.speaker != "examiner":
            continue
        if any(a is None or a.speaker != "student" for a in answers):
            continue
        said = " ".join(_normalise(a.text) for a in answers if a is not None)
        if _normalise(exchange.student_quote) in said:
            kept.append(exchange)
    return kept


def report_problems(report: ReportDraft, turns: list[NumberedTurn]) -> list[str]:
    """Describe every citation the writer must fix; empty when the report is grounded."""
    speakers = {t.ref: t.speaker for t in turns}
    problems: list[str] = []

    def check(where: str, refs: list[str], needs_evidence: bool) -> None:
        if needs_evidence and not refs:
            problems.append(f"{where} has no turn_refs; cite the student's answer.")
        for ref in refs:
            if ref not in speakers:
                problems.append(f"{where} cites {ref}, which does not exist.")
            elif speakers[ref] != "student":
                problems.append(
                    f"{where} cites {ref}, an examiner turn; cite the student's own answer."
                )

    for c in report.concepts:
        check(f"Concept '{c.concept}'", c.turn_refs, c.stage is not None)
    for s in report.strengths:
        check(f"Strength '{s.point[:60]}'", s.turn_refs, True)
    for g in report.areas_to_work_on:
        check(f"Area to work on '{g.point[:60]}'", g.turn_refs, True)
    return problems


def _normalise(text: str) -> str:
    """Compare words, not punctuation or case: "It CANT" matches "it can't"."""
    text = re.sub(r"['’`]", "", text.casefold())
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def _name_redactor(name: str | None):
    parts = sorted(
        {p for p in re.split(r"\s+", (name or "").strip()) if len(p) >= 2},
        key=len,
        reverse=True,
    )
    if not parts:
        return lambda text: text
    one = "(?:" + "|".join(re.escape(p) for p in parts) + ")"
    # "Riya Sharma" becomes one placeholder, not two.
    pattern = re.compile(rf"\b{one}(?:\s+{one})*\b", re.IGNORECASE)
    return lambda text: pattern.sub(STUDENT_PLACEHOLDER, text)
