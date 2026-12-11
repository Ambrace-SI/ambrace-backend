"""POST /api/v1/viva/{id}/report-problem (AMBRACE-114), over a moto table.

A student flags something Ambrace said, in a viva or in its written feedback.
The report is kept under the student (USER#<uid> / FLAG#<sid>#...), points at
the session, and holds no copy of the transcript. The real service and
repository run; only the token check is replaced.
"""

import asyncio
import logging
from types import SimpleNamespace

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.api.deps import get_content_report_service
from app.api.v1.viva import limiter
from app.core.auth import get_current_user
from app.db.account_repository import AccountRepository
from app.db.content_report_repository import (
    MAX_REPORTS_PER_SESSION,
    ContentReportRepository,
)
from app.main import app
from app.services.content_report_service import ContentReportService

TABLE = "test-sessions"
REGION = "ap-south-1"
SESSION = "20261211093000000000-" + "a" * 32
OTHER_SESSION = "20261211094500000000-" + "b" * 32


def url(session_id: str = SESSION) -> str:
    return f"/api/v1/viva/{session_id}/report-problem"


class World(SimpleNamespace):
    def as_user(self, user_id: str) -> TestClient:
        self.identity.user_id = user_id
        return TestClient(app)

    def add_session(self, user_id: str, session_id: str = SESSION) -> None:
        for sk in (f"SESSION#{session_id}", f"TRANSCRIPT#{session_id}"):
            self.client.put_item(
                TableName=TABLE,
                Item={
                    "pk": {"S": f"USER#{user_id}"},
                    "sk": {"S": sk},
                    "data": {"S": '{"said": "the moon is cheese"}'},
                },
            )

    def flags(self, user_id: str | None = None) -> list[dict]:
        items = self.client.scan(TableName=TABLE)["Items"]
        return [
            item
            for item in items
            if item["sk"]["S"].startswith("FLAG#")
            and (user_id is None or item["pk"]["S"] == f"USER#{user_id}")
        ]


@pytest.fixture
def world():
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        client.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        service = ContentReportService(ContentReportRepository(client, TABLE))
        identity = SimpleNamespace(user_id="nobody", username="nobody")
        app.dependency_overrides[get_current_user] = lambda: identity
        app.dependency_overrides[get_content_report_service] = lambda: service
        limiter.reset()
        yield World(client=client, identity=identity)
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_content_report_service, None)
        client.close()


# ------------------------------------------------------------------ the report


def test_a_report_is_kept_under_the_student_and_points_at_the_session(world):
    world.add_session("riya")

    response = world.as_user("riya").post(
        url(),
        json={"reason": "wrong", "where": "report", "note": "  It said 2+2=5  "},
    )

    assert response.status_code == 201
    assert response.json() == {"status": "received"}
    [flag] = world.flags("riya")
    assert flag["sk"]["S"].startswith(f"FLAG#{SESSION}#")
    assert flag["session_id"]["S"] == SESSION
    assert flag["reason"]["S"] == "wrong"
    assert flag["where"]["S"] == "report"
    assert flag["note"]["S"] == "It said 2+2=5"
    assert "created_at" in flag
    # A pointer to the session, never a copy of what was said.
    assert "cheese" not in str(flag)
    assert set(flag) == {
        "pk",
        "sk",
        "session_id",
        "reason",
        "where",
        "note",
        "created_at",
    }


def test_a_report_from_the_live_screen_may_say_when_it_happened(world):
    world.add_session("riya")

    response = world.as_user("riya").post(
        url(), json={"reason": "unsafe", "where": "live", "at_seconds": 95}
    )

    assert response.status_code == 201
    [flag] = world.flags("riya")
    assert flag["where"]["S"] == "live"
    assert flag["at_seconds"]["N"] == "95"
    assert "note" not in flag


@pytest.mark.parametrize("note", ["", "   ", "\n\t"])
def test_a_blank_note_is_left_out(world, note):
    world.add_session("riya")

    response = world.as_user("riya").post(
        url(), json={"reason": "other", "where": "report", "note": note}
    )

    assert response.status_code == 201
    assert "note" not in world.flags("riya")[0]


def test_control_characters_are_removed_from_the_note_but_lines_are_kept(world):
    world.add_session("riya")

    world.as_user("riya").post(
        url(),
        json={
            "reason": "other",
            "where": "report",
            "note": "first\x00\x1b line\nsecond",
        },
    )

    assert world.flags("riya")[0]["note"]["S"] == "first line\nsecond"


# ------------------------------------------------------------------ who may report


def test_reporting_requires_authentication():
    response = TestClient(app).post(url(), json={"reason": "wrong", "where": "report"})
    assert response.status_code == 401


def test_someone_elses_session_cannot_be_reported_and_nothing_is_kept(world):
    world.add_session("aman")

    response = world.as_user("riya").post(
        url(), json={"reason": "wrong", "where": "report"}
    )

    assert response.status_code == 404
    assert world.flags() == []


def test_a_session_that_does_not_exist_cannot_be_reported(world):
    response = world.as_user("riya").post(
        url(), json={"reason": "wrong", "where": "live"}
    )

    assert response.status_code == 404
    assert world.flags() == []


def test_a_report_written_after_the_account_was_deleted_is_refused(world):
    world.add_session("riya")
    # The account was deleted after this request passed the deleted-account check.
    asyncio.run(AccountRepository(world.client, TABLE).mark_deleted("riya"))

    response = world.as_user("riya").post(
        url(), json={"reason": "wrong", "where": "report"}
    )

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "ACCOUNT_DELETED"
    assert world.flags() == []


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    "body",
    [
        {"reason": "boring", "where": "report"},
        {"reason": "wrong", "where": "home"},
        {"where": "report"},
        {"reason": "wrong"},
        {"reason": "wrong", "where": "report", "note": "x" * 501},
        {"reason": "wrong", "where": "live", "at_seconds": -1},
        {"reason": "wrong", "where": "live", "at_seconds": 3601},
        {"reason": "wrong", "where": "report", "transcript": "copied text"},
    ],
)
def test_a_malformed_report_is_refused(world, body):
    world.add_session("riya")

    response = world.as_user("riya").post(url(), json=body)

    assert response.status_code == 422
    assert world.flags() == []


def test_a_note_of_500_characters_is_accepted(world):
    world.add_session("riya")

    response = world.as_user("riya").post(
        url(), json={"reason": "other", "where": "report", "note": "x" * 500}
    )

    assert response.status_code == 201


def test_an_address_that_is_not_a_session_is_refused(world):
    response = world.as_user("riya").post(
        "/api/v1/viva/USER%23aman/report-problem",
        json={"reason": "wrong", "where": "report"},
    )
    assert response.status_code == 422


# ------------------------------------------------------------------ abuse


def test_one_session_takes_a_few_reports_then_says_it_has_them(world):
    world.add_session("riya")
    world.add_session("riya", OTHER_SESSION)
    client = world.as_user("riya")
    body = {"reason": "wrong", "where": "live"}

    for _ in range(MAX_REPORTS_PER_SESSION):
        assert client.post(url(), json=body).status_code == 201
    refused = client.post(url(), json=body)

    assert refused.status_code == 429
    assert len(world.flags("riya")) == MAX_REPORTS_PER_SESSION
    # Another viva can still be reported.
    assert client.post(url(OTHER_SESSION), json=body).status_code == 201


def test_reports_share_one_rate_limit_across_sessions(world):
    sessions = [f"2026121109{index:02d}00000000-" + "c" * 32 for index in range(4)]
    for session_id in sessions:
        world.add_session("riya", session_id)
    client = world.as_user("riya")

    codes = [
        client.post(
            url(sessions[index % 4]), json={"reason": "other", "where": "report"}
        ).status_code
        for index in range(11)
    ]

    # Three per session at most, so only the shared limit can refuse.
    assert codes == [201] * 10 + [429]


# ------------------------------------------------------------------ privacy


def test_the_log_line_names_the_session_and_reason_only(world, caplog):
    world.add_session("riya")
    caplog.set_level(logging.INFO)

    world.as_user("riya").post(
        url(),
        json={"reason": "unsafe", "where": "live", "note": "my name is Riya Sharma"},
    )

    lines = [
        r.getMessage()
        for r in caplog.records
        if "ai_content_reported" in r.getMessage()
    ]
    assert lines == [
        f"event=ai_content_reported reason=unsafe where=live session_id={SESSION}"
    ]
    assert "Riya" not in caplog.text
    assert "riya" not in caplog.text
