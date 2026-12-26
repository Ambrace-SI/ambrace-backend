"""The signed-in user's profile and whether they have finished onboarding."""

from app.curriculum import catalog
from app.db.group_repository import GroupRepository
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
    ProfileChangeRequest,
    ProfileResponse,
    ProfileUpdateRequest,
    SubjectOption,
)


class ProfileOutOfDate(Exception):
    """The app asked from a copy of the profile that no longer holds.

    The message is ours. The app fetches the profile and asks again.
    """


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

    async def accept_consent(
        self, user_id: str, account_type: AccountType, consent_version: str
    ) -> MeResponse:
        """Record the consent alone: the app's copy of the profile may be old."""
        existing = await self.repository.get(user_id)
        if existing is None or existing.account_type != account_type:
            raise ProfileOutOfDate(
                "Your account has changed. Please check it and try again."
            )
        return self._response(
            user_id,
            await self.repository.record_consent(
                user_id, account_type, consent_version
            ),
        )

    async def change_profile(
        self, user_id: str, request: ProfileChangeRequest
    ) -> MeResponse:
        """Change the details sent and nothing else.

        Groups copy only the name, type and class, so there is nothing to
        bring up to date in them.
        """
        changes = request.model_dump(exclude_unset=True)

        def apply(stored: UserProfile) -> UserProfile:
            # The same ID can exist in several classes, so a list picked for
            # an earlier class is caught by what the current one lacks.
            if request.subject_ids:
                offered = _curriculum(stored)
                known = {subject.id for subject in offered.subjects} if offered else ()
                if not set(request.subject_ids) <= set(known):
                    raise ProfileOutOfDate(
                        "Your class has changed. Check your subjects and try again."
                    )
            return stored.model_copy(update=changes)

        saved = await self.repository.change(user_id, apply)
        if saved is None:
            raise ProfileOutOfDate(
                "Your account has changed. Please check it and try again."
            )
        return self._response(user_id, saved)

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
        profile = UserProfile(
            **request.model_dump(
                exclude={"preferred_language", "subject_ids", "consent_version"}
            ),
            preferred_language=language,
            subject_ids=subject_ids,
        )
        saved = await self.repository.save(user_id, profile, request.consent_version)
        if existing is not None:
            await self._refresh_groups(user_id, saved)
        return self._response(user_id, saved)
