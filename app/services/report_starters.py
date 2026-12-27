"""The ways the API starts a report's writer (see app/interfaces/report_starter.py).

- `LambdaReportStarter`: deployed. Starts the worker function without waiting.
- `InProcessReportStarter`: local development. Runs the writer as a task in this
  process. Never on Lambda, which freezes the function once the response is sent.
- `NoReportStarter`: on Lambda with no worker configured. Refuses, so the call
  answers 503 instead of leaving a report that nothing writes.
"""

import asyncio
import datetime
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from app.interfaces.report_starter import ReportStartFailed

logger = logging.getLogger(__name__)

# What Lambda answers when it has accepted an asynchronous invocation.
_ACCEPTED = 202


class LambdaReportStarter:
    def __init__(self, function_name: str, client: Any) -> None:
        self.function_name = function_name
        self.client = client

    async def start(
        self, user_id: str, session_id: str, lease: datetime.datetime
    ) -> None:
        # Two ids and the lease; never the transcript.
        payload = json.dumps(
            {"user_id": user_id, "session_id": session_id, "lease": lease.isoformat()}
        ).encode()
        try:
            response = await asyncio.to_thread(
                self.client.invoke,
                FunctionName=self.function_name,
                InvocationType="Event",
                Payload=payload,
            )
        except (BotoCoreError, ClientError) as error:
            # Never the message: only the kind of error is kept.
            raise ReportStartFailed(type(error).__name__) from None
        if response.get("StatusCode") != _ACCEPTED:
            raise ReportStartFailed("not accepted")


class InProcessReportStarter:
    """Runs `write(session_id, user_id, lease)` in this process, without waiting."""

    def __init__(
        self, write: Callable[[str, str, datetime.datetime], Awaitable[None]]
    ) -> None:
        self._write = write
        # The event loop keeps only a weak reference to a task.
        self.tasks: set[asyncio.Task[None]] = set()

    async def start(
        self, user_id: str, session_id: str, lease: datetime.datetime
    ) -> None:
        task = asyncio.create_task(self._run(session_id, user_id, lease))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _run(
        self, session_id: str, user_id: str, lease: datetime.datetime
    ) -> None:
        try:
            await self._write(session_id, user_id, lease)
        except Exception as error:
            # Nothing awaits this task; the lease runs out and a new run starts.
            logger.error(
                "event=report_in_process_write_failed error_type=%s",
                type(error).__name__,
            )


class NoReportStarter:
    async def start(
        self, user_id: str, session_id: str, lease: datetime.datetime
    ) -> None:
        raise ReportStartFailed("no report worker is configured")
