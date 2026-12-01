"""The evaluation agent as a LangGraph state graph.

    prepare ─(too little speech)─────────────────────────► insufficient ─► END
       │
    extract_evidence ─► (no grounded evidence) ──────────► insufficient
       │
    write_report ─► verify ─(problems, one repair)─► write_report
                      │
                      └─► finish ─► END   (or EvaluationFailed)

No checkpointer is configured: graph state, which holds the transcript, lives
only for one call and is never persisted.
"""

import logging
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from app.evaluation.contracts import (
    EvaluationInput,
    EvidenceLedger,
    Exchange,
    ReportDraft,
    StageCounts,
    VivaReport,
)
from app.evaluation.grounding import (
    NumberedTurn,
    grounded_exchanges,
    has_enough_student_speech,
    number_turns,
    report_problems,
)
from app.evaluation.ports import EvaluationFailed, StructuredModel
from app.evaluation.prompts import (
    EVIDENCE_SYSTEM,
    PROMPT_VERSION,
    REPORT_SYSTEM,
    build_evidence_prompt,
    build_report_prompt,
)

logger = logging.getLogger(__name__)

REPORT_ATTEMPTS = 2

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


class EvaluationState(TypedDict, total=False):
    data: EvaluationInput
    turns: list[NumberedTurn]
    evidence: list[Exchange]
    draft: ReportDraft
    problems: list[str]
    attempts: int
    report: VivaReport


class LangGraphEvaluator:
    """A `VivaEvaluator` that extracts evidence, writes from it and checks citations."""

    def __init__(self, model: StructuredModel):
        self._model = model
        self._graph = self._build()

    @property
    def id(self) -> str:
        return f"{self._model.id}:prompt-{PROMPT_VERSION}"

    async def evaluate(self, data: EvaluationInput) -> VivaReport:
        state = await self._graph.ainvoke({"data": data})
        return state["report"]

    def _build(self):
        graph = StateGraph(EvaluationState)
        graph.add_node("prepare", self._prepare)
        graph.add_node("extract_evidence", self._extract_evidence)
        graph.add_node("write_report", self._write_report)
        graph.add_node("verify", self._verify)
        graph.add_node("finish", self._finish)
        graph.add_node("insufficient", self._insufficient)

        graph.add_edge(START, "prepare")
        graph.add_conditional_edges("prepare", self._after_prepare)
        graph.add_conditional_edges("extract_evidence", self._after_extract)
        graph.add_edge("write_report", "verify")
        graph.add_conditional_edges("verify", self._after_verify)
        graph.add_edge("finish", END)
        graph.add_edge("insufficient", END)
        return graph.compile()

    # --- Nodes --------------------------------------------------------------

    def _prepare(self, state: EvaluationState) -> EvaluationState:
        return {"turns": number_turns(state["data"]), "attempts": 0, "problems": []}

    async def _extract_evidence(self, state: EvaluationState) -> EvaluationState:
        ledger = await self._model.generate(
            EvidenceLedger,
            system=EVIDENCE_SYSTEM,
            prompt=build_evidence_prompt(state["data"], state["turns"]),
        )
        evidence = grounded_exchanges(ledger.exchanges, state["turns"])
        dropped = len(ledger.exchanges) - len(evidence)
        if dropped:
            logger.warning(
                "event=evaluation_evidence_dropped dropped=%d kept=%d",
                dropped,
                len(evidence),
            )
        return {"evidence": evidence}

    async def _write_report(self, state: EvaluationState) -> EvaluationState:
        draft = await self._model.generate(
            ReportDraft,
            system=REPORT_SYSTEM,
            prompt=build_report_prompt(
                state["data"], state["turns"], state["evidence"], state["problems"]
            ),
        )
        return {"draft": draft, "attempts": state["attempts"] + 1}

    def _verify(self, state: EvaluationState) -> EvaluationState:
        return {"problems": report_problems(state["draft"], state["turns"])}

    def _finish(self, state: EvaluationState) -> EvaluationState:
        draft = state["draft"]
        report = VivaReport(
            **draft.model_dump(),
            evidence_status="assessed",
            progress=StageCounts.of(draft.concepts),
            generator_id=self.id,
        )
        return {"report": report}

    def _insufficient(self, state: EvaluationState) -> EvaluationState:
        report = VivaReport(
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
        return {"report": report}

    # --- Routing ------------------------------------------------------------

    @staticmethod
    def _after_prepare(
        state: EvaluationState,
    ) -> Literal["extract_evidence", "insufficient"]:
        if has_enough_student_speech(state["turns"]):
            return "extract_evidence"
        return "insufficient"

    @staticmethod
    def _after_extract(
        state: EvaluationState,
    ) -> Literal["write_report", "insufficient"]:
        return "write_report" if state["evidence"] else "insufficient"

    @staticmethod
    def _after_verify(state: EvaluationState) -> Literal["finish", "write_report"]:
        if not state["problems"]:
            return "finish"
        if state["attempts"] < REPORT_ATTEMPTS:
            return "write_report"
        # Counts only: the problems quote report text.
        raise EvaluationFailed(
            f"Report was not grounded after {state['attempts']} attempts "
            f"({len(state['problems'])} citation problems)",
            kind="grounding",
        )
