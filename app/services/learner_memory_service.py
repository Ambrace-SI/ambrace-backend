"""The LearnerMemory the API uses: read, merge in code, write if unchanged."""

from app.db.learning_repository import LearningConflict, LearningRepository
from app.db.models import utc_now
from app.db.session_repository import RepositoryUnavailable
from app.domain.learning import (
    ChapterLearning,
    ChapterRef,
    LearningEvidence,
    Source,
    forget_source,
    merge_evidence,
)

# Writers of one record are one student's own vivas, so collisions are rare.
MERGE_ATTEMPTS = 3


class LearnerMemoryService:
    def __init__(self, repository: LearningRepository, *, enabled: bool) -> None:
        self.repository = repository
        self.enabled = enabled

    async def record(self, user_id: str, evidence: LearningEvidence) -> None:
        if not self.enabled:
            return
        for _ in range(MERGE_ATTEMPTS):
            record = await self.repository.get(
                user_id, evidence.chapter, consistent=True
            )
            merged = merge_evidence(record, evidence, utc_now())
            if record is not None and merged == record.model_copy(
                update={"updated_at": merged.updated_at}
            ):
                return
            try:
                await self.repository.save(
                    user_id, merged, session_id=evidence.source_id
                )
                return
            except LearningConflict:
                continue
        raise RepositoryUnavailable("Memory storage is busy")

    async def forget(
        self, user_id: str, source: Source, source_id: str, chapter: ChapterRef
    ) -> None:
        for _ in range(MERGE_ATTEMPTS):
            record = await self.repository.get(user_id, chapter, consistent=True)
            if record is None:
                return
            remaining = forget_source(record, source, source_id)
            if remaining == record:
                return
            try:
                if remaining is None:
                    await self.repository.delete(user_id, record)
                else:
                    await self.repository.save(user_id, remaining, session_id=None)
                return
            except LearningConflict:
                continue
        raise RepositoryUnavailable("Memory storage is busy")

    async def forget_user(self, user_id: str) -> int:
        return await self.repository.delete_user(user_id)

    async def chapter(
        self, user_id: str, chapter: ChapterRef
    ) -> ChapterLearning | None:
        if not self.enabled:
            return None
        return await self.repository.get(user_id, chapter, consistent=False)

    async def overview(
        self, user_id: str, subject_id: str | None = None
    ) -> list[ChapterLearning]:
        if not self.enabled:
            return []
        return await self.repository.list_for_user(user_id, subject_id)
