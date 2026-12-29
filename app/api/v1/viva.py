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
    get_viva_feedback_service,
    get_viva_service,
)
from app.curriculum.resolve import ScopeInvalid
from app.db.account_fence import AccountClosed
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
    VivaSessionDetailResponse,
    VivaStartRequest,
    VivaStartResponse,
)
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
SessionIdPath = Annotated[str, Path(pattern=SESSION_ID_PATTERN, max_length=53)]


class _WithholdLimitKey(logging.Filter):
    """Keep the limit key out of slowapi's "ratelimit ... exceeded" warning.

    slowapi logs the key it counted by. For the feedback route that is a user
    id, which must never be logged; the limit and the endpoint stay.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 3:
            limit, _key, endpoint = record.args
            record.args = (limit, "key withheld", endpoint)
        return True


limiter.logger.addFilter(_WithholdLimitKey())


def _user_or_address(request: Request) -> str:
    """Count per signed-in user, since a class shares one address.

    The id is the one `get_active_user` verified and left on the request. The
    token is never parsed here: an unverified claim must not choose the counter.
    """
    user_id = getattr(request.state, "user_id", None)
    return user_id or get_remote_address(request)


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
    except ScopeInvalid as invalid:
        # Our own sentence about the catalog; it contains no personal data.
        raise HTTPException(422, str(invalid)) from None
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
# A report is polled for until it is ready. 90 a minute leaves room for two
# clients on one account that each ask every 2 seconds.
@limiter.limit("90/minute", key_func=_user_or_address)
async def generate_feedback(
    request: Request,
    session_id: SessionIdPath,
    service: FeedbackService,
    current_user: CurrentUser,
):
    """Return the feedback, or start the worker that writes it from the transcript.

    Safe to repeat: "pending" means it is queued or being written, so ask again
    shortly; a 503 means the last run failed or could not be started, and asking
    again starts a new one.
    """
    return await _run(
        service.generate(session_id, current_user.user_id),
        "viva_feedback_failed",
        "Failed to write your feedback. Please try again.",
    )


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
