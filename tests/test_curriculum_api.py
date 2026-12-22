from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.auth import get_current_user
from app.curriculum import catalog
from app.curriculum.models import Book, Chapter, Subject, Topic
from app.main import app

VERSION = catalog.manifest().catalog_version
CLASS_URL = "/api/v1/curriculum/classes/{}"


def subject_url(class_level, subject_id, version=VERSION):
    return f"/api/v1/curriculum/{version}/classes/{class_level}/subjects/{subject_id}"


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="student"
    )
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_a_subject_comes_with_its_chapters_and_topics(client):
    response = client.get(subject_url(11, "mathematics"))

    assert response.status_code == 200
    body = response.json()
    assert (body["id"], body["name"]) == ("mathematics", "Mathematics")
    assert body["chapters"][0] == {
        "id": "ch-01-sets",
        "name": "Sets",
        "topics": [
            {"id": "types-of-sets", "name": "Types of sets"},
            {"id": "set-operations", "name": "Set operations"},
            {"id": "venn-diagrams", "name": "Venn diagrams"},
        ],
    }


def test_a_versioned_subject_is_kept_by_the_browser_for_good(client):
    """The address carries the version, so its answer never changes."""
    response = client.get(subject_url(11, "mathematics"))
    assert response.headers["cache-control"] == "private, max-age=31536000, immutable"


def test_another_version_of_the_catalog_is_not_found(client):
    """After a release an app asks again with the version its profile brings."""
    response = client.get(subject_url(11, "mathematics", "sha256-older"))
    assert response.status_code == 404
    assert "cache-control" not in response.headers


def test_retired_entries_are_not_published(client, monkeypatch):
    subject = Subject(
        id="science",
        name="Science",
        status="ready",
        books=(
            Book(
                id="main",
                name="Science",
                chapters=(
                    Chapter(
                        id="ch-01-motion",
                        name="Motion",
                        number=1,
                        topics=(
                            Topic(id="speed", name="Speed"),
                            Topic(id="old", name="Old", status="retired"),
                        ),
                    ),
                    Chapter(id="ch-02-gone", name="Gone", number=2, status="retired"),
                ),
            ),
        ),
    )
    monkeypatch.setattr(catalog, "subject", lambda level, subject_id: subject)

    response = client.get(subject_url(9, "science"))

    chapters = response.json()["chapters"]
    assert [c["id"] for c in chapters] == ["ch-01-motion"]
    assert [t["id"] for t in chapters[0]["topics"]] == ["speed"]
    assert "status" not in response.text


@pytest.mark.parametrize("subject_id", ["no-such-subject", "sanskrit-core", "index"])
def test_unknown_and_unscoped_subjects_are_not_found(client, subject_id):
    assert client.get(subject_url(11, subject_id)).status_code == 404


def test_the_catalog_needs_a_signed_in_user():
    assert TestClient(app).get(subject_url(11, "mathematics")).status_code == 401
    assert TestClient(app).get(CLASS_URL.format(11)).status_code == 401


@pytest.mark.parametrize(
    "path",
    [subject_url(4, "mathematics"), subject_url(13, "x"), subject_url(11, "Bad_ID")],
)
def test_a_class_or_id_outside_the_catalog_shape_is_refused(client, path):
    assert client.get(path).status_code == 422


def test_a_teacher_can_list_the_subjects_of_a_class(client):
    response = client.get(CLASS_URL.format(11))

    assert response.status_code == 200
    body = response.json()
    assert body["catalog_version"] == VERSION
    subjects = {subject["id"]: subject for subject in body["subjects"]}
    assert subjects["physics"] == {
        "id": "physics",
        "name": "Physics",
        "streams": ["science"],
    }
    # A hidden subject is never offered.
    assert "sanskrit-core" not in subjects
