import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_learner_memory
from app.core.auth import get_current_user
from app.db.session_repository import RepositoryUnavailable
from app.domain.learning import (
    MAX_SOURCES,
    ChapterLearning,
    ChapterRef,
    ConceptLearning,
    EvidenceFinding,
    LearningEvidence,
    Observation,
    SourceRef,
    forget_source,
    merge_evidence,
)
from app.main import app

NOW = datetime.datetime(2026, 11, 21, 10, 30, tzinfo=datetime.UTC)
EARLIER = NOW - datetime.timedelta(days=3)
SESSION_ID = "session_" + "a1" * 16
URL = "/api/v1/me/learning"


def seen(at, stage="building", support="after_hint"):
    return Observation(
        source="viva", source_id=SESSION_ID, at=at, stage=stage, support=support
    )


def record(chapter_id="cells", at=NOW, sources=None, concepts=None):
    if sources is None:
        sources = [SourceRef(source="viva", source_id=SESSION_ID, at=at)]
    if concepts is None:
        concepts = {
            "c-diffusion": ConceptLearning(
                key="c-diffusion", name="Diffusion", history=[seen(EARLIER)]
            ),
            "c-osmosis": ConceptLearning(
                key="c-osmosis",
                name="Osmosis",
                history=[seen(EARLIER, "starting", "explained_to_them"), seen(at)],
            ),
        }
    return ChapterLearning(
        class_level=9,
        subject_id="science",
        subject_name="Science",
        chapter_id=chapter_id,
        chapter_name="Cells",
        updated_at=at,
        sources=sources,
        concepts=concepts,
        revision=4,
    )


@pytest.fixture
def overview():
    """A fake memory, signed in as `owner`."""
    overview = AsyncMock(return_value=[record()])
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner"
    )
    app.dependency_overrides[get_learner_memory] = lambda: SimpleNamespace(
        overview=overview
    )
    yield overview
    app.dependency_overrides.clear()


def test_learning_requires_authentication():
    assert TestClient(app).get(URL).status_code == 401


def test_a_student_sees_their_chapters_and_stages(overview):
    response = TestClient(app).get(URL)

    assert response.status_code == 200
    [chapter] = response.json()["chapters"]
    concepts = chapter.pop("concepts")
    assert chapter == {
        "class_level": 9,
        "subject_id": "science",
        "subject_name": "Science",
        "chapter_id": "cells",
        "chapter_name": "Cells",
        "viva_count": 1,
        "viva_count_is_capped": False,
        "last_viva_at": "2026-11-21T10:30:00Z",
    }
    assert [c["key"] for c in concepts] == ["c-osmosis", "c-diffusion"]
    assert concepts[0] == {
        "key": "c-osmosis",
        "name": "Osmosis",
        "stage": "building",
        "support": "after_hint",
        "last_seen_at": "2026-11-21T10:30:00Z",
        "history": [
            {
                "at": "2026-11-18T10:30:00Z",
                "stage": "starting",
                "support": "explained_to_them",
            },
            {
                "at": "2026-11-21T10:30:00Z",
                "stage": "building",
                "support": "after_hint",
            },
        ],
    }
    overview.assert_awaited_once_with("owner", None)
    assert response.headers["Cache-Control"] == "no-store"


def test_the_response_never_carries_a_session_id(overview):
    response = TestClient(app).get(URL)

    assert response.status_code == 200
    assert SESSION_ID not in response.text
    assert "source" not in response.text


def test_a_subject_filter_is_passed_through(overview):
    assert TestClient(app).get(URL, params={"subject_id": "science"}).status_code == 200
    overview.assert_awaited_once_with("owner", "science")


def test_a_user_id_in_the_request_is_ignored(overview):
    TestClient(app).get(URL, params={"user_id": "someone-else"})
    overview.assert_awaited_once_with("owner", None)


def test_an_invalid_subject_id_is_refused(overview):
    assert TestClient(app).get(URL, params={"subject_id": "Bad_Id"}).status_code == 422
    overview.assert_not_awaited()


def test_no_memory_table_gives_an_empty_list(overview):
    app.dependency_overrides[get_learner_memory] = lambda: None

    response = TestClient(app).get(URL)

    assert response.status_code == 200
    assert response.json() == {"chapters": []}


def test_a_storage_failure_is_a_503_with_no_private_text(overview, caplog):
    overview.side_effect = RepositoryUnavailable("could not read Osmosis")

    response = TestClient(app).get(URL)

    assert response.status_code == 503
    assert "Osmosis" not in response.text
    assert "Osmosis" not in caplog.text
    assert "event=learning_read_failed" in caplog.text


def test_thirty_sources_are_reported_as_capped(overview):
    sources = [
        SourceRef(source="viva", source_id=f"s{n}", at=NOW) for n in range(MAX_SOURCES)
    ]
    overview.return_value = [record(sources=sources)]

    [chapter] = TestClient(app).get(URL).json()["chapters"]

    assert chapter["viva_count"] == MAX_SOURCES
    assert chapter["viva_count_is_capped"] is True


def test_a_count_stays_capped_after_a_deletion_below_the_cap(overview):
    sources = [
        SourceRef(source="viva", source_id=f"s{n}", at=EARLIER)
        for n in range(MAX_SOURCES)
    ]
    newest = LearningEvidence(
        source="viva",
        source_id="newest",
        at=NOW,
        chapter=ChapterRef(subject_id="science", class_level=9, chapter_id="cells"),
        subject_name="Science",
        chapter_name="Cells",
        findings=[
            EvidenceFinding(
                concept_key="c-osmosis",
                name="Osmosis",
                stage="secure",
                support="independent",
            )
        ],
    )
    # 31 vivas, then the newest is deleted: 30 remain but only 29 are listed.
    trimmed = merge_evidence(record(sources=sources), newest, NOW)
    overview.return_value = [forget_source(trimmed, "viva", "newest")]

    [chapter] = TestClient(app).get(URL).json()["chapters"]

    assert chapter["viva_count"] == MAX_SOURCES - 1
    assert chapter["viva_count_is_capped"] is True


def test_chapters_come_most_recent_first(overview):
    overview.return_value = [
        record("older", EARLIER),
        # Deletions can empty the capped list of sources while concepts remain.
        record("undated", sources=[]),
        record("newer", NOW),
    ]

    chapters = TestClient(app).get(URL).json()["chapters"]

    assert [c["chapter_id"] for c in chapters] == ["newer", "older", "undated"]
    assert chapters[-1]["last_viva_at"] is None
