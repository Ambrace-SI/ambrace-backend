"""The two seams of the evaluation agent.

`VivaEvaluator` is what callers depend on: swap it to try a different approach
entirely. `StructuredModel` is narrower: swap it to run the same evaluator on
another provider or model.
"""

from typing import Literal, Protocol, TypeVar

from pydantic import BaseModel

from app.evaluation.contracts import EvaluationInput, VivaReport

SchemaT = TypeVar("SchemaT", bound=BaseModel)

# provider: the model call failed (network, quota, timeout, unparsable answer).
# grounding: an answer came back, but none of it was supported by the transcript.
FailureKind = Literal["provider", "grounding"]


class EvaluationFailed(Exception):
    """No usable report could be produced. Callers may retry.

    `kind` and `status` (the provider's HTTP status, when it sent one) are safe
    to log anywhere. The message must never contain transcript or report text,
    but callers should still log only `kind` and `status`.
    """

    def __init__(
        self,
        message: str,
        kind: FailureKind = "provider",
        status: int | None = None,
    ):
        super().__init__(message)
        self.kind: FailureKind = kind
        self.status = status


class StructuredModel(Protocol):
    """A chat model that answers with an instance of the given Pydantic schema."""

    @property
    def id(self) -> str: ...

    async def generate(
        self, schema: type[SchemaT], *, system: str, prompt: str
    ) -> SchemaT:
        """Raise EvaluationFailed on transport, provider or parse errors."""
        ...


class VivaEvaluator(Protocol):
    @property
    def id(self) -> str: ...

    async def evaluate(self, data: EvaluationInput) -> VivaReport:
        """Raise EvaluationFailed when no grounded report can be written."""
        ...
