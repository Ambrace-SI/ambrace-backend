import datetime
import json

from app.domain.learning import (
    ChapterLearning,
    ChapterRef,
    EvidenceFinding,
    LearningEvidence,
    concept_slug,
    current,
    dropped_as_padding,
    forget_source,
    known_concepts,
    merge_evidence,
    previous_stages,
    prior_learning_block,
    resolve_keys,
)
from app.evaluation.contracts import Stage

T0 = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
DAY = datetime.timedelta(days=1)


def ref() -> ChapterRef:
    return ChapterRef(
        subject_id="science", class_level=10, chapter_id="ch-05-life-processes"
    )


def evidence(
    source_id: str, at: datetime.datetime, **stages: Stage
) -> LearningEvidence:
    return LearningEvidence(
        source="viva",
        source_id=source_id,
        at=at,
        chapter=ref(),
        subject_name="Science",
        chapter_name="Life Processes",
        findings=[
            EvidenceFinding(
                concept_key=key, name=key, stage=stage, support="independent"
            )
            for key, stage in stages.items()
        ],
    )


def test_a_first_viva_creates_the_record():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    assert current(record.concepts["c-osmosis"]).stage == "building"
    assert [s.source_id for s in record.sources] == ["s1"]


def test_recording_the_same_viva_twice_changes_nothing():
    once = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    twice = merge_evidence(once, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    assert twice.model_dump(exclude={"updated_at"}) == once.model_dump(
        exclude={"updated_at"}
    )


def test_a_rewritten_report_replaces_the_earlier_one():
    first = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    again = merge_evidence(first, evidence("s1", T0, **{"c-diffusion": "secure"}), T0)
    assert set(again.concepts) == {"c-diffusion"}


def test_an_older_viva_arriving_late_does_not_become_the_current_stage():
    newer = merge_evidence(
        None, evidence("s2", T0 + DAY, **{"c-osmosis": "secure"}), T0
    )
    both = merge_evidence(newer, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    assert current(both.concepts["c-osmosis"]).stage == "secure"
    assert [o.source_id for o in both.concepts["c-osmosis"].history] == ["s1", "s2"]


def test_history_keeps_the_newest_five():
    record = None
    for day in (3, 0, 6, 1, 5, 2, 4):
        record = merge_evidence(
            record, evidence(f"s{day}", T0 + day * DAY, **{"c-osmosis": "building"}), T0
        )
    assert record is not None
    history = record.concepts["c-osmosis"].history
    assert [o.source_id for o in history] == ["s2", "s3", "s4", "s5", "s6"]


def test_two_findings_with_one_key_record_one_observation():
    double = evidence("s1", T0, **{"c-osmosis": "starting"})
    double.findings.append(
        EvidenceFinding(
            concept_key="c-osmosis", name="Again", stage="secure", support="independent"
        )
    )
    record = merge_evidence(None, double, T0)
    assert [o.stage for o in record.concepts["c-osmosis"].history] == ["starting"]


def test_the_concept_seen_longest_ago_makes_room_at_the_cap():
    record = None
    for n in range(41):
        # c-7 is the one seen longest ago, though it is not the first recorded.
        at = T0 - DAY if n == 7 else T0 + n * DAY
        record = merge_evidence(
            record, evidence(f"s{n}", at, **{f"c-{n}": "building"}), T0
        )
    assert record is not None
    assert set(record.concepts) == {f"c-{n}" for n in range(41) if n != 7}


def test_recording_the_same_viva_twice_at_the_cap_changes_nothing():
    # One viva, so every concept has the same time and only the key breaks the tie.
    full = evidence("s1", T0, **{f"c-{n}": "building" for n in range(43)})
    once = merge_evidence(None, full, T0)
    twice = merge_evidence(once, full, T0 + DAY)
    assert len(once.concepts) == 40
    assert twice.model_dump(exclude={"updated_at"}) == once.model_dump(
        exclude={"updated_at"}
    )


def test_sources_keep_the_newest_thirty():
    record = None
    # 7 and 31 share no factor, so this visits every day once, out of order.
    for n in (i * 7 % 31 for i in range(31)):
        record = merge_evidence(
            record, evidence(f"s{n}", T0 + n * DAY, **{"c-osmosis": "building"}), T0
        )
    assert record is not None
    assert [s.source_id for s in record.sources] == [f"s{n}" for n in range(1, 31)]


def test_a_record_remembers_that_sources_were_trimmed():
    record = None
    for n in range(31):
        if record is not None:
            assert record.sources_trimmed is False
        record = merge_evidence(
            record, evidence(f"s{n}", T0 + n * DAY, **{"c-osmosis": "building"}), T0
        )
    assert record is not None
    assert record.sources_trimmed is True

    kept = forget_source(record, "viva", "s30")
    assert kept is not None
    assert kept.sources_trimmed is True
    assert len(kept.sources) == 29

    for full, n in ((record, 30), (kept, 29)):
        again = evidence(f"s{n}", T0 + n * DAY, **{"c-osmosis": "building"})
        assert merge_evidence(full, again, T0) == full


def test_a_long_name_is_cut_to_the_limit():
    long = evidence("s1", T0, **{"c-osmosis": "building"})
    long.findings[0].name = "x" * 300
    record = merge_evidence(None, long, T0)
    assert record.concepts["c-osmosis"].name == "x" * 120


def test_a_rewritten_report_keeps_the_stored_concept_name():
    first = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    renamed = evidence("s1", T0, **{"c-osmosis": "secure"})
    renamed.findings[0].name = "Osmosis in roots"
    again = merge_evidence(first, renamed, T0)
    assert again.concepts["c-osmosis"].name == "c-osmosis"


def test_the_catalog_names_of_the_latest_evidence_are_stored():
    first = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    renamed = evidence("s2", T0 + DAY, **{"c-osmosis": "secure"})
    renamed.subject_name = "General Science"
    renamed.chapter_name = "Processes of Life"
    record = merge_evidence(first, renamed, T0 + DAY)
    assert (record.subject_name, record.chapter_name) == (
        "General Science",
        "Processes of Life",
    )
    assert record.updated_at == T0 + DAY


def test_forgetting_a_viva_removes_its_observations_everywhere():
    record = merge_evidence(None, evidence("s1", T0, **{"c-rare": "starting"}), T0)
    for n in range(2, 32):
        record = merge_evidence(
            record, evidence(f"s{n}", T0 + n * DAY, **{"c-osmosis": "building"}), T0
        )
    assert "s1" not in [s.source_id for s in record.sources]
    kept = forget_source(record, "viva", "s1")
    assert kept is not None
    assert set(kept.concepts) == {"c-osmosis"}


def test_forgetting_the_only_viva_leaves_nothing():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    assert forget_source(record, "viva", "s1") is None


def test_forgetting_an_unknown_viva_returns_the_record_unchanged():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    assert forget_source(record, "viva", "other") == record


def test_the_revision_is_carried_through_a_merge():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "building"}), T0)
    record.revision = 4
    merged = merge_evidence(
        record, evidence("s2", T0 + DAY, **{"c-osmosis": "secure"}), T0
    )
    assert merged.revision == 4


def test_forgetting_one_of_two_vivas_keeps_the_other():
    first = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    both = merge_evidence(
        first, evidence("s2", T0 + DAY, **{"c-osmosis": "secure"}), T0
    )
    kept = forget_source(both, "viva", "s2")
    assert kept is not None
    assert [o.source_id for o in kept.concepts["c-osmosis"].history] == ["s1"]
    assert [s.source_id for s in kept.sources] == ["s1"]


def test_re_recording_a_viva_that_shares_a_time_changes_nothing():
    first = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    both = merge_evidence(first, evidence("s2", T0, **{"c-osmosis": "secure"}), T0)
    again = merge_evidence(both, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    assert again == both


def test_a_hindi_name_gets_its_own_key():
    assert concept_slug("प्रकाश संश्लेषण") != ""
    assert concept_slug("प्रकाश संश्लेषण") != concept_slug("श्वसन")


def test_punctuation_alone_makes_no_key():
    assert concept_slug("?!…") == ""
    assert resolve_keys([(None, "?!…", True)], set()) == [None]


def test_the_same_idea_typed_differently_is_one_key():
    assert (
        concept_slug("Light  Reaction!")
        == concept_slug("light reaction")
        == "light-reaction"
    )


def test_a_slug_is_cut_to_eighty_characters():
    assert concept_slug("x" * 300) == "x" * 80


def test_a_key_the_model_invented_is_not_trusted():
    assert resolve_keys([("c-made-up", "Osmosis", True)], offered={"c-diffusion"}) == [
        "c-osmosis"
    ]


def test_an_offered_key_is_kept():
    assert resolve_keys(
        [("c-diffusion", "Diffusion", True)], offered={"c-diffusion"}
    ) == ["c-diffusion"]


def test_a_second_finding_with_the_same_key_gets_none():
    assert resolve_keys([(None, "Osmosis", True), (None, "osmosis", True)], set()) == [
        "c-osmosis",
        None,
    ]


def test_a_tested_finding_keeps_the_key_over_an_untested_one():
    assert resolve_keys([(None, "Osmosis", False), (None, "osmosis", True)], set()) == [
        None,
        "c-osmosis",
    ]


def test_a_remembered_concept_that_was_not_tested_is_padding():
    assert dropped_as_padding("c-diffusion", staged=False, offered={"c-diffusion"})
    assert not dropped_as_padding(None, staged=False, offered={"c-diffusion"})
    assert not dropped_as_padding("c-diffusion", staged=True, offered={"c-diffusion"})


def test_known_concepts_are_listed_newest_first():
    record = merge_evidence(None, evidence("s1", T0, **{"c-old": "secure"}), T0)
    record = merge_evidence(
        record, evidence("s2", T0 + DAY, **{"c-new": "building"}), T0
    )
    assert known_concepts(record) == [("c-new", "c-new"), ("c-old", "c-old")]
    assert known_concepts(None) == []


def test_previous_stage_is_the_newest_before_this_viva():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    record = merge_evidence(
        record,
        evidence("s2", T0 + DAY, **{"c-osmosis": "building", "c-late": "secure"}),
        T0,
    )
    keys = ["c-osmosis", "c-unknown"]
    assert previous_stages(record, keys, "s3", T0 + 2 * DAY) == {
        "c-osmosis": "building"
    }
    assert previous_stages(record, keys, "s2", T0 + DAY) == {"c-osmosis": "starting"}
    assert previous_stages(record, ["c-late"], "s3", T0 + DAY) == {}


def test_previous_stage_never_comes_from_this_viva():
    record = merge_evidence(None, evidence("s1", T0, **{"c-osmosis": "starting"}), T0)
    assert previous_stages(record, ["c-osmosis"], "s1", T0 + DAY) == {}


def test_no_record_means_no_previous_stages():
    assert previous_stages(None, ["c-osmosis"], "s1", T0) == {}


def remembered(*vivas: tuple[int, str, Stage]) -> ChapterLearning:
    """A record with one viva per (day, concept key, stage)."""
    record = None
    for n, (day, key, stage) in enumerate(vivas):
        record = merge_evidence(
            record, evidence(f"s{n}", T0 + day * DAY, **{key: stage}), T0
        )
    assert record is not None
    return record


def test_the_block_lists_weak_concepts_first_then_the_stalest_secure_ones():
    record = remembered(
        (0, "c-old-secure", "secure"),
        (1, "c-old-weak", "starting"),
        (2, "c-new-extending", "extending"),
        (3, "c-new-weak", "building"),
    )
    assert prior_learning_block(record, T0 + 5 * DAY + DAY / 2) == {
        "vivas_on_this_chapter": 4,
        "last_viva_days_ago": 2,
        "concepts": [
            {
                "concept": name,
                "stage": stage,
                "support": "independent",
                "days_ago": days_ago,
            }
            for name, stage, days_ago in (
                ("c-new-weak", "building", 2),
                ("c-old-weak", "starting", 4),
                ("c-old-secure", "secure", 5),
                ("c-new-extending", "extending", 3),
            )
        ],
    }


def test_the_block_holds_at_most_ten_concepts():
    record = remembered(*((n, f"c-{n}", "building") for n in range(12)))
    block = prior_learning_block(record, T0 + 12 * DAY)
    assert block is not None
    assert [c["concept"] for c in block["concepts"]] == [
        f"c-{n}" for n in range(11, 1, -1)
    ]


def test_the_block_drops_whole_entries_to_fit_the_cap():
    record = remembered(*((n, f"c-{n}", "building") for n in range(10)))
    names = {f"c-{n}": ("क" * 99) + str(n) for n in range(10)}
    for key, name in names.items():
        record.concepts[key].name = name
    block = prior_learning_block(record, T0 + 10 * DAY)
    assert block is not None
    assert len(json.dumps(block, ensure_ascii=True)) <= 1500
    kept = [c["concept"] for c in block["concepts"]]
    assert kept == [names[f"c-{n}"] for n in range(9, 9 - len(kept), -1)]
    assert 0 < len(kept) < 10


def test_days_ago_is_never_negative():
    record = remembered((3, "c-osmosis", "building"))
    block = prior_learning_block(record, T0)
    assert block is not None
    assert block["last_viva_days_ago"] == 0
    assert block["concepts"][0]["days_ago"] == 0


def test_no_record_means_no_block():
    assert prior_learning_block(None, T0) is None
    empty = remembered((0, "c-osmosis", "building")).model_copy(update={"concepts": {}})
    assert prior_learning_block(empty, T0) is None


def test_a_record_left_with_no_listed_viva_still_makes_a_block():
    # `sources` is capped, so concepts can outlive every viva it still lists.
    record = remembered((0, "c-osmosis", "building")).model_copy(update={"sources": []})
    block = prior_learning_block(record, T0 + 2 * DAY)
    assert block is not None
    assert block["last_viva_days_ago"] == 2
