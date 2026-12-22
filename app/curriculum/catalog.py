"""Read the curriculum catalog shipped with the application.

The catalog is read-only reference data, so it lives in files inside the
deployment package and is cached per process: no table, no network call.
Files are read on first use, one subject at a time, to keep cold starts small.
All reads go through this module, so moving the data elsewhere later changes
only this file.
"""

import json
from functools import cache, lru_cache
from pathlib import Path

from app.curriculum.models import Manifest, Subject, SubjectSummary

_DATA_DIR = Path(__file__).parent / "data"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def manifest() -> Manifest:
    return Manifest.model_validate(_read(_DATA_DIR / "manifest.json"))


@cache
def class_index(class_level: int) -> tuple[SubjectSummary, ...]:
    """Every subject of a class, including unscoped ones; empty for an unknown class."""
    path = _DATA_DIR / f"class-{class_level:02d}" / "index.json"
    if not path.is_file():
        return ()
    return tuple(SubjectSummary.model_validate(s) for s in _read(path)["subjects"])


@cache
def _subject(class_level: int, subject_id: str) -> Subject:
    path = _DATA_DIR / f"class-{class_level:02d}" / f"{subject_id}.json"
    return Subject.model_validate(_read(path))


def subject(class_level: int, subject_id: str) -> Subject | None:
    """A subject the class index lists, or None.

    Subject IDs arrive in requests. Only an indexed ID is ever turned into a
    path or remembered, so a request can neither read another file in the
    folder nor grow the cache.
    """
    if not any(s.id == subject_id for s in class_index(class_level)):
        return None
    return _subject(class_level, subject_id)


def ready_subjects(class_level: int) -> list[SubjectSummary]:
    """The subjects of a class a viva can be held on."""
    return [s for s in class_index(class_level) if s.status == "ready"]


def ready_subject(class_level: int, subject_id: str) -> Subject | None:
    found = subject(class_level, subject_id)
    return found if found and found.status == "ready" else None
