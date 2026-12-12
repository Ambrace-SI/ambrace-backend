"""Sign-in help for the Android app. Public: the caller is not signed in yet.

Nothing here issues an Ambrace token. See app/services/google_sign_in_service.py.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.api.deps import get_google_sign_in_service
from app.core.auth.cognito_admin import UserDirectoryUnavailable
from app.services.google_sign_in_service import (
    GoogleSignInNotPossible,
    GoogleSignInService,
)

logger = logging.getLogger(__name__)

router = APIRouter()
limiter = Limiter(key_func=get_remote_address)


class GoogleSignInRequest(BaseModel):
    id_token: str = Field(min_length=1, max_length=4096)


class GoogleSignInResponse(BaseModel):
    # The Cognito user to sign in as with the same Google token.
    username: str


@router.post("/google", response_model=GoogleSignInResponse)
@limiter.limit("10/minute")
async def google_sign_in(
    request: Request,
    response: Response,
    body: GoogleSignInRequest,
    service: Annotated[GoogleSignInService | None, Depends(get_google_sign_in_service)],
):
    """Which Cognito user a Google account signs in as (creating or linking
    one if needed). The app then proves the same Google token to Cognito."""
    response.headers["Cache-Control"] = "no-store"
    if service is None:
        raise HTTPException(404, "Google sign-in in the app is not available.")
    try:
        username = await service.username_for(body.id_token)
    except GoogleSignInNotPossible:
        raise HTTPException(
            409,
            "Google sign-in isn't available for this account. "
            "Use your email and password instead.",
        ) from None
    except UserDirectoryUnavailable as error:
        # `code` is an error code, never personal data.
        logger.error("event=google_sign_in_failed error_code=%s", error.code)
        raise HTTPException(
            503, "Sign-in is temporarily unavailable. Please retry."
        ) from None
    if username is None:
        raise HTTPException(401, "That Google sign-in could not be verified.")
    return GoogleSignInResponse(username=username)
