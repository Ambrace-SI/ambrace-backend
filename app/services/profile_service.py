"""The signed-in user's profile and whether they have finished onboarding."""

import datetime

from app.curriculum import catalog
from app.db.group_repository import GroupRepository
from app.db.models import utc_now
from app.db.profile_repository import (
    AccountType,
    ProfileRepository,
    UserProfile,
    is_educator,
)
from app.domain.viva_language import DEFAULT_VIVA_LANGUAGE
from app.schemas.profile import (
    CurriculumForMe,
    MeResponse,
    ProfileResponse,
    ProfileUpdateRequest,
    SubjectOption,
)


class AccountTypeChangeBlocked(Exception):
    """Switching sides now would break a group: the message says what to do first.

    A stored parent can always become a teacher (same side). Moving between
    student and teacher is allowed only when nothing depends on the current
    side: a student must have left their groups, and a teacher must have
    deleted theirs. Otherwise a teacher would sit in a class list, or a
    student would own one.
    """


def _curriculum(profile: UserProfile | None) -> CurriculumForMe | None:
    """The subjects of a student's class, read from the catalog in memory."""
    if profile is None or profile.class_level is None:
        return None
    return CurriculumForMe(
        catalog_version=catalog.manifest().catalog_version,
        subjects=[
            SubjectOption.model_validate(subject)
            for subject in catalog.ready_subjects(profile.class_level)
        ],
    )


def _consent(
    existing: UserProfile | None, request: ProfileUpdateRequest
) -> tuple[str | None, datetime.datetime | None]:
    """The consent to store: which wording, and when it was first agreed to.

    A save without one (any later edit) keeps the saved consent. Students and
    teachers agree to different sentences, so switching sides clears it and
    the app asks again.
    """
    if existing and existing.account_type == request.account_type:
        saved = existing.consent_version, existing.consent_at
    else:
        saved = None, None
    if request.consent_version in (None, saved[0]):
        return saved
    return request.consent_version, utc_now()


class ProfileService:
    def __init__(self, repository: ProfileRepository, groups: GroupRepository):
        self.repository = repository
        self.groups = groups

    @staticmethod
    def _response(user_id: str, profile: UserProfile | None) -> MeResponse:
        # A profile can only be saved with every required field present, so
        # having one is exactly what "onboarding complete" means.
        return MeResponse(
            user_id=user_id,
            onboarding_complete=profile is not None,
            profile=ProfileResponse.model_validate(profile) if profile else None,
            curriculum=_curriculum(profile),
        )

    async def get_me(self, user_id: str) -> MeResponse:
        return self._response(user_id, await self.repository.get(user_id))

    async def _check_switch(
        self, user_id: str, current: AccountType, wanted: AccountType
    ) -> None:
        if is_educator(current) == is_educator(wanted):
            return
        if is_educator(current):
            # Only groups that still exist: an interrupted delete may have
            # left an OWNS# entry behind, and it must not block the switch.
            owned = await self.groups.list_owned_group_ids(user_id)
            if await self.groups.get_groups(owned):
                raise AccountTypeChangeBlocked(
                    "Delete your groups before switching to a student account."
                )
        elif await self.groups.list_memberships(user_id):
            raise AccountTypeChangeBlocked(
                "Leave your groups before switching to a teacher account."
            )

    async def _refresh_groups(self, user_id: str, profile: UserProfile) -> None:
        """Groups keep a copy of names for their lists; bring the copies up to date."""
        if is_educator(profile.account_type):
            for group_id in await self.groups.list_owned_group_ids(user_id):
                await self.groups.update_owner_details(
                    group_id, user_id, profile.name, profile.account_type
                )
            return
        for membership in await self.groups.list_memberships(user_id):
            await self.groups.update_member_details(
                membership.group_id, user_id, profile.name, profile.class_level
            )

    async def save_profile(
        self, user_id: str, request: ProfileUpdateRequest
    ) -> MeResponse:
        existing = await self.repository.get(user_id)
        if existing is not None and existing.account_type != request.account_type:
            await self._check_switch(
                user_id, existing.account_type, request.account_type
            )
        # A save that leaves the language out keeps the saved one.
        language = request.preferred_language or (
            existing.preferred_language if existing else DEFAULT_VIVA_LANGUAGE
        )
        # Likewise the subjects, unless the class changed: subject IDs belong
        # to a class, so a list picked for another class means nothing now.
        subject_ids = request.subject_ids
        if subject_ids is None:
            same_class = existing and existing.class_level == request.class_level
            subject_ids = existing.subject_ids if existing and same_class else []
        consent_version, consent_at = _consent(existing, request)
        profile = UserProfile(
            **request.model_dump(
                exclude={"preferred_language", "subject_ids", "consent_version"}
            ),
            preferred_language=language,
            subject_ids=subject_ids,
            consent_version=consent_version,
            consent_at=consent_at,
        )
        saved = await self.repository.save(user_id, profile)
        if existing is not None:
            await self._refresh_groups(user_id, saved)
        return self._response(user_id, saved)
