"""
This module configures all FastAPI dependency injection bindings
for the application.

It centralizes construction of service instances such as the LLM client
and VivaService, ensuring a clean and testable architecture.

Key Design Principles:
----------------------
1. **Dependency Injection (DI)**
   Services are provided through FastAPI's `Depends()` mechanism,
   which makes route handlers simple, testable, and free of manual wiring.

2. **Singleton LLM Service**
   The LLM provider (GeminiService) is expensive to initialize and
   should not be created per request.
   We use `@lru_cache` to build a process-wide singleton.

3. **Composable Services**
   Higher-level services (e.g., VivaService) receive dependencies
   via constructor injection, aligning with clean architecture
   and promoting loose coupling.
"""

import datetime
import logging
import os
from functools import lru_cache
from typing import Annotated, Any

import boto3
from botocore.config import Config
from fastapi import Depends, HTTPException, Request, status

from app.core.auth import AuthenticatedUser, get_current_user
from app.core.auth.cognito_admin import get_user_directory
from app.core.config import settings
from app.db.account_repository import AccountRepository
from app.db.assignment_repository import AssignmentRepository
from app.db.database import get_repository, init_db
from app.db.group_repository import GroupRepository
from app.db.insight_repository import InsightRepository
from app.db.learning_repository import LearningRepository
from app.db.profile_repository import ProfileRepository
from app.db.transcript_repository import TranscriptRepository
from app.evaluation import build_evaluator, preload_model_library
from app.evaluation.ports import VivaEvaluator
from app.google_sign_in.id_token import GoogleIdTokenVerifier
from app.interfaces.insight_generator import ClassInsightGenerator
from app.interfaces.llm_client import LLMClient
from app.interfaces.report_starter import ReportStarter
from app.services.account_service import AccountService
from app.services.assignment_service import (
    AssignmentResultRecorder,
    AssignmentService,
)
from app.services.class_insight_service import ClassInsightService
from app.services.gemini_service import GeminiService
from app.services.google_sign_in_service import GoogleSignInService
from app.services.group_service import GroupService
from app.services.insights.registry import build_generator
from app.services.learner_memory_service import LearnerMemoryService
from app.services.profile_service import ProfileService
from app.services.report_starters import (
    InProcessReportStarter,
    LambdaReportStarter,
    NoReportStarter,
)
from app.services.viva_feedback_service import VivaFeedbackService
from app.services.viva_service import VivaService

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------
# Signed-in user
# ----------------------------------------------------------------------
TokenUser = Annotated[AuthenticatedUser, Depends(get_current_user)]
"""A valid access token, whether or not its account still exists."""


async def get_account_repository(user: TokenUser) -> AccountRepository:
    """Depends on the token so that a request without one is refused first."""
    await init_db()
    sessions = get_repository()
    return AccountRepository(sessions.client, sessions.table_name)


def account_deleted_error() -> HTTPException:
    """The answer to a token whose account was deleted, wherever it is noticed."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "error": "unauthorized",
            "message": "This account has been deleted.",
            "code": "ACCOUNT_DELETED",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_active_user(
    request: Request,
    user: TokenUser,
    accounts: Annotated[AccountRepository, Depends(get_account_repository)],
) -> AuthenticatedUser:
    """Refuse a token whose account was deleted.

    Access tokens are verified offline, so one issued before the account was
    deleted stays valid until it expires (up to an hour). A profile check would
    not do: a new user has no profile until onboarding. A request that got
    past this just before the deletion is stopped at its writes instead
    (AccountClosed, app/db/account_fence.py).

    The verified user id is left on `request.state` so that a rate limit can
    count per signed-in user without reading the token itself.
    """
    if await accounts.is_deleted(user.user_id):
        raise account_deleted_error()
    request.state.user_id = user.user_id
    return user


CurrentUser = Annotated[AuthenticatedUser, Depends(get_active_user)]
"""The signed-in user of an account that still exists. Use this in routes."""


# ----------------------------------------------------------------------
# LLM Service Provider
# ----------------------------------------------------------------------
@lru_cache
def get_llm_service() -> LLMClient:
    """
    Construct and return a cached singleton instance of the LLM service.

    FastAPI evaluates dependency providers once per process by using `lru_cache`,
    ensuring:
    - Only one instance of GeminiService is created.
    - Efficient use of resources (e.g., network clients, auth config).
    - Thread-safe reuse across requests.

    Returns:
        LLMClient: A GeminiService instance implementing the LLMClient interface.
    """
    return GeminiService()


# ----------------------------------------------------------------------
# Learner Memory Provider
# ----------------------------------------------------------------------
async def get_learner_memory() -> LearnerMemoryService | None:
    """None when no memory table is configured: there is nothing to keep."""
    if not settings.MEMORY_TABLE_NAME:
        return None
    await init_db()
    sessions = get_repository()
    return LearnerMemoryService(
        LearningRepository(
            sessions.client, settings.MEMORY_TABLE_NAME, sessions.table_name
        ),
        enabled=settings.LEARNER_MEMORY_ENABLED,
    )


# ----------------------------------------------------------------------
# Viva Service Provider
# ----------------------------------------------------------------------
async def get_viva_service(
    current_user: CurrentUser,
    llm_service: Annotated[LLMClient, Depends(get_llm_service)],
) -> VivaService:
    """
    Wire the lifecycle service after authentication has succeeded.

    CurrentUser is deliberately a dependency even though its value is not used
    here: unauthenticated requests must return 401 before database initialization.
    SDK initialization runs off the event loop; requests reuse the cached client.
    """
    await init_db()
    sessions = get_repository()
    return VivaService(
        llm_client=llm_service,
        repository=sessions,
        # The board comes from the student's profile.
        profiles=ProfileRepository(sessions.client, sessions.table_name),
        transcripts=TranscriptRepository(sessions.client, sessions.table_name),
        memory=await get_learner_memory(),
    )


# ----------------------------------------------------------------------
# Viva Feedback Providers
# ----------------------------------------------------------------------
def get_evaluator() -> VivaEvaluator:
    """Chosen by EVALUATION_MODEL, built with each feedback service, never cached.

    Not a FastAPI dependency: tests replace it by monkeypatching this name.

    Model clients hold async HTTP connections bound to the event loop that
    created them; a cached one fails with RuntimeError on any other loop.
    Building one costs milliseconds next to a model call of seconds.
    """
    return build_evaluator(
        settings.EVALUATION_MODEL,
        google_api_key=settings.GOOGLE_API_KEY,
        anthropic_api_key=settings.ANTHROPIC_API_KEY,
    )


@lru_cache(maxsize=1)
def _lambda_client() -> Any:
    """Built once per process; an invoke that is not accepted fails fast."""
    return boto3.client(
        "lambda",
        region_name=settings.AWS_REGION,
        config=Config(retries={"max_attempts": 2}, connect_timeout=2, read_timeout=5),
    )


async def _write_in_process(
    session_id: str, user_id: str, lease: datetime.datetime
) -> None:
    service = await build_feedback_service(None)
    await service.write(session_id, user_id, lease)


@lru_cache(maxsize=1)
def _in_process_starter() -> InProcessReportStarter:
    """One per process: it holds its running tasks."""
    return InProcessReportStarter(_write_in_process)


def get_report_starter() -> ReportStarter:
    """How a report's writer is started: the worker function when deployed.

    On Lambda without a worker nothing can write a report, so it refuses. Never
    in-process there: Lambda freezes the function once the response is sent.
    """
    function_name = settings.REPORT_WORKER_FUNCTION.strip()
    if function_name:
        return LambdaReportStarter(function_name, _lambda_client())
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return NoReportStarter()
    # Local development: this process is also the writer, so it loads the
    # model's library, as the worker function does at start-up.
    preload_model_library(settings.EVALUATION_MODEL)
    return _in_process_starter()


def _writer_evaluator() -> VivaEvaluator | None:
    """The writer's evaluator, or None when the model setting cannot build one.

    None, not an error: the writer then claims the report and records a failed
    run, which the student sees as "try again". Raising here would leave the
    report queued, and every later call would start the worker again.
    """
    try:
        return get_evaluator()
    except Exception as error:
        # Never the message: it can quote a setting.
        logger.error("event=evaluator_unavailable error_type=%s", type(error).__name__)
        return None


async def build_feedback_service(starter: ReportStarter | None) -> VivaFeedbackService:
    """The feedback service, for the API (with a starter) and the worker (without).

    Only the worker evaluates, so only it gets an evaluator: a request that
    reports a state or starts the worker builds no model client.
    """
    await init_db()
    sessions = get_repository()
    # A viva started from an assignment hands its feedback to whoever set it.
    results = AssignmentResultRecorder(
        AssignmentRepository(sessions.client, sessions.table_name)
    )
    transcripts = TranscriptRepository(sessions.client, sessions.table_name)
    return VivaFeedbackService(
        sessions,
        transcripts,
        _writer_evaluator() if starter is None else None,
        results,
        memory=await get_learner_memory(),
        starter=starter,
        # The worker has no request to check the account for it.
        accounts=AccountRepository(sessions.client, sessions.table_name),
    )


async def get_viva_feedback_service(
    current_user: CurrentUser,
    starter: Annotated[ReportStarter, Depends(get_report_starter)],
) -> VivaFeedbackService:
    """CurrentUser is a dependency so that a request without one is refused first."""
    return await build_feedback_service(starter)


# ----------------------------------------------------------------------
# Profile Service Provider
# ----------------------------------------------------------------------
async def get_profile_service(current_user: CurrentUser) -> ProfileService:
    """
    Wire the profile service after authentication has succeeded.

    As with the viva service, CurrentUser is a dependency so that an
    unauthenticated request returns 401 before any database work. Profiles live
    in the sessions table, so the same cached DynamoDB client is reused.
    """
    await init_db()
    sessions = get_repository()
    return ProfileService(
        ProfileRepository(sessions.client, sessions.table_name),
        GroupRepository(sessions.client, sessions.table_name),
    )


# ----------------------------------------------------------------------
# Account Deletion Provider
# ----------------------------------------------------------------------
async def get_account_service(current_user: TokenUser) -> AccountService:
    """Takes any valid token, not CurrentUser: a retry after a partial failure
    comes from an account already marked deleted, and must finish the job."""
    await init_db()
    sessions = get_repository()
    groups = GroupRepository(sessions.client, sessions.table_name)
    profiles = ProfileRepository(sessions.client, sessions.table_name)
    return AccountService(
        accounts=AccountRepository(sessions.client, sessions.table_name),
        groups=groups,
        group_service=GroupService(groups, profiles),
        assignments=AssignmentRepository(sessions.client, sessions.table_name),
        directory=get_user_directory(),
        memory=await get_learner_memory(),
    )


# ----------------------------------------------------------------------
# Group Service Provider
# ----------------------------------------------------------------------
async def get_group_service(current_user: CurrentUser) -> GroupService:
    """Groups share the sessions table and its cached client, like profiles."""
    await init_db()
    sessions = get_repository()
    return GroupService(
        GroupRepository(sessions.client, sessions.table_name),
        ProfileRepository(sessions.client, sessions.table_name),
    )


# ----------------------------------------------------------------------
# Assignment Service Provider
# ----------------------------------------------------------------------
async def get_assignment_service(
    current_user: CurrentUser,
    llm_service: Annotated[LLMClient, Depends(get_llm_service)],
) -> AssignmentService:
    """Set vivas need groups, profiles and the viva lifecycle to start one."""
    viva = await get_viva_service(current_user, llm_service)
    sessions = viva.repository
    return AssignmentService(
        GroupRepository(sessions.client, sessions.table_name),
        AssignmentRepository(sessions.client, sessions.table_name),
        ProfileRepository(sessions.client, sessions.table_name),
        viva,
    )


# ----------------------------------------------------------------------
# Class Insight Providers
# ----------------------------------------------------------------------
@lru_cache
def get_insight_generator() -> ClassInsightGenerator:
    """Chosen by CLASS_INSIGHT_PROVIDER; generators hold no per-request state."""
    return build_generator(settings)


async def get_class_insight_service(
    current_user: CurrentUser,
    generator: Annotated[ClassInsightGenerator, Depends(get_insight_generator)],
) -> ClassInsightService:
    await init_db()
    sessions = get_repository()
    return ClassInsightService(
        GroupRepository(sessions.client, sessions.table_name),
        AssignmentRepository(sessions.client, sessions.table_name),
        InsightRepository(sessions.client, sessions.table_name),
        generator,
    )


# ----------------------------------------------------------------------
# Native Google sign-in (Android app)
# ----------------------------------------------------------------------
@lru_cache(maxsize=1)
def get_google_sign_in_service() -> GoogleSignInService | None:
    """None until the Google client ids and the user pool are configured."""
    if not (
        settings.COGNITO_USER_POOL_ID
        and settings.GOOGLE_OAUTH_WEB_CLIENT_ID
        and settings.google_android_client_ids
    ):
        return None
    return GoogleSignInService(
        GoogleIdTokenVerifier(
            settings.GOOGLE_OAUTH_WEB_CLIENT_ID, settings.google_android_client_ids
        ),
        get_user_directory(),
    )
