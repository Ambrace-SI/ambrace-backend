"""Request and response shapes for the signed-in user's profile (/api/v1/me)."""

import datetime
import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.db.profile_repository import (
    MAX_CLASS_LEVEL,
    MIN_CLASS_LEVEL,
    AccountType,
    Board,
)
from app.domain.viva_language import VivaLanguage
from app.schemas.text import reject_control_characters
from app.schemas.viva import CurriculumId

# The consent wordings the apps show, by month. When the wording changes in a
# way people must agree to again, add a version here before the apps send it.
ConsentVersion = Literal["2026-12"]

_SEPARATORS = re.compile(r"[ ().-]")
_INDIAN_MOBILE = re.compile(r"0?([6-9][0-9]{9})")
_INTERNATIONAL = re.compile(r"\+[1-9][0-9]{7,14}")


def to_e164(typed: str) -> str:
    """A mobile number in E.164 (+919876543210), the form WhatsApp expects.

    India is the default: a bare ten-digit mobile is Indian. Any other country
    is written with its + code and only checked for E.164's shape.
    """
    number = _SEPARATORS.sub("", typed)
    if number.startswith("+91") or not number.startswith("+"):
        if indian := _INDIAN_MOBILE.fullmatch(number.removeprefix("+91")):
            return f"+91{indian[1]}"
    elif _INTERNATIONAL.fullmatch(number):
        return number
    # Never repeat the number: error messages can end up in logs.
    raise ValueError("enter a valid mobile number")


def _unique(subject_ids: list[str]) -> list[str]:
    if len(set(subject_ids)) != len(subject_ids):
        raise ValueError("subject_ids must be unique")
    return subject_ids


PhoneNumber = Annotated[str, Field(strict=True, max_length=32), AfterValidator(to_e164)]
SubjectIds = Annotated[
    list[CurriculumId], Field(max_length=12), AfterValidator(_unique)
]


class ProfileUpdateRequest(BaseModel):
    """Everything onboarding collects. Sending it again replaces the profile.

    Everyone needs a name and a mobile (WhatsApp) number. A student also needs
    a class: it is what a viva needs. A teacher does not; their classes
    belong to their groups. The
    board and the school can be added later, so nobody is blocked.

    The user id is NOT part of this request: it comes from the verified token.
    Unknown fields are rejected so a client cannot set server-owned values.
    """

    model_config = ConfigDict(extra="forbid")

    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    phone_number: PhoneNumber
    # Defaults to student so clients written before educators existed keep working.
    # Parent is not offered: it is reserved for a future role with its own
    # permissions. Stored parent profiles still load (see AccountType).
    account_type: Literal["student", "teacher"] = "student"
    class_level: int | None = Field(
        default=None, ge=MIN_CLASS_LEVEL, le=MAX_CLASS_LEVEL, strict=True
    )
    board: Board | None = None
    school_name: Annotated[str, StringConstraints(max_length=150)] | None = None
    school_address: Annotated[str, StringConstraints(max_length=300)] | None = None
    # Left out (or null) keeps the saved language, so an older app that does
    # not send it cannot reset it.
    preferred_language: VivaLanguage | None = None
    # A display filter, so only its shape is checked: the apps ignore IDs the
    # catalog lacks. Left out (or null) keeps the saved list, like the language.
    subject_ids: SubjectIds | None = None
    # Sent when the consent box is ticked: the wording that was on screen. The
    # server records the time. Optional so that older apps keep working.
    consent_version: ConsentVersion | None = None

    @field_validator("name", "school_name", mode="after")
    @classmethod
    def single_line_text(cls, value: str | None) -> str | None:
        return None if value is None else reject_control_characters(value)

    @field_validator("school_address", mode="after")
    @classmethod
    def multi_line_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return reject_control_characters(value, allow_newline=True)

    @model_validator(mode="after")
    def fits_account_type(self) -> Self:
        if self.account_type == "student" and self.class_level is None:
            raise ValueError("class_level is required for a student")
        if self.account_type != "student" and self.class_level is not None:
            raise ValueError("class_level applies only to a student")
        if self.account_type != "student" and self.subject_ids:
            raise ValueError("subject_ids applies only to a student")
        return self

    @field_validator("school_name", "school_address", mode="after")
    @classmethod
    def blank_means_absent(cls, value: str | None) -> str | None:
        """An empty optional box in a form is the same as leaving it out."""
        if value is None:
            return None
        return value.strip() or None


class ProfileChangeRequest(BaseModel):
    """Only the details to change. Whatever is left out stays as it is stored.

    The app's copy of a profile may be older than the stored one, so it sends
    what the person just chose and nothing else. A detail belongs here when it
    can change on its own; the class and the account type bring others with
    them, so they are saved with the whole profile (ProfileUpdateRequest).
    """

    model_config = ConfigDict(extra="forbid")

    phone_number: PhoneNumber | None = None
    preferred_language: VivaLanguage | None = None
    subject_ids: SubjectIds | None = None
    # The class whose subjects were on screen. Not a change: the subjects are
    # refused if the student's class is another one by now. Classes share
    # subject IDs (11 and 12 share all of them), so the list cannot tell.
    expected_class_level: int | None = Field(
        default=None, ge=MIN_CLASS_LEVEL, le=MAX_CLASS_LEVEL, strict=True
    )

    @model_validator(mode="after")
    def changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one detail to change")
        if (self.subject_ids is None) != (self.expected_class_level is None):
            raise ValueError("subject_ids and expected_class_level go together")
        # None of these can be removed, and null must not look like a change.
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("a detail cannot be null: leave it out to keep it")
        return self


class ConsentRequest(BaseModel):
    """The consent box ticked by someone who already has a profile."""

    model_config = ConfigDict(extra="forbid")

    # Whose sentence was on screen: students and teachers agree to different ones.
    account_type: Literal["student", "teacher"]
    consent_version: ConsentVersion


class ProfileResponse(BaseModel):
    """The profile as the API publishes it.

    Deliberately separate from the stored model: a field added to storage later
    (a role, an internal note) is not published until it is added here.
    """

    model_config = ConfigDict(from_attributes=True)

    name: str
    # None only for a profile saved before phone numbers were required.
    phone_number: str | None
    account_type: AccountType
    class_level: int | None
    board: Board | None
    school_name: str | None
    school_address: str | None
    preferred_language: VivaLanguage
    subject_ids: list[str]
    # Both None until the person has ticked the consent box.
    consent_version: str | None
    consent_at: datetime.datetime | None
    created_at: datetime.datetime
    updated_at: datetime.datetime


class SubjectOption(BaseModel):
    """A subject a student of this class can be examined on."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    streams: list[str]


class CurriculumForMe(BaseModel):
    """What the apps need to offer subjects without another request.

    catalog_version tells an app whether the chapters and topics it has
    stored on the device are still current.
    """

    catalog_version: str
    subjects: list[SubjectOption]


class MeResponse(BaseModel):
    """The signed-in user and their profile, if onboarding has been completed."""

    user_id: str
    onboarding_complete: bool
    profile: ProfileResponse | None
    # Only for a student, whose class decides the subjects.
    curriculum: CurriculumForMe | None = None
