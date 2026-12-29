"""How the API hands a viva's report to whatever writes it.

The API takes a short lease on the session and calls `start`; the writer must
then call `VivaFeedbackService.write` with the same three values. On Lambda that
is another function started without waiting for it; in local development and
tests it runs in this process.

The message is two ids and the lease, never the transcript.
"""

import datetime
from typing import Protocol


class ReportStartFailed(Exception):
    """The writer could not be started; nothing is running for this lease."""


class ReportStarter(Protocol):
    async def start(
        self, user_id: str, session_id: str, lease: datetime.datetime
    ) -> None:
        """Ask for the report to be written. Raises if that could not be asked."""
        ...
