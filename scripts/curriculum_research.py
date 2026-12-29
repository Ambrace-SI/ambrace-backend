"""Lay the syllabus research over the catalog subjects it covers.

The research is one JSON file per chapter (NCERT section headings checked
against the CBSE syllabus), one folder per subject. A chapter keeps its catalog
ID and name; only its topics change. The loose topics it had are retired, not
deleted, because history and set vivas refer to them.
"""

import hashlib
import json
import re
import unicodedata
from pathlib import Path

# (class, catalog subject id) -> research folder.
FOLDERS = {
    (9, "science"): "class9-science",
    (9, "mathematics"): "class9-maths",
    (10, "science"): "class10-science",
    (10, "mathematics"): "class10-maths",
    (10, "social-science"): "class10-social-science",
    (10, "english-language-and-literature"): "class10-english",
    (10, "hindi-course-a"): "class10-hindi/course-a",
    (10, "hindi-course-b"): "class10-hindi/course-b",
    (11, "physics"): "class11-science/physics",
    (11, "chemistry"): "class11-science/chemistry",
    (11, "biology"): "class11-science/biology",
    (11, "history"): "class11-history",
    (11, "political-science"): "class11-political-science",
    (11, "geography"): "class11-geography",
    (11, "economics"): "class11-economics",
    # Class 12 folders are named after the catalog subject.
    **{
        (12, subject): f"class12-{subject}"
        for subject in (
            "accountancy",
            "applied-mathematics",
            "biology",
            "biotechnology",
            "business-studies",
            "carnatic-music-melodic-instruments",
            "carnatic-music-percussion-instruments",
            "carnatic-music-vocal",
            "chemistry",
            "computer-science",
            "dance",
            "economics",
            "engineering-graphics",
            "english-core",
            "english-elective",
            "entrepreneurship",
            "fine-arts",
            "geography",
            "hindi-core",
            "hindi-elective",
            "hindustani-music-melodic-instruments",
            "hindustani-music-percussion-instruments",
            "hindustani-music-vocal",
            "history",
            "home-science",
            "informatics-practices",
            "knowledge-tradition-practices-india",
            "legal-studies",
            "mathematics",
            "ncc",
            "physical-education",
            "physics",
            "political-science",
            "psychology",
            "sanskrit-core",
            "sanskrit-elective",
            "sociology",
            "urdu-core",
            "urdu-elective",
        )
    },
}
# Research files whose title differs from the catalog's chapter name.
CHAPTER_FOR_FILE = {
    "class9-maths/chapter-03-the-world-of-numbers.json": "ch-03-number-systems",
    "class9-maths/chapter-09-propositions-and-their-converses.json": (
        "ch-11-triangles-congruence-theorems"
    ),
    "class9-maths/chapter-14-math-of-space-surface-area-and-volume.json": (
        "ch-14-mensuration-surface-area-and-volume"
    ),
    "class11-political-science/indian-constitution-at-work/"
    "chapter-09-constitution-as-a-living-document.json": (
        "ch-09-contents-of-amendments-made-so-far"
    ),
}
# Syllabus sections with no textbook of their own: each becomes a book of the
# subject, and each file in the folder a chapter.
SECTIONS = {
    "grammar": "Grammar",
    "reading": "Reading",
    "writing": "Writing",
    "vyakaran": "व्याकरण",
    "apathit": "अपठित बोध",
    "rachnatmak-lekhan": "रचनात्मक लेखन",
    "abhivyakti-aur-madhyam": "अभिव्यक्ति और माध्यम",
}
# What CBSE 2026-27 changes in a catalog that is already shipped. Chapters it
# dropped are retired, not deleted: history and set vivas refer to them.
RETIRED_CHAPTERS = {
    (12, "computer-science"): (
        "Queue",
        "Sorting",
        "Searching",
        "Understanding Data",
        "Security Aspects",
    ),
    (12, "hindi-elective"): ("आरोहण",),
    (12, "home-science"): ("Production and Quality Control in the Garment Industry",),
    (12, "ncc"): ("Air Force — Aero Engines", "Air Force — Air Frames"),
}
# A chapter keeps its ID when its name is corrected.
RENAMED_CHAPTERS = {
    (12, "home-science"): {
        "Communication and Extension": "Development Communication and Journalism"
    },
}
NEW_CHAPTERS = {
    (12, "computer-science"): (
        "Functions",
        "Interface of Python with an SQL Database",
    ),
    (12, "hindi-elective"): ("बिस्कोहर की माटी",),
    (12, "knowledge-tradition-practices-india"): ("Other Technologies: A Survey",),
}
# Subjects the source catalog never had; their chapters come from the research.
NEW_SUBJECTS = {
    12: {
        "hindustani-music-vocal": "Hindustani Music (Vocal)",
        "hindustani-music-melodic-instruments": (
            "Hindustani Music (Melodic Instruments)"
        ),
        "hindustani-music-percussion-instruments": (
            "Hindustani Music (Percussion Instruments)"
        ),
        "carnatic-music-vocal": "Carnatic Music (Vocal)",
        "carnatic-music-melodic-instruments": "Carnatic Music (Melodic Instruments)",
        "carnatic-music-percussion-instruments": (
            "Carnatic Music (Percussion Instruments)"
        ),
    },
}
TITLE_KEYS = ("chapter_title", "topic_title", "title", "cbse_chapter_name")
STREAMS = ("science", "commerce", "humanities")
# Research subject name -> catalog subject ids, where a slug of the name is not it.
SUBJECT_IDS = {
    "English": ["english-core", "english-elective"],
    "Hindi": ["hindi-core", "hindi-elective"],
    "Sanskrit": ["sanskrit-core", "sanskrit-elective"],
    "Urdu": ["urdu-core", "urdu-elective"],
    "Fine Art": ["fine-arts"],
    "Knowledge Traditions Practices of India": ["knowledge-tradition-practices-india"],
    "National Cadet Corps (NCC)": ["ncc"],
    "Indian Classical Dance (Kathak, Bharatnatyam, Kuchipudi, Odissi, Manipuri, "
    "Kathakali)": ["dance"],
}


def _key(text: str) -> str:
    """Letters, marks and digits only, so punctuation and case never matter."""
    folded = unicodedata.normalize("NFKC", text).casefold().replace("&", "and")
    return "".join(c for c in folded if unicodedata.category(c)[0] in "LMN")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _chapter_id(number: int, name: str) -> str:
    """The catalog's own form: a slug, or a hash where the name has no Latin letters."""
    slug = _slug(name) or f"lesson-{hashlib.sha256(name.encode()).hexdigest()[:12]}"
    return f"ch-{number:02d}-{slug}"


def new_subject(subject_id: str, name: str, research_dir: Path, folder: str) -> dict:
    """An empty subject with one chapter per research file, ready for `overlay`."""
    files = sorted((research_dir / folder).glob("*.json"))
    titles = [json.loads(f.read_text(encoding="utf-8"))["chapter_title"] for f in files]
    return {
        "id": subject_id,
        "name": name,
        "streams": list(STREAMS),
        "status": "ready",
        "books": [
            {
                "id": "main",
                "name": name,
                "chapters": [
                    {
                        "id": _chapter_id(number, title),
                        "name": title,
                        "number": number,
                        "topics": [],
                    }
                    for number, title in enumerate(titles, start=1)
                ],
            }
        ],
    }


def revise_chapters(level: int, subject: dict) -> None:
    """Retire, rename and add chapters where the syllabus moved on."""
    key = (level, subject["id"])
    chapters = subject["books"][0]["chapters"]
    names = {chapter["name"] for chapter in chapters}
    retired = RETIRED_CHAPTERS.get(key, ())
    renamed = RENAMED_CHAPTERS.get(key, {})
    if unknown := {*retired, *renamed} - names:
        raise ValueError(f"{subject['id']}: no such chapter: {sorted(unknown)}")
    for chapter in chapters:
        if chapter["name"] in retired:
            chapter["status"] = "retired"
        chapter["name"] = renamed.get(chapter["name"], chapter["name"])
    for name in NEW_CHAPTERS.get(key, ()):
        number = len(chapters) + 1
        chapters.append(
            {
                "id": _chapter_id(number, name),
                "name": name,
                "number": number,
                "topics": [],
            }
        )


def _titles(research: dict) -> list[str]:
    """Names the chapter may go by in the catalog, most specific first."""
    titles: list[str] = []
    for key in TITLE_KEYS:
        value = research.get(key)
        titles.extend(value if isinstance(value, list) else [value] if value else [])
    # Language books name the author after the title: "साखी (कबीर)".
    titles += [re.sub(r"\s*\([^)]*\)\s*$", "", title) for title in titles]
    # Two books of one subject can each open with "Introduction".
    return [f"{research.get('book')} — {title}" for title in titles] + titles


def _in_syllabus(research: dict) -> bool:
    """False for what CBSE does not teach in this class at all."""
    status = str(research.get("cbse_syllabus_status") or "")
    return research.get(
        "in_cbse_syllabus"
    ) is not False and not status.lower().startswith("not ")


def _topics(research: dict) -> list[dict]:
    topics = []
    for number, topic in enumerate(research.get("topics", []), start=1):
        if topic.get("in_cbse_syllabus") is False:
            continue
        topics.append(
            {
                "id": f"t-{_slug(str(topic['id'])) or number}",
                "name": topic["title"],
                "difficulty": None,
                "subtopics": [
                    sub["title"]
                    for sub in topic.get("subtopics", [])
                    if sub.get("in_cbse_syllabus") is not False
                ],
            }
        )
    return topics


def overlay(level: int, subject: dict, research_dir: Path) -> list[str]:
    """Replace the subject's topics with the researched ones; report what was left out."""
    folder = FOLDERS.get((level, subject["id"]))
    if folder is None:
        return []
    chapters = {c["id"]: c for book in subject["books"] for c in book["chapters"]}
    by_name = {_key(chapter["name"]): chapter["id"] for chapter in chapters.values()}
    filled: set[str] = set()
    for chapter in chapters.values():
        for topic in chapter["topics"]:
            topic["status"] = "retired"

    left_out = []
    for path in sorted((research_dir / folder).rglob("*.json")):
        research = json.loads(path.read_text(encoding="utf-8"))
        section = path.parent.name
        if "topics" not in research and section not in SECTIONS:
            continue
        relative = path.relative_to(research_dir).as_posix()
        chapter_id = CHAPTER_FOR_FILE.get(relative) or next(
            (by_name[_key(t)] for t in _titles(research) if _key(t) in by_name), None
        )
        if not _in_syllabus(research):
            left_out.append(f"{relative}: outside the CBSE syllabus for this class")
        elif chapter_id is None and section in SECTIONS:
            books = {book["id"]: book for book in subject["books"]}
            if section not in books:
                books[section] = {
                    "id": section,
                    "name": SECTIONS[section],
                    "chapters": [],
                }
                subject["books"].append(books[section])
            books[section]["chapters"].append(
                {
                    "id": f"{section}-{_slug(path.stem)}",
                    "name": research["topic_title"],
                    "number": 1 + sum(len(b["chapters"]) for b in subject["books"]),
                    "topics": _topics(research),
                }
            )
            subject["topics_complete"] = True
        elif chapter_id is None:
            left_out.append(f"{relative}: no chapter of this name in the catalog")
        else:
            chapter = chapters[chapter_id]
            new = _topics(research)
            taken = {t["id"] for t in chapter["topics"]}
            ids = [t["id"] for t in new]
            if len(set(ids)) != len(ids) or taken & set(ids) or chapter_id in filled:
                raise ValueError(f"{relative}: topic IDs are not unique")
            filled.add(chapter_id)
            chapter["topics"] = new + chapter["topics"]
            subject["topics_complete"] = True
    return left_out


def streams(research_dir: Path) -> dict[str, list[str]]:
    """Catalog subject id -> the class 11 and 12 streams it is taken in."""
    path = research_dir / "class11-12-subjects-by-stream" / "subjects-by-stream.json"
    research = json.loads(path.read_text(encoding="utf-8"))
    result: dict[str, list[str]] = {}
    for entry in research["subjects"] + research["cbse_subjects_without_ncert_books"]:
        taken_in = [s for s in STREAMS if entry["streams"].get(s)]
        for subject_id in SUBJECT_IDS.get(entry["subject"], [_slug(entry["subject"])]):
            result[subject_id] = taken_in
    return result
