"""Where finished viva transcripts are kept, independent of the storage service.

Today: one DynamoDB item per transcript (app/db/transcript_repository.py).
Later, if transcripts grow or audio arrives: S3. Only the adapter changes.

Callers rely on these semantics, which both services can provide:
- `save` keeps the first transcript for a session. A second save for the same
  session is a no-op, so retries and duplicate deliveries are safe.
- `get` returns None when the session has no transcript.
- `delete` succeeds whether or not a transcript exists.
"""

from typing import Protocol

from app.evaluation.contracts import Transcript


class TranscriptStore(Protocol):
    async def save(self, user_id: str, session_id: str, transcript: Transcript) -> None:
        """Keep the transcript unless one is already saved for this session."""
        ...

    async def get(self, user_id: str, session_id: str) -> Transcript | None: ...

    async def delete(self, user_id: str, session_id: str) -> None: ...
