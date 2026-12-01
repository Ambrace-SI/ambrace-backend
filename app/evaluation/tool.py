"""The evaluator as a LangChain tool, for an orchestrating agent or a LiveKit worker.

The HTTP service calls `VivaEvaluator.evaluate` directly; this wrapper exists so
the same agent can be handed to anything that speaks LangChain tools.
"""

from typing import Any

from langchain_core.tools import StructuredTool

from app.evaluation.contracts import EvaluationInput
from app.evaluation.ports import VivaEvaluator


def as_tool(evaluator: VivaEvaluator) -> StructuredTool:
    async def evaluate_viva(**fields: Any) -> dict[str, Any]:
        report = await evaluator.evaluate(EvaluationInput.model_validate(fields))
        return report.model_dump(mode="json")

    return StructuredTool.from_function(
        coroutine=evaluate_viva,
        name="evaluate_viva",
        description=(
            "Write an evidence-based learning report (no score) from the transcript "
            "of a finished oral viva and the class/syllabus scope it covered."
        ),
        args_schema=EvaluationInput,
    )
