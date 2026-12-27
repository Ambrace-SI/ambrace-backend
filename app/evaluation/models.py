"""Choose the evaluation model from a "provider:model" spec, through LangChain.

Everything model-specific lives here: the client, credentials, timeouts,
sampling, retries and how structured output is requested. Prompts and the
evaluator never change when the model does.

Spec example: "google_genai:gemini-3.5-flash-lite" (Google AI Studio).

To add a provider: install its LangChain package and add one `Provider` to
PROVIDERS.
"""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from app.evaluation.ports import EvaluationFailed, SchemaT

logger = logging.getLogger(__name__)

# Per attempt; the caller's own deadline bounds the whole evaluation. Reports are
# written by a worker, not inside a request, so a slower model has room.
REQUEST_TIMEOUT_SECONDS = 50
# Attempts in all, the first included: one retry. Google's SDK counts attempts,
# not retries (`max_retries=1` means none), and retries only transient answers
# (408, 429, 5xx) after about a second. A 503 "high demand" is the common
# case: it comes back in a second or two, and the worker's deadline has room for
# the retry; the student's Retry button covers what still fails.
ATTEMPTS = 2


class LangChainStructuredModel:
    """Any LangChain chat model as a `StructuredModel`, via native structured output."""

    def __init__(
        self,
        chat_model: BaseChatModel,
        model_id: str,
        structured_output: dict[str, Any] | None = None,
    ):
        self._chat = chat_model
        self._id = model_id
        # Provider-specific arguments to `with_structured_output`, e.g. method.
        self._structured_output = structured_output or {}

    @property
    def id(self) -> str:
        return self._id

    async def generate(
        self, schema: type[SchemaT], *, system: str, prompt: str
    ) -> SchemaT:
        runnable = self._chat.with_structured_output(
            _model_facing_schema(schema), **self._structured_output
        )
        try:
            answer = await runnable.ainvoke(
                [SystemMessage(content=system), HumanMessage(content=prompt)]
            )
            return schema.model_validate(answer)
        except Exception as error:
            # Type names and status only: provider errors and validation errors
            # can echo transcript text back.
            status = _http_status(error)
            raise EvaluationFailed(
                f"{self._id} failed for {schema.__name__}: {type(error).__name__}",
                status=status,
            ) from None


def _http_status(error: BaseException) -> int | None:
    """The provider's HTTP status, if any, from the error or the one it wraps.

    LangChain re-raises provider errors as its own types, keeping the
    original as the cause; providers name the field `code` or `status_code`.
    """
    current: BaseException | None = error
    while current is not None:
        for name in ("code", "status_code"):
            value = getattr(current, name, None)
            if isinstance(value, int) and 100 <= value <= 599:
                return value
        current = current.__cause__
    return None


_SIZE_KEYWORDS = frozenset(
    {"pattern", "minLength", "maxLength", "minItems", "maxItems"}
)


def _model_facing_schema(schema: type[SchemaT]) -> dict[str, Any]:
    """A self-contained schema without size limits; Pydantic enforces them later.

    The lowest common denominator across providers:
    - Size limits are dropped: Gemini rejects nested item and length limits as
      "too many states for serving".
    - `$ref`s are inlined and `$defs` removed: not every provider resolves
      references, and a flat schema is the safest common shape.
    Shapes, enums and descriptions are kept.
    """
    raw = schema.model_json_schema()
    definitions = raw.pop("$defs", {})

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return clean(definitions[ref.removeprefix("#/$defs/")])
            return {k: clean(v) for k, v in node.items() if k not in _SIZE_KEYWORDS}
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    return clean(raw)


def _sampling(options: dict[str, Any]) -> dict[str, Any]:
    """Sampling stays at the model's default unless a temperature is passed.

    Google and OpenAI both advise defaults for their current reasoning models,
    and newer models reject custom values.
    """
    return {"temperature": options["temperature"]} if "temperature" in options else {}


def _credential(options: dict[str, Any], name: str) -> str:
    value = options.get(name)
    if not value:
        raise ValueError(f"This model provider needs the '{name}' option")
    return str(value)


def _google_genai(model: str, options: dict[str, Any]) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=model,
        google_api_key=_credential(options, "google_api_key"),
        timeout=REQUEST_TIMEOUT_SECONDS,
        max_retries=ATTEMPTS,
        **_sampling(options),
    )


# Room for the evidence list and the report; a cut-off answer fails the schema.
MAX_OUTPUT_TOKENS = 16_000


def _anthropic(model: str, options: dict[str, Any]) -> BaseChatModel:
    from langchain_anthropic import ChatAnthropic

    # Current Claude models think adaptively and reject sampling settings, so
    # depth is set through effort; "low" keeps a report call to seconds.
    return ChatAnthropic(
        model=model,
        api_key=_credential(options, "anthropic_api_key"),
        max_tokens=MAX_OUTPUT_TOKENS,
        effort=options.get("effort", "low"),
        default_request_timeout=REQUEST_TIMEOUT_SECONDS,
        # Anthropic's SDK counts retries, not attempts.
        max_retries=ATTEMPTS - 1,
    )


@dataclass(frozen=True)
class Provider:
    build: Callable[[str, dict[str, Any]], BaseChatModel]
    # The LangChain package `build` imports, loaded ahead by preload_model_library.
    module: str
    structured_output: dict[str, Any] = field(default_factory=dict)


PROVIDERS: dict[str, Provider] = {
    "google_genai": Provider(_google_genai, "langchain_google_genai"),
    # Native structured outputs: "function_calling" forces a tool choice, which
    # cannot be combined with thinking (on for Claude 5 models, and turned on
    # here by `effort`) and which Sonnet and Opus 5.5 refuse outright.
    "anthropic": Provider(_anthropic, "langchain_anthropic", {"method": "json_schema"}),
}


def build_structured_model(spec: str, **options: Any) -> LangChainStructuredModel:
    """Build e.g. "google_genai:gemini-3.5-flash-lite".

    `options` carries credentials and tuning for every provider (e.g.
    google_api_key, anthropic_api_key, temperature, effort); each provider reads only
    its own. Raises ValueError for an unknown spec or a missing credential.
    """
    name, _, model = spec.partition(":")
    if not model or name not in PROVIDERS:
        raise ValueError(
            f"Model spec must be 'provider:model' with provider in {sorted(PROVIDERS)}"
        )
    # Transcripts are children's speech: never send them to LangSmith unless a
    # developer explicitly opts in for synthetic data.
    os.environ.setdefault("LANGSMITH_TRACING", "false")
    os.environ.setdefault("LANGCHAIN_TRACING_V2", "false")
    provider = PROVIDERS[name]
    return LangChainStructuredModel(
        provider.build(model, options), spec, provider.structured_output
    )
