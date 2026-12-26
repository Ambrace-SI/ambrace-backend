"""What is remembered about a student between vivas, independent of storage.

Today: one DynamoDB item per student and chapter
(app/db/learning_repository.py).

Callers rely on these semantics:
- `record`, `chapter` and `overview` do nothing, and return None or [], when
  `enabled` is false. `forget` and `forget_user` always run, so switching
  memory off never keeps anything from being erased.
- `record` replaces what is held for that source, so recording the same
  evidence again is safe.
- `forget` succeeds whether or not anything is stored.
"""

from typing import Protocol

from app.domain.learning import ChapterLearning, ChapterRef, LearningEvidence, Source

# How long a request waits for memory before carrying on without it.
MEMORY_READ_TIMEOUT_SECONDS = 1
MEMORY_WRITE_TIMEOUT_SECONDS = 3


class LearnerMemory(Protocol):
    enabled: bool

    async def record(self, user_id: str, evidence: LearningEvidence) -> None:
        """Keep what this viva or chat showed, replacing what it said before."""
        ...

    async def forget(
        self, user_id: str, source: Source, source_id: str, chapter: ChapterRef
    ) -> None:
        """Remove everything that source contributed to the chapter."""
        ...

    async def forget_user(self, user_id: str) -> int:
        """Remove everything about the student; returns how many records."""
        ...

    async def chapter(
        self, user_id: str, chapter: ChapterRef
    ) -> ChapterLearning | None: ...

    async def overview(
        self, user_id: str, subject_id: str | None = None
    ) -> list[ChapterLearning]:
        """Every remembered chapter, or one subject's."""
        ...
