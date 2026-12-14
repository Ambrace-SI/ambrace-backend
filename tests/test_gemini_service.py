import asyncio
import datetime
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from google.genai import types

from app.api.deps import get_viva_service
from app.core.auth import get_current_user
from app.main import app
from app.schemas.viva import VivaStartRequest
from app.services import gemini_service
from app.services.gemini_service import (
    GEMINI_LIVE_CONFIG,
    GeminiService,
    GeminiTokenCreationError,
)


def request(**overrides):
    values = {
        "student_name": "Private Student",
        "topic": "Private Topic",
        "class_level": "12",
    }
    values.update(overrides)
    return VivaStartRequest(**values)


def test_conversation_policy_handles_help_and_listening_cues_without_restarting_questions():
    """Keep voice repair rules in the token-owned prompt sent for every student."""
    instruction = " ".join(
        GeminiService().generate_system_instruction(request()).split()
    )
    assert "without waiting for a repeated request" in instruction
    assert 'Short acknowledgments such as "mhm" or "okay"' in instruction
    assert "do not repeat or replace the pending question" in instruction
    assert "resume only the unfinished explanation" in instruction


def test_token_uses_current_live_contract_and_requested_voice(monkeypatch, caplog):
    token = SimpleNamespace(name="ephemeral-secret-token")
    create = AsyncMock(return_value=token)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            auth_tokens=SimpleNamespace(create=create), aclose=AsyncMock()
        )
    )
    client_args = {}

    def fake_client(**kwargs):
        client_args.update(kwargs)
        return client

    monkeypatch.setattr(gemini_service.genai, "Client", fake_client)
    caplog.set_level(logging.INFO, logger=gemini_service.__name__)

    response = asyncio.run(
        GeminiService().create_ephemeral_token(request(voice_name="Aoede"))
    )

    config = create.await_args.kwargs["config"]
    live = config["live_connect_constraints"]["config"]
    assert config["live_connect_constraints"]["model"] == "gemini-4-live"
    assert client_args["http_options"]["api_version"] == "v1beta"
    assert "http_options" not in config
    assert config["uses"] == 1
    remaining = config["expire_time"] - datetime.datetime.now(datetime.UTC)
    assert (
        datetime.timedelta(minutes=7, seconds=55)
        < remaining
        <= datetime.timedelta(minutes=8)
    )
    assert live["response_modalities"] == ["AUDIO"]
    assert "session_resumption" not in live
    assert live["input_audio_transcription"] == {}
    assert live["output_audio_transcription"] == {}
    assert "realtimeInputConfig" in config["lock_additional_fields"]
    assert "sessionResumption" not in config["lock_additional_fields"]
    realtime = live["realtime_input_config"]
    assert isinstance(realtime, types.RealtimeInputConfig)
    detection = realtime.automatic_activity_detection
    assert detection is not None
    assert detection.disabled is False
    assert (
        detection.start_of_speech_sensitivity
        == types.StartSensitivity.START_SENSITIVITY_LOW
    )
    assert (
        detection.end_of_speech_sensitivity == types.EndSensitivity.END_SENSITIVITY_LOW
    )
    assert detection.prefix_padding_ms == 40
    assert detection.silence_duration_ms == 700
    assert (
        realtime.activity_handling
        == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    )
    assert realtime.turn_coverage is None
    assert (
        types.CreateAuthTokenConfig.model_validate(config).live_connect_constraints
        is not None
    )
    assert live["tools"][0]["function_declarations"][0]["name"] == "conclude_viva"
    assert live["tools"][0]["function_declarations"][0]["behavior"] == "BLOCKING"
    assert (
        live["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"]
        == "en-in-tutor-3"
    )
    assert live["speech_config"]["language_code"] == "en-IN"
    # The backend owns the voice: a client's requested voice is ignored.
    assert response["voice_name"] == "en-in-tutor-3"
    assert response["token"] == "ephemeral-secret-token"
    assert response["model_name"] == GEMINI_LIVE_CONFIG.model
    assert response["vad_profile"] == GEMINI_LIVE_CONFIG.vad_profile.name
    assert set(response) == {
        "token",
        "voice_name",
        "session_duration_minutes",
        "model_name",
        "vad_profile",
        "google_api_version",
        "token_expires_at",
        "new_session_expires_at",
        "session_resumption_enabled",
    }
    assert "event=gemini_ephemeral_token_attempt" in caplog.text
    assert "event=gemini_ephemeral_token_created" in caplog.text
    assert "vad_profile=balanced-v2" in caplog.text
    assert "duration_ms=" in caplog.text
    for private_value in (
        "test_google_api_key",
        "ephemeral-secret-token",
        "Private Student",
        "Private Topic",
        "**Student Name:**",
        "mongodb://localhost:27017",
    ):
        assert private_value not in caplog.text


def test_default_voice_and_failure_logs_only_safe_metadata(monkeypatch, caplog):
    failure = RuntimeError("test_google_api_key ephemeral-secret prompt content")
    create = AsyncMock(side_effect=failure)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            auth_tokens=SimpleNamespace(create=create), aclose=AsyncMock()
        )
    )
    monkeypatch.setattr(gemini_service.genai, "Client", lambda **_: client)
    caplog.set_level(logging.INFO, logger=gemini_service.__name__)

    assert (
        GeminiService().generate_system_instruction(request()).find("Private Topic")
        >= 0
    )
    assert '"language": "en"' in GeminiService().generate_system_instruction(request())
    with pytest.raises(GeminiTokenCreationError) as raised:
        asyncio.run(GeminiService().create_ephemeral_token(request()))

    assert raised.value.__cause__ is None
    assert "event=gemini_ephemeral_token_failed" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert "duration_ms=" in caplog.text
    for private_value in (
        "test_google_api_key",
        "ephemeral-secret",
        "Private Student",
        "Private Topic",
        "prompt content",
        "**Student Name:**",
    ):
        assert private_value not in caplog.text

    success_create = AsyncMock(return_value=SimpleNamespace(name="another-token"))
    client.aio.auth_tokens.create = success_create
    response = asyncio.run(
        GeminiService().create_ephemeral_token(request(voice_name=None))
    )
    live = success_create.await_args.kwargs["config"]["live_connect_constraints"][
        "config"
    ]
    assert (
        live["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"]
        == "en-in-tutor-3"
    )
    assert response["voice_name"] == "en-in-tutor-3"


def test_pinned_sdk_serializes_effective_vad_token_setup(monkeypatch):
    """Exercise the real SDK converter without making a paid or network API call."""
    client = gemini_service.genai.Client(
        api_key="test_google_api_key", http_options={"api_version": "v1beta"}
    )
    send = AsyncMock(return_value=SimpleNamespace(body=b'{"name":"auth_tokens/test"}'))
    monkeypatch.setattr(client._api_client, "async_request", send)
    monkeypatch.setattr(gemini_service.genai, "Client", lambda **_: client)

    response = asyncio.run(GeminiService().create_ephemeral_token(request()))
    assert response["token"] == "auth_tokens/test"

    payload = json.loads(json.dumps(send.await_args.args[2]))
    assert "realtimeInputConfig" in payload["fieldMask"]
    assert "sessionResumption" not in payload["fieldMask"]
    assert "newSessionExpireTime" in payload
    setup = payload["bidiGenerateContentSetup"]
    assert setup["model"] == "models/gemini-4-live"
    assert payload["uses"] == 1
    assert "expireTime" in payload
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert setup["inputAudioTranscription"] == {}
    assert setup["outputAudioTranscription"] == {}
    assert "sessionResumption" not in setup
    voice = setup["generationConfig"]["speechConfig"]["voice_config"]
    assert voice["prebuilt_voice_config"]["voice_name"] == "en-in-tutor-3"
    assert setup["generationConfig"]["speechConfig"]["language_code"] == "en-IN"
    assert setup["tools"][0]["functionDeclarations"][0]["behavior"] == "BLOCKING"
    # A signal only: the report is written later from the transcript, so the
    # live model sends no report fields and no score.
    conclude = setup["tools"][0]["functionDeclarations"][0]
    assert conclude["name"] == "conclude_viva"
    assert "parameters" not in conclude
    detection = setup["realtimeInputConfig"]["automatic_activity_detection"]
    assert detection == {
        "disabled": False,
        "start_of_speech_sensitivity": "START_SENSITIVITY_LOW",
        "end_of_speech_sensitivity": "END_SENSITIVITY_LOW",
        "prefix_padding_ms": 40,
        "silence_duration_ms": 700,
    }
    assert (
        setup["realtimeInputConfig"]["activity_handling"]
        == "START_OF_ACTIVITY_INTERRUPTS"
    )


def test_start_response_exposes_only_safe_vad_profile_metadata(monkeypatch):
    from app.services.viva_service import VivaService

    class FakeLlmClient:
        async def create_ephemeral_token(self, _request):
            return {
                "token": "auth_tokens/test-secret",
                "voice_name": "Kore",
                "model_name": GEMINI_LIVE_CONFIG.model,
                "session_duration_minutes": 5,
                "vad_profile": GEMINI_LIVE_CONFIG.vad_profile.name,
            }

    async def service_dependency():
        return VivaService(
            llm_client=FakeLlmClient(),
            repository=SimpleNamespace(create_session=AsyncMock()),
        )

    async def user_dependency():
        return SimpleNamespace(user_id="user_test_safe")

    app.dependency_overrides[get_viva_service] = service_dependency
    app.dependency_overrides[get_current_user] = user_dependency
    try:
        response = TestClient(app).post(
            "/api/v1/viva/start",
            json={
                "student_name": "Private Student",
                "topic": "Private Topic",
                "class_level": "12",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["vad_profile"] == "balanced-v2"
    assert body["google_model"] == GEMINI_LIVE_CONFIG.model
    assert body["ephemeral_token"] == "auth_tokens/test-secret"
    assert "realtime_input_config" not in body
    assert "system_instruction" not in body


def test_start_endpoint_never_logs_upstream_exception_content(monkeypatch, caplog):
    from app.services import gemini_service as gemini_module

    upstream_failure = RuntimeError(
        "test_google_api_key auth_tokens/example-secret system prompt content"
    )

    create = AsyncMock(side_effect=upstream_failure)
    client = SimpleNamespace(
        aio=SimpleNamespace(
            auth_tokens=SimpleNamespace(create=create), aclose=AsyncMock()
        )
    )
    monkeypatch.setattr(gemini_module.genai, "Client", lambda **_: client)

    async def service_dependency():
        from app.services.viva_service import VivaService

        return VivaService(
            llm_client=GeminiService(),
            repository=SimpleNamespace(create_session=AsyncMock()),
        )

    async def user_dependency():
        return SimpleNamespace(user_id="user_test_safe")

    app.dependency_overrides[get_viva_service] = service_dependency
    app.dependency_overrides[get_current_user] = user_dependency
    caplog.set_level(logging.INFO)
    try:
        response = TestClient(app).post(
            "/api/v1/viva/start",
            json={
                "student_name": "Private Student",
                "topic": "Private Topic",
                "class_level": "12",
            },
        )
    finally:
        app.dependency_overrides.clear()

    create.assert_awaited_once()
    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to start session. Please try again."}
    for private_value in (
        "test_google_api_key",
        "auth_tokens/example-secret",
        "system prompt content",
        "Private Student",
        "Private Topic",
        "Traceback",
    ):
        assert private_value not in caplog.text
    assert "event=viva_start_failed" in caplog.text


def test_start_endpoint_handles_domain_token_error_without_logging_details(
    monkeypatch, caplog
):
    failure = GeminiTokenCreationError(
        "test_google_api_key auth_tokens/example-secret private prompt data"
    )

    class FailingVivaService:
        async def start_new_viva_session(self, viva_request, user_id):
            raise failure

    async def service_dependency():
        return FailingVivaService()

    async def user_dependency():
        return SimpleNamespace(user_id="user_test_safe")

    app.dependency_overrides[get_viva_service] = service_dependency
    app.dependency_overrides[get_current_user] = user_dependency
    caplog.set_level(logging.INFO)
    try:
        response = TestClient(app).post(
            "/api/v1/viva/start",
            json={
                "student_name": "Private Student",
                "topic": "Private Topic",
                "class_level": "12",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to start session. Please try again."}
    assert "event=viva_start_failed" in caplog.text
    assert "error_type=GeminiTokenCreationError" in caplog.text
    for private_value in (
        "test_google_api_key",
        "auth_tokens/example-secret",
        "private prompt data",
        "Private Student",
        "Private Topic",
        "Traceback",
    ):
        assert private_value not in caplog.text


@pytest.mark.parametrize(
    ("language", "voice", "locale"),
    [
        ("en", "en-in-tutor-3", "en-IN"),
        ("hinglish", "en-in-tutor-3", "en-IN"),
        ("hi", "hi-in-tutor-9", "hi-IN"),
    ],
)
def test_the_token_locks_the_voice_and_locale_of_the_chosen_language(
    monkeypatch, language, voice, locale
):
    client = gemini_service.genai.Client(
        api_key="test_google_api_key", http_options={"api_version": "v1beta"}
    )
    send = AsyncMock(return_value=SimpleNamespace(body=b'{"name":"auth_tokens/test"}'))
    monkeypatch.setattr(client._api_client, "async_request", send)
    monkeypatch.setattr(gemini_service.genai, "Client", lambda **_: client)

    response = asyncio.run(
        GeminiService().create_ephemeral_token(
            request(language=language, voice_name="Kore")
        )
    )

    payload = json.loads(json.dumps(send.await_args.args[2]))
    speech = payload["bidiGenerateContentSetup"]["generationConfig"]["speechConfig"]
    assert speech["voice_config"]["prebuilt_voice_config"]["voice_name"] == voice
    assert speech["language_code"] == locale
    # A browser holding the token cannot swap the voice or locale.
    assert "generationConfig" in payload["fieldMask"]
    assert response["voice_name"] == voice
