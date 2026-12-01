"""Shared test doubles."""

from app.evaluation.contracts import Transcript


class InMemoryTranscriptStore:
    """A `TranscriptStore` with the same semantics as the real one: first save wins."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], Transcript] = {}

    async def save(self, user_id: str, session_id: str, transcript: Transcript) -> None:
        self.items.setdefault((user_id, session_id), transcript)

    async def get(self, user_id: str, session_id: str) -> Transcript | None:
        return self.items.get((user_id, session_id))

    async def delete(self, user_id: str, session_id: str) -> None:
        self.items.pop((user_id, session_id), None)
