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


class InlineStarter:
    """A `ReportStarter` that writes the report before `start` returns.

    For tests that drive the route over HTTP: a background task under
    `TestClient` is cancelled when the request's event loop closes. Set
    `service` to the feedback service it starts for.
    """

    service = None

    async def start(self, user_id, session_id, lease) -> None:
        await self.service.write(session_id, user_id, lease)


def with_inline_writer(build):
    """The feedback service `build(starter=...)` makes, writing reports inline."""
    starter = InlineStarter()
    starter.service = build(starter=starter)
    return starter.service
