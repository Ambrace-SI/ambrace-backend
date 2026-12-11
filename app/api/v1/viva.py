"""Authenticated session endpoints; storage errors never expose AWS responses."""

import logging
from collections.abc import Awaitable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.api.deps import (
    CurrentUser,
    account_deleted_error,
    get_content_report_service,
    get_viva_feedback_service,
    get_viva_service,
)
from app.db.account_fence import AccountClosed
from app.db.content_report_repository import TooManyReports
from app.db.models import SESSION_ID_PATTERN
from app.db.session_repository import (
    RepositoryUnavailable,
    SessionConflict,
    SessionNotFound,
    SessionTooLarge,
)
from app.schemas.viva import (
    ConcludeVivaRequest,
    ConcludeVivaResponse,
    FeedbackResponse,
    HistoryResponse,
    RenameSessionRequest,
    ReportProblemRequest,
    ReportProblemResponse,
    VivaSessionDetailResponse,
    VivaStartRequest,
    VivaStartResponse,
)
from app.services.content_report_service import ContentReportService
from app.services.gemini_service import GeminiTokenUnavailable
from app.services.viva_feedback_service import (
    FeedbackFailed,
    FeedbackUnavailable,
    VivaFeedbackService,
)
from app.services.viva_service import VivaService

logger = logging.getLogger(__name__)
router = APIRouter()
limiter = Limiter(key_func=get_remote_address)
Service = Annotated[VivaService, Depends(get_viva_service)]
FeedbackService = Annotated[VivaFeedbackService, Depends(get_viva_feedback_service)]
ReportService = Annotated[ContentReportService, Depends(get_content_report_service)]
SessionIdPath = Annotated[str, Path(pattern=SESSION_ID_PATTERN, max_length=53)]


async def _run[T](operation: Awaitable[T], event: str, failure: str) -> T:
    """Translate domain errors consistently without logging tokens or session text.

    Missing and foreign sessions share 404. Conflicts require refreshing state;
    unavailable storage is retryable, but retries do not bypass write conditions.
    """
    try:
        return await operation
    except AccountClosed:
        # Deleted while this request was running: its writes were refused.
        raise account_deleted_error() from None
    except SessionNotFound:
        raise HTTPException(404, "Session not found") from None
    except SessionConflict:
        raise HTTPException(
            409, "Session changed or is no longer active. Refresh and retry."
        ) from None
    except FeedbackUnavailable:
        raise HTTPException(
            409, "This session has no transcript to write feedback from."
        ) from None
    except FeedbackFailed:
        raise HTTPException(
            503,
            "Your feedback could not be written this time. Please retry.",
            headers={"Retry-After": "2"},
        ) from None
    except TooManyReports:
        raise HTTPException(
            429, "We already have your reports for this viva. Thank you."
        ) from None
    except SessionTooLarge:
        raise HTTPException(413, "Session data exceeds the supported size.") from None
    except RepositoryUnavailable:
        logger.error("event=%s error_type=RepositoryUnavailable", event)
        raise HTTPException(
            503, "Session storage is temporarily unavailable. Please retry."
        ) from None
    except GeminiTokenUnavailable:
        logger.error("event=%s error_type=GeminiTokenUnavailable", event)
        raise HTTPException(
            503,
            "The live service is temporarily unavailable. Please try again.",
            headers={"Retry-After": "1"},
        ) from None
    except PermissionError:
        raise HTTPException(
            403, "You do not have permission to modify this session"
        ) from None
    except Exception as error:
        logger.error("event=%s error_type=%s", event, type(error).__name__)
        raise HTTPException(500, failure) from None


@router.post("/start", response_model=VivaStartResponse)
@limiter.limit("5/minute")
async def start_viva(
    request: Request,
    viva_request: VivaStartRequest,
    service: Service,
    current_user: CurrentUser,
):
    return await _run(
        service.start_new_viva_session(
            viva_request=viva_request, user_id=current_user.user_id
        ),
        "viva_start_failed",
        "Failed to start session. Please try again.",
    )


@router.post("/conclude-viva", response_model=ConcludeVivaResponse)
async def conclude_viva(
    request: ConcludeVivaRequest, service: Service, current_user: CurrentUser
):
    return await _run(
        service.conclude_viva_session(
            viva_session_id=request.viva_session_id,
            transcript=request.transcript,
            user_id=current_user.user_id,
        ),
        "viva_conclude_failed",
        "Failed to conclude session. Please try again.",
    )


@router.post("/{session_id}/feedback", response_model=FeedbackResponse)
@limiter.limit("10/minute")
async def generate_feedback(
    request: Request,
    session_id: SessionIdPath,
    service: FeedbackService,
    current_user: CurrentUser,
):
    """Write the feedback from the saved transcript, or return it if already written.

    Safe to repeat: "pending" means another request is writing it, so ask again
    shortly; a 503 means this attempt failed, and asking again retries.
    """
    return await _run(
        service.generate(session_id, current_user.user_id),
        "viva_feedback_failed",
        "Failed to write your feedback. Please try again.",
    )


@router.post(
    "/{session_id}/report-problem",
    response_model=ReportProblemResponse,
    status_code=201,
)
# One scope for every session: by default slowapi counts each URL apart.
@limiter.shared_limit("10/minute", scope="report-problem")
async def report_problem(
    request: Request,
    session_id: SessionIdPath,
    report: ReportProblemRequest,
    service: ReportService,
    current_user: CurrentUser,
):
    """Flag something Ambrace said in this viva or its report (AMBRACE-114).

    Only the student's own session can be reported; any other is a 404. Each
    session takes at most MAX_REPORTS_PER_SESSION, and all reports from one
    address share 10 a minute, across every session.
    """
    await _run(
        service.report(
            user_id=current_user.user_id,
            session_id=session_id,
            reason=report.reason,
            where=report.where,
            note=report.note,
            at_seconds=report.at_seconds,
        ),
        "viva_report_problem_failed",
        "Your report could not be sent. Please try again.",
    )
    return ReportProblemResponse()


@router.get("/history", response_model=HistoryResponse)
async def get_history(
    service: Service,
    current_user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[
        str | None, Query(pattern=SESSION_ID_PATTERN, max_length=53)
    ] = None,
):
    return await _run(
        service.get_user_history(current_user.user_id, limit, cursor),
        "viva_history_failed",
        "Failed to fetch history. Please try again.",
    )


@router.post("/{session_id}/abandon")
async def abandon_session(
    session_id: SessionIdPath, service: Service, current_user: CurrentUser
):
    return await _run(
        service.abandon_viva_session(session_id, current_user.user_id),
        "viva_abandon_failed",
        "Failed to end session. Please try again.",
    )


@router.get("/{session_id}", response_model=VivaSessionDetailResponse)
async def get_session_details(
    session_id: SessionIdPath, service: Service, current_user: CurrentUser
):
    return await _run(
        service.get_viva_session_details(session_id, current_user.user_id),
        "viva_details_failed",
        "Failed to fetch session details. Please try again.",
    )


@router.patch("/{session_id}/rename")
async def rename_session_endpoint(
    session_id: SessionIdPath,
    request: RenameSessionRequest,
    service: Service,
    current_user: CurrentUser,
):
    return await _run(
        service.rename_session(
            session_id=session_id,
            new_title=request.new_title,
            user_id=current_user.user_id,
        ),
        "viva_rename_failed",
        "Failed to rename session. Please try again.",
    )


@router.delete("/{session_id}")
async def delete_session_endpoint(
    session_id: SessionIdPath, service: Service, current_user: CurrentUser
):
    return await _run(
        service.delete_session(session_id=session_id, user_id=current_user.user_id),
        "viva_delete_failed",
        "Failed to delete session. Please try again.",
    )
