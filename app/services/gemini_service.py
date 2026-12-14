"""Provision constrained Live credentials and the assessment prompt for browser vivas.

Audio is streamed directly by the client; this service never owns a Live socket.
Provider clients are request-scoped and failures expose only sanitized diagnostics.
"""

import asyncio
import datetime
import logging
import random
import time
from dataclasses import replace

import google.genai as genai
import httpx
from google.genai import errors, types

from app.core.config import settings
from app.schemas.viva import VivaStartRequest
from app.services.assessment_prompt import build_assessment_instruction
from app.services.gemini_live_config import (
    GeminiLiveConfig,
    build_live_token_config,
)

logger = logging.getLogger(__name__)

# Leave room for client cleanup and DynamoDB's bounded write in the 30s runtime.
TOKEN_PROVISIONING_BUDGET_SECONDS = 18
TOKEN_REQUEST_TIMEOUT_MS = 8000
TOKEN_PROVISIONING_ATTEMPTS = 2


def _transient_provisioning_error(error: Exception) -> bool:
    """Retry temporary transport/provider failures, never invalid keys or setup."""
    return isinstance(
        error,
        (
            TimeoutError,
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.RemoteProtocolError,
        ),
    ) or (
        isinstance(error, errors.APIError)
        and error.code in {408, 429, 500, 502, 503, 504}
    )


class GeminiTokenCreationError(RuntimeError):
    """Sanitized failure raised when Gemini rejects token creation."""


class GeminiTokenUnavailable(GeminiTokenCreationError):
    """Provisioning exhausted its transient recovery budget; callers may retry."""


GEMINI_LIVE_CONFIG = GeminiLiveConfig()


class GeminiService:
    """Mint credentials using a settings snapshot and the backend-owned assessment policy."""

    # The examiner's end-of-viva signal. It carries nothing: the browser sends
    # the transcript, the backend writes the report from it (app/evaluation),
    # and the browser opens the report page.
    _CONCLUDE_VIVA_TOOL = {
        "name": "conclude_viva",
        # Live defaults to non-blocking calls; conclusion must follow spoken closing.
        # BLOCKING needs the default (MINIMAL) thinking level, so none is set.
        "behavior": "BLOCKING",
        "description": (
            "Ends the viva. Call it once, right after the closing turn that tells "
            "the student their report will open on screen. Takes no arguments."
        ),
    }

    def __init__(self) -> None:
        """
        Initialize the GeminiService.

        Loads the Google API key from application settings and prepares
        the service instance for model interactions.
        """
        self._api_key = settings.GOOGLE_API_KEY
        self._config = replace(
            GEMINI_LIVE_CONFIG,
            model=settings.GEMINI_LIVE_MODEL,
            session_duration_minutes=settings.VIVA_SESSION_DURATION_MINUTES,
        )

    def generate_system_instruction(self, viva_request: VivaStartRequest) -> str:
        """
        Generate and return the system instruction (prompt) that guides
        the AI's behavior during the viva session.

        Parameters
        ----------
        viva_request : VivaStartRequest
            Object containing student name, topic, class level, and optional voice preference.

        Returns
        -------
        str
            A fully structured prompt for the Gemini model defining
            viva protocol, evaluation rules, and concluding behavior.
        """
        return build_assessment_instruction(
            viva_request, self._config.session_duration_minutes
        )

    async def _provision_token(
        self, client: genai.Client, instruction: str, request: VivaStartRequest
    ) -> tuple[types.AuthToken, dict, str]:
        """Recover one failed mint without persisting a viva or reusing stale deadlines.

        A disconnected POST may already have minted a credential. Only the token
        returned by a successful attempt is exposed; unused tokens expire. Retrying
        this provisioning step must never include the subsequent session write.
        """
        for attempt in range(1, TOKEN_PROVISIONING_ATTEMPTS + 1):
            token_config, voice = build_live_token_config(
                self._config,
                instruction,
                [self._CONCLUDE_VIVA_TOOL],
                datetime.datetime.now(tz=datetime.UTC),
                request.language,
            )
            try:
                token = await client.aio.auth_tokens.create(config=token_config)
                return token, token_config, voice
            except Exception as error:
                if (
                    not _transient_provisioning_error(error)
                    or attempt == TOKEN_PROVISIONING_ATTEMPTS
                ):
                    raise
                logger.warning(
                    "event=gemini_ephemeral_token_retry attempt=%d error_type=%s",
                    attempt,
                    type(error).__name__,
                )
                await asyncio.sleep(random.uniform(0.25, 0.75))
        raise AssertionError("Provisioning requires at least one attempt")

    async def create_ephemeral_token(self, viva_request: VivaStartRequest) -> dict:
        """
        Create a secure, short-lived ephemeral token allowing the
        client to connect to the Google Gemini Live API.

        This token:
        - Starts one new session; the same credential can resume that session.
        - Covers the configured duration and a bounded conclusion grace period.
        - Includes the system instruction and tool declarations.
        - Configures audio input/output and optional voice settings.

        Parameters
        ----------
        viva_request : VivaStartRequest
            Contains viva metadata required to personalize the system prompt.

        Returns
        -------
        dict
            A structured response containing:
            - token: str (ephemeral token ID)
            - voice_name: str (selected or default voice)
            - session_duration_minutes: int
            - model_name: str (Gemini model used)
            - API version, credential deadlines, and resumption capability

        Raises
        ------
        GeminiTokenCreationError
            Provider failures are sanitized; credentials and raw payloads are never logged.
        """
        started_at = time.perf_counter()
        config = self._config
        logger.info(
            "event=gemini_ephemeral_token_attempt model=%s api_version=%s token_uses=%d token_ttl_minutes=%d vad_profile=%s language=%s",
            config.model,
            config.api_version,
            config.token_uses,
            config.token_ttl_minutes,
            config.vad_profile.name,
            viva_request.language,
        )

        client = None
        try:
            # A new client is created per request to maintain async safety.
            client = genai.Client(
                api_key=self._api_key,
                http_options={
                    "api_version": config.api_version,
                    "timeout": TOKEN_REQUEST_TIMEOUT_MS,
                    # One retry owner prevents multiplicative attempts and raw SDK retry logs.
                    "retry_options": {"attempts": 1},
                },
            )

            system_instruction = self.generate_system_instruction(viva_request)
            async with asyncio.timeout(TOKEN_PROVISIONING_BUDGET_SECONDS):
                token, token_config, effective_voice = await self._provision_token(
                    client, system_instruction, viva_request
                )
            expires_at = token_config["expire_time"]
            new_session_expires_at = token_config["new_session_expire_time"]

            if not isinstance(token.name, str) or not token.name.strip():
                raise GeminiTokenCreationError("Gemini returned an empty credential")

            duration_ms = round((time.perf_counter() - started_at) * 1000)
            logger.info(
                "event=gemini_ephemeral_token_created duration_ms=%d model=%s api_version=%s token_uses=%d token_ttl_minutes=%d vad_profile=%s",
                duration_ms,
                config.model,
                config.api_version,
                config.token_uses,
                config.token_ttl_minutes,
                config.vad_profile.name,
            )

            return {
                "token": token.name,
                "voice_name": effective_voice,
                "session_duration_minutes": config.session_duration_minutes,
                "model_name": config.model,
                "vad_profile": config.vad_profile.name,
                "google_api_version": config.api_version,
                "token_expires_at": expires_at,
                "new_session_expires_at": new_session_expires_at,
                "session_resumption_enabled": config.session_resumption,
            }

        except Exception as e:
            logger.error(
                "event=gemini_ephemeral_token_failed error_type=%s duration_ms=%d model=%s api_version=%s vad_profile=%s",
                type(e).__name__,
                round((time.perf_counter() - started_at) * 1000),
                config.model,
                config.api_version,
                config.vad_profile.name,
            )
            failure = (
                GeminiTokenUnavailable
                if _transient_provisioning_error(e)
                else GeminiTokenCreationError
            )
            raise failure("Gemini ephemeral token creation failed") from None
        finally:
            if client is not None:
                try:
                    # Caller cancellation still reaches cleanup; a stalled close
                    # must not consume the runtime reserved for session storage.
                    async with asyncio.timeout(2):
                        await client.aio.aclose()
                except Exception:
                    logger.warning("event=gemini_client_cleanup_failed")
