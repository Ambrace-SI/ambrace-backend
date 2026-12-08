"""Transcript-based viva evaluation, independent of the web API and the voice provider.

Nothing here imports FastAPI, storage or settings, so the package can move into
a LiveKit worker or its own service unchanged. `build_evaluator` is the one
composition helper.

LangChain loads only when an evaluator is built: storage and API code import
`app.evaluation.contracts`, and that must not slow every cold start.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.evaluation.ports import VivaEvaluator


def build_evaluator(model_spec: str, **model_options: Any) -> "VivaEvaluator":
    from app.evaluation.evaluator import TranscriptEvaluator
    from app.evaluation.models import build_structured_model

    return TranscriptEvaluator(build_structured_model(model_spec, **model_options))
