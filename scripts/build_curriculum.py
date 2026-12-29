"""Build the backend's curriculum catalog from one source catalog JSON.

Usage: uv run python scripts/build_curriculum.py <source.json> [research-dir]
       uv run python scripts/build_curriculum.py --class <level> <research-dir>

The source is the flat catalog (classes -> subjects -> chapters -> topics).
The output is one file per subject under app/curriculum/data, an index per
class, a manifest carrying the content hash, and ids.lock. IDs are permanent:
history, set vivas and class results refer to them, so the lock only grows and
tests fail when a locked ID stops resolving.

With a research folder, the subjects it covers get their real syllabus topics
and classes 11 and 12 get their streams (see curriculum_research.py).

`--class` lays the research over one class of the catalog that is already
shipped and leaves every other class as it is, so it needs no source catalog.
"""

import hashlib
import json
import sys
from pathlib import Path

import curriculum_research

DATA_DIR = Path(__file__).resolve().parents[1] / "app" / "curriculum" / "data"
# The live examiner speaks English, Hindi and Hinglish only.
UNSPEAKABLE_PREFIXES = ("sanskrit", "urdu")


def _dump(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _subject(source: dict) -> dict:
    chapters = [
        {
            "id": chapter["id"],
            "name": chapter["name"],
            "number": number,
            "topics": [
                {
                    "id": topic["id"],
                    "name": topic["name"],
                    "difficulty": topic.get("difficultyLevel"),
                }
                for topic in chapter["topics"]
            ],
        }
        for number, chapter in enumerate(source["chapters"], start=1)
    ]
    hidden = not chapters or source["id"].startswith(UNSPEAKABLE_PREFIXES)
    return {
        "id": source["id"],
        "name": source["name"],
        "streams": [],
        "status": "unscoped" if hidden else "ready",
        "books": [{"id": "main", "name": source["name"], "chapters": chapters}],
    }


def _lock_lines(folder: str, subject: dict) -> list[str]:
    lines = [f"{folder}/{subject['id']}"]
    for book in subject["books"]:
        for chapter in book["chapters"]:
            lines.append(f"{lines[0]}/{chapter['id']}")
            lines.extend(
                f"{lines[0]}/{chapter['id']}/{t['id']}" for t in chapter["topics"]
            )
    return lines


def build(source_path: Path, research_dir: Path | None = None) -> None:
    catalog = json.loads(source_path.read_text(encoding="utf-8"))
    lock_path = DATA_DIR / "ids.lock"
    locked = (
        set(lock_path.read_text(encoding="utf-8").split())
        if lock_path.exists()
        else set()
    )
    digest = hashlib.sha256()
    streams = curriculum_research.streams(research_dir) if research_dir else {}
    levels = []
    for grade in sorted(catalog["classes"], key=lambda g: g["classLevel"]):
        level = grade["classLevel"]
        folder = f"class-{level:02d}"
        levels.append(level)
        index = []
        for source in grade["subjects"]:
            subject = _subject(source)
            if research_dir:
                if level >= 11:
                    subject["streams"] = streams.get(subject["id"], [])
                for line in curriculum_research.overlay(level, subject, research_dir):
                    print(f"left out: {line}")
            _dump(DATA_DIR / folder / f"{subject['id']}.json", subject)
            index.append({k: subject[k] for k in ("id", "name", "streams", "status")})
            locked.update(_lock_lines(f"{level:02d}", subject))
            digest.update(
                json.dumps(subject, sort_keys=True, ensure_ascii=True).encode()
            )
        _dump(DATA_DIR / folder / "index.json", {"subjects": index})
    _dump(
        DATA_DIR / "manifest.json",
        {
            "catalog_id": "ncert-cbse",
            "catalog_version": f"sha256-{digest.hexdigest()}",
            "class_levels": levels,
        },
    )
    lock_path.write_text(
        "\n".join(sorted(locked)) + "\n", encoding="utf-8", newline="\n"
    )


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def build_class(level: int, research_dir: Path) -> None:
    folder = f"class-{level:02d}"
    subjects = [
        _read(DATA_DIR / folder / f"{entry['id']}.json")
        for entry in _read(DATA_DIR / folder / "index.json")["subjects"]
    ]
    known = {subject["id"] for subject in subjects}
    for subject_id, name in curriculum_research.NEW_SUBJECTS.get(level, {}).items():
        if subject_id not in known:
            research = curriculum_research.FOLDERS[level, subject_id]
            subjects.append(
                curriculum_research.new_subject(
                    subject_id, name, research_dir, research
                )
            )

    lock_path = DATA_DIR / "ids.lock"
    locked = set(lock_path.read_text(encoding="utf-8").split())
    for subject in subjects:
        curriculum_research.revise_chapters(level, subject)
        for line in curriculum_research.overlay(level, subject, research_dir):
            print(f"left out: {line}")
        _dump(DATA_DIR / folder / f"{subject['id']}.json", subject)
        locked.update(_lock_lines(f"{level:02d}", subject))
    index = [{k: s[k] for k in ("id", "name", "streams", "status")} for s in subjects]
    _dump(DATA_DIR / folder / "index.json", {"subjects": index})
    lock_path.write_text(
        "\n".join(sorted(locked)) + "\n", encoding="utf-8", newline="\n"
    )

    # The version covers every class, so hash the untouched ones too.
    manifest = _read(DATA_DIR / "manifest.json")
    digest = hashlib.sha256()
    for other in manifest["class_levels"]:
        path = DATA_DIR / f"class-{other:02d}"
        for entry in _read(path / "index.json")["subjects"]:
            subject = _read(path / f"{entry['id']}.json")
            digest.update(
                json.dumps(subject, sort_keys=True, ensure_ascii=True).encode()
            )
    manifest["catalog_version"] = f"sha256-{digest.hexdigest()}"
    _dump(DATA_DIR / "manifest.json", manifest)


if __name__ == "__main__":
    if sys.argv[1] == "--class":
        build_class(int(sys.argv[2]), Path(sys.argv[3]))
    else:
        build(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
