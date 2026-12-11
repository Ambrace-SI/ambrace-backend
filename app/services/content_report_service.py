"""A student reports something Ambrace said (AMBRACE-114).

Google Play asks apps that generate content with AI to let people flag it
without leaving the app, and to use what they flag to improve moderation.
Ambrace's examiner speaks to children, so a report must reach a person:

1. It is kept beside the viva it is about (app/db/content_report_repository.py),
   so the reviewer reads the session and its transcript, not a copy.
2. One log line names the session and the reason, never the note or the
   student. A CloudWatch metric filter counts these lines and an alarm emails
   the team (infra/app/content_reports.tf).
"""

import logging
import re

from app.db.content_report_repository import (
    MAX_REPORTS_PER_SESSION,
    ContentReport,
    ContentReportRepository,
    Reason,
    TooManyReports,
    Where,
)
from app.db.models import utc_now

logger = logging.getLogger(__name__)

# Control characters other than a line break: they only hide or garble text.
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


def clean_note(note: str | None) -> str | None:
    """The note as the student meant it, or None when there is nothing in it."""
    if note is None:
        return None
    cleaned = _CONTROL.sub("", note).strip()
    return cleaned or None


class ContentReportService:
    def __init__(self, reports: ContentReportRepository):
        self.reports = reports

    async def report(
        self,
        user_id: str,
        session_id: str,
        reason: Reason,
        where: Where,
        note: str | None = None,
        at_seconds: int | None = None,
    ) -> None:
        if (
            await self.reports.count_for_session(user_id, session_id)
            >= MAX_REPORTS_PER_SESSION
        ):
            raise TooManyReports
        await self.reports.save(
            ContentReport(
                user_id=user_id,
                session_id=session_id,
                reason=reason,
                where=where,
                created_at=utc_now(),
                note=clean_note(note),
                at_seconds=at_seconds,
            )
        )
        # Read by the metric filter in infra/app/content_reports.tf: keep the
        # event name. The session id finds the report; nothing here is personal.
        logger.info(
            "event=ai_content_reported reason=%s where=%s session_id=%s",
            reason,
            where,
            session_id,
        )
