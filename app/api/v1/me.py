"""The signed-in user's own profile and learning. Neither is ever logged."""

import datetime
import logging
from collections.abc import Awaitable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.api.deps import (
    CurrentUser,
    TokenUser,
    account_deleted_error,
    get_account_service,
    get_learner_memory,
    get_profile_service,
)
from app.core.auth.cognito_admin import UserDirectoryUnavailable
from app.db.account_fence import AccountClosed
from app.db.session_repository import RepositoryUnavailable
from app.interfaces.learner_memory import LearnerMemory
from app.schemas.learning import LearningResponse, chapter_progress
from app.schemas.profile import (
    ConsentRequest,
    MeResponse,
    ProfileChangeRequest,
    ProfileUpdateRequest,
)
from app.schemas.viva import CurriculumId
from app.services.account_service import AccountService
from app.services.profile_service import (
    AccountTypeChangeBlocked,
    ProfileOutOfDate,
    ProfileService,
)

logger = logging.getLogger(__name__)


def _never_cache(response: Response) -> None:
    """A profile is personal data: no browser or proxy may keep a copy."""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(_never_cache)])
limiter = Limiter(key_func=get_remote_address)
_RETRY_DELETE = "Your account could not be deleted just now. Please retry."
Service = Annotated[ProfileService, Depends(get_profile_service)]
Accounts = Annotated[AccountService, Depends(get_account_service)]
Memory = Annotated[LearnerMemory | None, Depends(get_learner_memory)]


async def _run[T](operation: Awaitable[T], event: str) -> T:
    """Translate failures without exposing storage details or profile data.

    Only an event name and the error type are logged: an error message could
    contain a student's name or address.
    """
    try:
        return await operation
    except AccountClosed:
        # Deleted while this request was running: its writes were refused.
        raise account_deleted_error() from None
    except (AccountTypeChangeBlocked, ProfileOutOfDate) as blocked:
        # The message is ours and says what to do; it contains no profile data.
        raise HTTPException(409, str(blocked)) from None
    except RepositoryUnavailable:
        logger.error("event=%s error_type=RepositoryUnavailable", event)
        raise HTTPException(
            503, "Profile storage is temporarily unavailable. Please retry."
        ) from None
    except Exception as error:
        logger.error("event=%s error_type=%s", event, type(error).__name__)
        raise HTTPException(500, "Something went wrong. Please try again.") from None


@router.get("", response_model=MeResponse)
async def get_me(service: Service, current_user: CurrentUser):
    """Who is signed in, and whether they still need to complete onboarding."""
    return await _run(service.get_me(current_user.user_id), "profile_read_failed")


@router.put("", response_model=MeResponse)
async def save_profile(
    request: ProfileUpdateRequest, service: Service, current_user: CurrentUser
):
    """Create the profile at onboarding, or replace it when the user edits it."""
    return await _run(
        service.save_profile(current_user.user_id, request), "profile_save_failed"
    )


@router.patch("", response_model=MeResponse)
async def change_profile(
    request: ProfileChangeRequest, service: Service, current_user: CurrentUser
):
    """Change only the details sent, whatever copy of the profile the app holds."""
    return await _run(
        service.change_profile(current_user.user_id, request), "profile_change_failed"
    )


@router.post("/consent", response_model=MeResponse)
async def accept_consent(
    request: ConsentRequest, service: Service, current_user: CurrentUser
):
    """Record the consent box ticked by an existing account, and nothing else."""
    return await _run(
        service.accept_consent(
            current_user.user_id, request.account_type, request.consent_version
        ),
        "consent_save_failed",
    )


@router.get("/learning", response_model=LearningResponse)
async def get_my_learning(
    current_user: CurrentUser,
    memory: Memory,
    subject_id: CurriculumId | None = None,
):
    """What the signed-in user has shown so far, chapter by chapter. Their own records only."""
    if memory is None:
        return LearningResponse(chapters=[])
    records = await _run(
        memory.overview(current_user.user_id, subject_id), "learning_read_failed"
    )
    chapters = [chapter_progress(record) for record in records]
    # A record whose sources were all deleted has no date; it goes last.
    oldest = datetime.datetime.min.replace(tzinfo=datetime.UTC)
    chapters.sort(key=lambda c: c.last_viva_at or oldest, reverse=True)
    return LearningResponse(chapters=chapters)


@router.delete("", status_code=204)
@limiter.limit("5/minute")
async def delete_me(
    request: Request, accounts: Accounts, current_user: TokenUser
) -> Response:
    """Delete the account and everything stored about it (Google Play's rule).

    Any valid token may call this, including one whose account is already
    marked deleted: a retry after a failure part-way must finish the job.
    Clients retry on 503 or 504 until they get 204; nothing is lost by stopping.
    """
    if not current_user.username:
        # Every Cognito access token carries it; without it the user cannot be named.
        logger.error("event=account_delete_failed error_type=MissingUsername")
        raise HTTPException(500, "Something went wrong. Please try again.")
    try:
        await accounts.delete_account(current_user.user_id, current_user.username)
    except RepositoryUnavailable:
        logger.error("event=account_delete_failed error_type=RepositoryUnavailable")
        raise HTTPException(503, _RETRY_DELETE) from None
    except UserDirectoryUnavailable as error:
        # The AWS error code says what went wrong and holds no personal data.
        logger.error(
            "event=account_delete_failed error_type=UserDirectoryUnavailable code=%s",
            error.code,
        )
        if error.retryable:
            raise HTTPException(503, _RETRY_DELETE) from None
        raise HTTPException(500, "Something went wrong. Please try again.") from None
    except Exception as error:
        logger.error("event=account_delete_failed error_type=%s", type(error).__name__)
        raise HTTPException(500, "Something went wrong. Please try again.") from None
    return Response(status_code=204)
