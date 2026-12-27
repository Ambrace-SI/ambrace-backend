"""The worker function: writes one viva's report, started by the API.

A plain Lambda handler in the same zip as the API, with no web address: only
the API's own role can start it (`LambdaReportStarter`). The event is what
`ReportStarter.start` was given: `{"user_id", "session_id", "lease"}`.

It never raises. Lambda retries an asynchronous invocation that fails, and a
retry could do nothing useful: the outcome is kept on the session, and a run
that died is started again by the student's page once its lease has run out.
Nothing personal is logged, and no ids.
"""

import asyncio
import datetime
import logging
from typing import Any

from app.api import deps
from app.core.config import settings
from app.evaluation import preload_model_library

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Imported in Lambda's init phase, not inside the first report: the import
# takes seconds and would otherwise run before the lease is claimed.
preload_model_library(settings.EVALUATION_MODEL)


def _start_message(event: Any) -> tuple[str, str, datetime.datetime] | None:
    """The user id, session id and lease of a well-formed event, else None."""
    if not isinstance(event, dict):
        return None
    user_id = event.get("user_id")
    session_id = event.get("session_id")
    raw_lease = event.get("lease")
    if not (isinstance(user_id, str) and user_id):
        return None
    if not (isinstance(session_id, str) and session_id):
        return None
    if not isinstance(raw_lease, str):
        return None
    try:
        lease = datetime.datetime.fromisoformat(raw_lease)
    except ValueError:
        return None
    if lease.tzinfo is None:
        # Stored leases carry a timezone; this one could never match.
        return None
    return user_id, session_id, lease


async def _write(user_id: str, session_id: str, lease: datetime.datetime) -> None:
    service = await deps.build_feedback_service(None)
    await service.write(session_id, user_id, lease)


def handler(event: dict, context: object) -> None:
    message = _start_message(event)
    if message is None:
        logger.error("event=report_worker_bad_event")
        return
    try:
        asyncio.run(_write(*message))
    except Exception as error:
        logger.error("event=report_worker_failed error_type=%s", type(error).__name__)
