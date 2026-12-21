from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.auth import get_current_user
from app.curriculum import catalog
from app.curriculum.models import Book, Chapter, Subject, Topic
from app.main import app

URL = "/api/v1/curriculum/classes/{}/subjects/{}"


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="student"
    )
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_a_subject_comes_with_its_books_chapters_topics_and_version(client):
    response = client.get(URL.format(11, "mathematics"))

    assert response.status_code == 200
    body = response.json()
    assert body["catalog_version"] == catalog.manifest().catalog_version
    assert body["class_level"] == 11
    subject = body["subject"]
    assert (subject["id"], subject["name"]) == ("mathematics", "Mathematics")
    chapter = subject["books"][0]["chapters"][0]
    assert chapter == {
        "id": "ch-01-sets",
        "name": "Sets",
        "number": 1,
        "kind": "concept",
        "author": None,
        "topics": [
            {
                "id": "types-of-sets",
                "name": "Types of sets",
                "tracks": ["ncert"],
                "difficulty": None,
            },
            {
                "id": "set-operations",
                "name": "Set operations",
                "tracks": ["ncert"],
                "difficulty": None,
            },
            {
                "id": "venn-diagrams",
                "name": "Venn diagrams",
                "tracks": ["ncert"],
                "difficulty": None,
            },
        ],
    }


def test_notes_and_retired_entries_are_not_published(client, monkeypatch):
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
                            Topic(id="speed", name="Speed", notes="Our own note"),
                            Topic(id="old", name="Old", status="retired"),
                        ),
                    ),
                    Chapter(id="ch-02-gone", name="Gone", number=2, status="retired"),
                ),
            ),
        ),
    )
    monkeypatch.setattr(catalog, "subject", lambda level, subject_id: subject)

    response = client.get(URL.format(9, "science"))

    chapters = response.json()["subject"]["books"][0]["chapters"]
    assert [c["id"] for c in chapters] == ["ch-01-motion"]
    assert [t["id"] for t in chapters[0]["topics"]] == ["speed"]
    assert "Our own note" not in response.text
    assert "status" not in response.text


@pytest.mark.parametrize("subject_id", ["no-such-subject", "sanskrit-core", "index"])
def test_unknown_and_unscoped_subjects_are_not_found(client, subject_id):
    assert client.get(URL.format(11, subject_id)).status_code == 404


def test_an_app_holding_the_current_version_downloads_nothing(client):
    first = client.get(URL.format(11, "mathematics"))
    etag = first.headers["etag"]
    assert etag == f'"{catalog.manifest().catalog_version}"'
    # Revalidate every time: the URL does not carry the version, so a cached
    # body must never outlive a content release.
    assert first.headers["cache-control"] == "private, no-cache"

    again = client.get(URL.format(11, "mathematics"), headers={"If-None-Match": etag})

    assert again.status_code == 304
    assert again.content == b""


def test_a_matching_version_does_not_hide_an_unknown_subject(client):
    etag = f'"{catalog.manifest().catalog_version}"'
    response = client.get(
        URL.format(11, "no-such-subject"), headers={"If-None-Match": etag}
    )
    assert response.status_code == 404


def test_the_catalog_needs_a_signed_in_user():
    assert TestClient(app).get(URL.format(11, "mathematics")).status_code == 401


@pytest.mark.parametrize(
    "path",
    [URL.format(4, "mathematics"), URL.format(13, "x"), URL.format(11, "Bad_ID")],
)
def test_a_class_or_id_outside_the_catalog_shape_is_refused(client, path):
    assert client.get(path).status_code == 422


def test_a_teacher_can_list_the_subjects_of_a_class(client):
    response = client.get("/api/v1/curriculum/classes/11")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-cache"
    body = response.json()
    assert body["catalog_version"] == catalog.manifest().catalog_version
    subjects = {subject["id"]: subject for subject in body["subjects"]}
    assert subjects["physics"] == {
        "id": "physics",
        "name": "Physics",
        "streams": ["science"],
    }
    # A hidden subject is never offered.
    assert "sanskrit-core" not in subjects


def test_a_class_list_already_held_is_not_downloaded_again(client):
    etag = client.get("/api/v1/curriculum/classes/11").headers["etag"]

    again = client.get("/api/v1/curriculum/classes/11", headers={"If-None-Match": etag})

    assert again.status_code == 304
    assert again.content == b""


def test_a_version_held_is_recognised_however_the_header_is_written(client):
    """A proxy that compresses a response marks its ETag weak, and a client may
    list several."""
    url = "/api/v1/curriculum/classes/11"
    etag = client.get(url).headers["etag"]

    for held in (f"W/{etag}", f'"older", {etag}', "*"):
        for path in (url, URL.format(11, "mathematics")):
            again = client.get(path, headers={"If-None-Match": held})
            assert again.status_code == 304, (held, path)
    assert client.get(url, headers={"If-None-Match": '"older"'}).status_code == 200


def test_the_class_list_needs_a_signed_in_user():
    assert TestClient(app).get("/api/v1/curriculum/classes/11").status_code in (
        401,
        403,
    )
