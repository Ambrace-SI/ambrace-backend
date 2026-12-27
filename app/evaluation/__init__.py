"""Transcript-based viva evaluation, independent of the web API and the voice provider.

Nothing here imports FastAPI, storage or settings, so the package can move into
a LiveKit worker or its own service unchanged. `build_evaluator` is the one
composition helper.

LangChain is not imported by this package itself: storage code imports
`app.evaluation.contracts` without it. Whatever writes reports (the report
worker function) calls `preload_model_library` once at start-up, so the chosen
model's library loads during Lambda's init phase rather than inside a report.
The API itself never evaluates and does not load it.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.evaluation.ports import VivaEvaluator


def preload_model_library(model_spec: str) -> None:
    """Import LangChain and the library of the spec's provider now.

    AWS advises initializing outside the handler: a function's static
    initialization runs once per execution environment and every later request
    reuses it. A lazy import here cost the first report on each new instance
    about 10 s of its 30 s limit. An unknown provider is left for
    `build_evaluator` to reject.
    """
    import importlib

    from app.evaluation.models import PROVIDERS

    provider = PROVIDERS.get(model_spec.partition(":")[0])
    if provider is not None:
        importlib.import_module(provider.module)


def build_evaluator(model_spec: str, **model_options: Any) -> "VivaEvaluator":
    from app.evaluation.evaluator import TranscriptEvaluator
    from app.evaluation.models import build_structured_model

    return TranscriptEvaluator(build_structured_model(model_spec, **model_options))
