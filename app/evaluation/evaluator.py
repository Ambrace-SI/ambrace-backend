"""The evaluation agent: one structured model call, then checks in code.

    enough student speech? ─ no ─────────────────────────► insufficient report
       │ yes
    one model call: evidence first, then the report written from it
       │
    keep evidence whose quotes are the student's own words
       │ none listed ────────────────────────────────────► insufficient report
       │ listed, none found ─────────────────────────────► EvaluationFailed
    keep findings that cite that evidence
       │ nothing left ───────────────────────────────────► EvaluationFailed
       └─► report

Why one call: the model call is the only step that can fail for reasons
outside our control (provider load, network), and every extra call in a row
multiplies that risk and the wait. Writing evidence and report in one answer
keeps the evidence-first method. The grounding never depended on the model
checking itself: it is the code below, and it costs nothing to run.

Nothing here keeps state between calls, so the transcript lives only for one
evaluation and is never persisted.
"""

import logging

from app.evaluation.contracts import (
    Assessment,
    EvaluationInput,
    StageCounts,
    VivaReport,
)
from app.evaluation.grounding import (
    ground_report,
    grounded_exchanges,
    has_enough_student_speech,
    number_turns,
)
from app.evaluation.ports import EvaluationFailed, StructuredModel
from app.evaluation.prompts import PROMPT_VERSION, SYSTEM, build_prompt

logger = logging.getLogger(__name__)

INSUFFICIENT_OVERVIEW = (
    "We did not hear enough of your own explanations in this session to describe "
    "your understanding. This is not a judgement of what you know: a longer "
    "conversation will give a much clearer picture."
)
INSUFFICIENT_GOAL = (
    "Try another viva on this topic and explain your thinking out loud, even when "
    "you are unsure."
)
INSUFFICIENT_COVERAGE = (
    "Too little was said in this session for any concept to be assessed."
)


class TranscriptEvaluator:
    """A `VivaEvaluator` that asks the model once and trusts only what code can check."""

    def __init__(self, model: StructuredModel):
        self._model = model

    @property
    def id(self) -> str:
        return f"{self._model.id}:prompt-{PROMPT_VERSION}"

    async def evaluate(self, data: EvaluationInput) -> VivaReport:
        turns = number_turns(data)
        if not has_enough_student_speech(turns):
            return self._insufficient()

        answer = await self._model.generate(
            Assessment, system=SYSTEM, prompt=build_prompt(data, turns)
        )

        if all(e.outcome == "no_answer" for e in answer.evidence):
            # The model found no answer to assess (no evidence, or only
            # questions the student did not answer): that is the session, not a
            # fault. Its report would have nothing to cite and could only fail
            # grounding, showing the student "Try again" for a viva with no
            # answers in it.
            return self._insufficient()
        # Counts only, in every log line below: the items quote the student.
        evidence = grounded_exchanges(answer.evidence, turns)
        if not evidence:
            raise EvaluationFailed(
                f"None of {len(answer.evidence)} evidence items matched the transcript",
                kind="grounding",
            )
        if len(evidence) < len(answer.evidence):
            logger.warning(
                "event=evaluation_evidence_dropped dropped=%d kept=%d",
                len(answer.evidence) - len(evidence),
                len(evidence),
            )

        grounded = ground_report(answer.report, evidence)
        if grounded.dropped:
            logger.warning(
                "event=evaluation_findings_dropped %s",
                " ".join(f"{where}={n}" for where, n in grounded.dropped.items()),
            )
        if not grounded.has_findings:
            raise EvaluationFailed(
                "No finding in the report cited the checked evidence",
                kind="grounding",
            )

        report = grounded.report
        return VivaReport(
            **report.model_dump(),
            evidence_status="assessed",
            progress=StageCounts.of(report.concepts),
            generator_id=self.id,
        )

    def _insufficient(self) -> VivaReport:
        return VivaReport(
            overview=INSUFFICIENT_OVERVIEW,
            next_goal=INSUFFICIENT_GOAL,
            concepts=[],
            strengths=[],
            areas_to_work_on=[],
            next_steps=[],
            coverage_note=INSUFFICIENT_COVERAGE,
            evidence_status="insufficient_evidence",
            progress=StageCounts(),
            generator_id=self.id,
        )
