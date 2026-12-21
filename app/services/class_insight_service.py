"""A written insight into how a class did on one set viva, for its owner.

What this service guarantees, whichever generator is plugged in:
- Only the group's owner can read or create it.
- It is built from reports of students now in the group, never transcripts.
- Students reach the generator as S1, S2, ...; their names are taken out of
  the report text too. Refs are mapped back to students here.
- The generator's answer is checked against the class: unknown refs are
  dropped and every count is computed here.
- A saved insight is reused until the results it was built from change, so
  asking twice costs one model call.
- It is never saved after a result it may describe was removed (a student
  deleting their account while it was being written): the save is checked
  against the removal count read before the results were.
"""

import asyncio
import logging
import re
import time
from collections import defaultdict
from collections.abc import Callable, Iterable

from app.db.assignment_repository import AssignmentRepository, AssignmentResult
from app.db.group_repository import Group, GroupMember, GroupNotFound, GroupRepository
from app.db.insight_repository import (
    InsightRepository,
    InsightSourcesChanged,
    StoredInsight,
    StoredSuggestion,
    StoredSupport,
    StoredTheme,
)
from app.db.models import utc_now
from app.domain.class_insight import (
    GapDraft,
    InsightDraft,
    InsightInput,
    StudentEvidence,
    ThemeDraft,
)
from app.interfaces.insight_generator import (
    ClassInsightGenerator,
    InsightGenerationFailed,
)
from app.schemas.class_insight import (
    ClassInsight,
    ClassInsightResponse,
    InsightStudent,
    InsightTheme,
    StudentToSupport,
    TeachingSuggestion,
)

logger = logging.getLogger(__name__)

# In a group of this size or more, an insight waits for this many reports, so
# it describes the class rather than repeating one student's report. A smaller
# group (a parent's own children, a tutor's pair) waits for everyone instead.
MIN_RESULTS = 3
# Inside the 30 s Lambda and API Gateway limits, with room to save the result.
GENERATION_TIMEOUT_SECONDS = 20
# A student ref in model-written text ("S3"), and the marker it is stored as,
# so the text reads with the student's current name.
_REF = re.compile(r"\bS\d+\b")
_MARK = re.compile(r"\{student:([^{}]+)\}")
# Name parts shorter than this ("Al") are too likely to match ordinary words.
_MIN_NAME_PART = 3
# What a name in a report becomes when it can't be one student's ref.
_CLASSMATE = "a classmate"


def _mark(student_id: str) -> str:
    return f"{{student:{student_id}}}"


def _optional[T](convert: Callable[[str], T], value: str | None) -> T | None:
    return None if value is None else convert(value)


def results_needed(member_count: int) -> int:
    """How many finished vivas an insight needs in a group of this size."""
    return max(1, min(MIN_RESULTS, member_count))


class NotEnoughResults(Exception):
    """Too few students in the group have finished the viva; `needed` says how many."""

    def __init__(self, needed: int):
        super().__init__(needed)
        self.needed = needed


class InsightUnavailable(Exception):
    """Nothing was saved; retry. The generator failed or ran out of time, or a
    result it was given was removed meanwhile."""


class _Redactor:
    """Replaces students' names in report text with refs, so none reach a model.

    A name becomes the ref of the student it belongs to: the report's own
    student first, then a classmate who also took the viva. A classmate who
    did not, or a name shared by several students, becomes "a classmate".
    Lookarounds rather than \\b mark the word's ends, because \\b misses names
    that end in a Devanagari vowel sign (सीता).
    """

    def __init__(self, members: Iterable[GroupMember], refs: dict[str, str]):
        owners: dict[str, set[str]] = defaultdict(set)
        for member in members:
            name = member.name.strip()
            if not name:
                continue
            owners[name.casefold()].add(member.student_id)
            for part in name.split():
                if len(part) >= _MIN_NAME_PART:
                    owners[part.casefold()].add(member.student_id)
        self._owners = owners
        self._refs = refs
        longest_first = sorted(owners, key=len, reverse=True)
        self._pattern = (
            re.compile(
                r"(?<!\w)(?:" + "|".join(map(re.escape, longest_first)) + r")(?!\w)",
                re.IGNORECASE,
            )
            if owners
            else None
        )

    def __call__(self, text: str, writer: str) -> str:
        if self._pattern is None:
            return text

        def replace(match: re.Match[str]) -> str:
            ids = self._owners[match[0].casefold()]
            if writer in ids:
                return self._refs[writer]
            if len(ids) == 1:
                return self._refs.get(next(iter(ids)), _CLASSMATE)
            return _CLASSMATE

        return self._pattern.sub(replace, text)


class ClassInsightService:
    def __init__(
        self,
        groups: GroupRepository,
        assignments: AssignmentRepository,
        insights: InsightRepository,
        generator: ClassInsightGenerator,
    ):
        self.groups = groups
        self.assignments = assignments
        self.insights = insights
        self.generator = generator

    async def read(
        self, user_id: str, group_id: str, assignment_id: str
    ) -> ClassInsightResponse:
        await self._owned_group(user_id, group_id)
        await self.assignments.get_assignment(group_id, assignment_id)
        members, results = await self._class_results(group_id, assignment_id)
        stored = await self.insights.get(group_id, assignment_id)
        return self._response(members, results, stored)

    async def generate(
        self, user_id: str, group_id: str, assignment_id: str
    ) -> ClassInsightResponse:
        await self._owned_group(user_id, group_id)
        # Read first: its removal count is what the save is checked against.
        assignment = await self.assignments.get_assignment(group_id, assignment_id)
        members, results = await self._class_results(group_id, assignment_id)
        needed = results_needed(len(members))
        if len(results) < needed:
            raise NotEnoughResults(needed)
        stored = await self.insights.get(group_id, assignment_id)
        if stored is not None and not self._is_stale(stored, results):
            return self._response(members, results, stored)

        # Oldest first, so refs follow the order students finished.
        results.sort(key=lambda r: (r.completed_at, r.session_id))
        ref_to_student = {f"S{i}": r.student_id for i, r in enumerate(results, 1)}
        student_to_ref = {sid: ref for ref, sid in ref_to_student.items()}
        clean = _Redactor(members, student_to_ref)

        selection = assignment.curriculum_selection
        data = InsightInput(
            subject_name=selection.subject_name,
            class_level=selection.class_level,
            # Every chapter by name: a title such as "Science: 4 chapters"
            # would tell the generator nothing about what was examined.
            chapter=", ".join(c.name for c in selection.chapters),
            topics=[t.name for c in selection.chapters for t in c.topics],
            students=[
                _evidence(r, student_to_ref[r.student_id], clean) for r in results
            ],
        )

        draft = await self._draft(data)
        insight = _ground(
            draft,
            ref_to_student,
            assignment_id=assignment_id,
            generator_id=self.generator.id,
            source_session_ids=sorted(r.session_id for r in results),
        )
        try:
            await self.insights.save(
                group_id, insight, result_removals=assignment.result_removals
            )
        except InsightSourcesChanged:
            # Raises AssignmentNotFound if it was the viva that went.
            await self.assignments.get_assignment(group_id, assignment_id)
            logger.info("event=class_insight_discarded reason=result_removed")
            # A retry builds it again from the results that are left.
            raise InsightUnavailable from None
        return self._response(members, results, insight)

    async def _draft(self, data: InsightInput) -> InsightDraft:
        started = time.perf_counter()
        try:
            async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS):
                draft = await self.generator.generate(data)
        except (InsightGenerationFailed, TimeoutError) as error:
            # The message names only an error type or schema path, never report text.
            logger.error(
                "event=class_insight_failed generator=%s error_type=%s detail=%s",
                self.generator.id,
                type(error).__name__,
                str(error)[:300],
            )
            raise InsightUnavailable from None
        logger.info(
            "event=class_insight_generated generator=%s students=%d duration_ms=%d",
            self.generator.id,
            len(data.students),
            round((time.perf_counter() - started) * 1000),
        )
        return draft

    async def _owned_group(self, user_id: str, group_id: str) -> Group:
        group = await self.groups.get_group(group_id)
        if group is None or group.owner_id != user_id:
            raise GroupNotFound
        return group

    async def _class_results(
        self, group_id: str, assignment_id: str
    ) -> tuple[list[GroupMember], list[AssignmentResult]]:
        """The group now, and its members' results. Leavers are not the class."""
        members = await self.groups.list_members(group_id)
        in_group = {m.student_id for m in members}
        # Only readable feedback can inform the insight.
        results = [
            r
            for r in await self.assignments.list_results(group_id, assignment_id)
            if r.student_id in in_group and r.feedback is not None
        ]
        return members, results

    def _is_stale(self, stored: StoredInsight, results: list[AssignmentResult]) -> bool:
        """Results changed, or another model or prompt is now configured."""
        return stored.generator_id != self.generator.id or set(
            stored.source_session_ids
        ) != {r.session_id for r in results}

    def _response(
        self,
        members: list[GroupMember],
        results: list[AssignmentResult],
        stored: StoredInsight | None,
    ) -> ClassInsightResponse:
        needed = results_needed(len(members))
        base = {
            "results_count": len(results),
            "member_count": len(members),
            "min_results": needed,
        }
        if stored is None:
            status = (
                "ready_to_generate" if len(results) >= needed else "not_enough_results"
            )
            return ClassInsightResponse(status=status, **base)

        current = {r.session_id for r in results}
        sources = set(stored.source_session_ids)
        names = {m.student_id: m.name for m in members}
        # Someone who left since keeps their place in the saved insight.
        for r in results:
            names.setdefault(r.student_id, r.student_name or "Former student")

        def student(student_id: str) -> InsightStudent:
            return InsightStudent(
                student_id=student_id, name=names.get(student_id, "Former student")
            )

        def text(value: str) -> str:
            return _MARK.sub(lambda m: names.get(m[1], "a former student"), value)

        def theme(t: StoredTheme) -> InsightTheme:
            return InsightTheme(
                point=text(t.point),
                student_count=len(t.student_ids),
                students=[student(sid) for sid in t.student_ids],
                misconception=_optional(text, t.misconception),
            )

        return ClassInsightResponse(
            status="ready",
            is_stale=self._is_stale(stored, results),
            new_results=len(current - sources),
            insight=ClassInsight(
                overview=text(stored.overview),
                strengths=[theme(t) for t in stored.strengths],
                gaps=[theme(t) for t in stored.gaps],
                students_to_support=[
                    StudentToSupport(
                        student=student(s.student_id), reason=text(s.reason)
                    )
                    for s in stored.students_to_support
                ],
                suggestions=[
                    TeachingSuggestion(
                        action=text(s.action), addresses=_optional(text, s.addresses)
                    )
                    for s in stored.suggestions
                ],
                coverage_note=text(stored.coverage_note),
                based_on=len(sources),
                generator_id=stored.generator_id,
                generated_at=stored.generated_at,
            ),
            **base,
        )


def _ground(
    draft: InsightDraft,
    ref_to_student: dict[str, str],
    *,
    assignment_id: str,
    generator_id: str,
    source_session_ids: list[str],
) -> StoredInsight:
    """Keep only what the class supports: known refs, each once, no empty themes."""

    def text(value: str) -> str:
        return _REF.sub(
            lambda m: _mark(ref_to_student[m[0]]) if m[0] in ref_to_student else m[0],
            value,
        )

    def known(refs: Iterable[str]) -> list[str]:
        return list(
            dict.fromkeys(ref_to_student[r] for r in refs if r in ref_to_student)
        )

    def themes(drafts: Iterable[ThemeDraft]) -> list[StoredTheme]:
        kept = []
        for t in drafts:
            student_ids = known(t.student_refs)
            if student_ids:
                kept.append(
                    StoredTheme(
                        point=text(t.point),
                        student_ids=student_ids,
                        misconception=_optional(text, t.misconception)
                        if isinstance(t, GapDraft)
                        else None,
                    )
                )
        return kept

    support: dict[str, StoredSupport] = {}
    for s in draft.students_to_support:
        student_id = ref_to_student.get(s.student_ref)
        if student_id is not None and student_id not in support:
            support[student_id] = StoredSupport(
                student_id=student_id, reason=text(s.reason)
            )

    return StoredInsight(
        assignment_id=assignment_id,
        overview=text(draft.overview),
        strengths=themes(draft.strengths),
        gaps=themes(draft.gaps),
        students_to_support=list(support.values()),
        suggestions=[
            StoredSuggestion(
                action=text(s.action), addresses=_optional(text, s.addresses)
            )
            for s in draft.suggestions
        ],
        coverage_note=text(draft.coverage_note),
        generator_id=generator_id,
        source_session_ids=source_session_ids,
        generated_at=utc_now(),
    )


def _evidence(
    result: AssignmentResult, ref: str, clean: Callable[[str, str], str]
) -> StudentEvidence:
    """One report as the insight reads it, with names taken out."""
    sid = result.student_id
    report = result.feedback
    if report is None:  # _class_results keeps only readable feedback
        raise ValueError("A result without readable feedback cannot be evidence")
    return StudentEvidence(
        ref=ref,
        progress=report.progress,
        summary=clean(report.overview, sid),
        strong_points=[clean(p.point, sid) for p in report.strengths],
        areas_of_improvement=[
            clean(
                f"{a.point} (misconception: {a.misconception})"
                if a.misconception
                else a.point,
                sid,
            )
            for a in report.areas_to_work_on
        ],
        next_steps=[clean(n.action, sid) for n in report.next_steps],
        coverage_note=clean(report.coverage_note, sid),
    )
