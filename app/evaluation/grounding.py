"""Deterministic checks that keep the report tied to what the student actually said.

The model cites turns as T1, T2, ... These functions number the turns, keep
only evidence whose citations and quotes are found in the transcript, and keep
only report findings that cite that evidence. Code, not a model, has the last
word on what the student said.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from app.evaluation.contracts import (
    EvaluationInput,
    EvidencedPoint,
    Exchange,
    ReportDraft,
)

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
        if _has_words(said.split(), _normalise(exchange.student_quote).split()):
            kept.append(exchange)
    return kept


@dataclass
class Grounded:
    """A report cut down to the findings its evidence supports, and what was cut."""

    report: ReportDraft
    dropped: dict[str, int] = field(default_factory=dict)

    @property
    def has_findings(self) -> bool:
        """Whether anything the student did is still shown, with its evidence."""
        r = self.report
        assessed = [c for c in r.concepts if c.stage is not None]
        return bool(assessed or r.strengths or r.areas_to_work_on)


def ground_report(report: ReportDraft, evidence: list[Exchange]) -> Grounded:
    """Keep only findings that cite the student's answers in the checked evidence.

    A finding is a claim about what the student said, so it stands only on a
    turn the evidence check has already matched to the student's own words.
    Citations to anything else are removed; a finding left with none is
    removed with them, rather than shown unsupported. A concept that was in
    scope but not tested (`stage` null) needs no citation.
    """
    allowed = {ref for exchange in evidence for ref in exchange.answer_turns}
    dropped: dict[str, int] = {}

    def cited(refs: list[str]) -> list[str]:
        return [ref for ref in refs if ref in allowed]

    def keep[T: EvidencedPoint](where: str, points: list[T]) -> list[T]:
        kept = [
            p.model_copy(update={"turn_refs": cited(p.turn_refs)})
            for p in points
            if cited(p.turn_refs)
        ]
        if len(kept) < len(points):
            dropped[where] = len(points) - len(kept)
        return kept

    concepts = [
        c.model_copy(update={"turn_refs": cited(c.turn_refs)})
        for c in report.concepts
        if c.stage is None or cited(c.turn_refs)
    ]
    if len(concepts) < len(report.concepts):
        dropped["concepts"] = len(report.concepts) - len(concepts)

    grounded = report.model_copy(
        update={
            "concepts": concepts,
            "strengths": keep("strengths", report.strengths),
            "areas_to_work_on": keep("areas_to_work_on", report.areas_to_work_on),
        }
    )
    return Grounded(report=grounded, dropped=dropped)


def _is_word_char(ch: str) -> bool:
    """Letters, digits and combining marks: Devanagari vowel signs are part of a word.

    Python's `\\w` and `\\b` treat a vowel sign such as "ा" as a non-word
    character, so they split "रिया" and miss the boundary after it.
    """
    return ch.isalnum() or unicodedata.category(ch).startswith("M")


def _normalise(text: str) -> str:
    """Compare words, not punctuation or case: "It CANT" matches "it can't"."""
    text = re.sub(r"['’`]", "", unicodedata.normalize("NFC", text).casefold())
    return " ".join("".join(ch if _is_word_char(ch) else " " for ch in text).split())


def _has_words(said: list[str], quote: list[str]) -> bool:
    """Whether the quote is a run of whole words the student said, in order.

    A substring match would accept "है" from "हैं" or "plant" from "plants".
    """
    n = len(quote)
    return n > 0 and any(said[i : i + n] == quote for i in range(len(said) - n + 1))


def _name_redactor(name: str | None):
    parts = {p for p in unicodedata.normalize("NFC", name or "").split() if len(p) >= 2}
    if not parts:
        return lambda text: text
    patterns = [re.compile(re.escape(p), re.IGNORECASE) for p in parts]

    def redact(text: str) -> str:
        text = unicodedata.normalize("NFC", text)

        def is_whole_word(start: int, end: int) -> bool:
            before = text[start - 1] if start else " "
            after = text[end] if end < len(text) else " "
            return not (_is_word_char(before) or _is_word_char(after))

        # Check each part on its own, so "Sharma" inside "Sharmaji" is left
        # alone without exposing the "Riya" before it.
        spans = sorted(
            (m.start(), m.end())
            for pattern in patterns
            for m in pattern.finditer(text)
            if is_whole_word(m.start(), m.end())
        )
        # "Riya Sharma" becomes one placeholder, not two.
        merged: list[list[int]] = []
        for start, end in spans:
            if merged and not text[merged[-1][1] : start].strip():
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        for start, end in reversed(merged):
            text = text[:start] + STUDENT_PLACEHOLDER + text[end:]
        return text

    return redact
