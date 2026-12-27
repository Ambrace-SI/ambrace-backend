"""How a report's writer is started, and the worker function that writes it."""

import asyncio
import datetime
import json
import logging

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from app import report_worker
from app.api import deps
from app.core.config import settings
from app.db import database
from app.db.models import utc_now
from app.db.session_repository import SessionRepository
from app.db.transcript_repository import TranscriptRepository
from app.interfaces.report_starter import ReportStartFailed
from app.services.report_starters import (
    InProcessReportStarter,
    LambdaReportStarter,
    NoReportStarter,
)
from app.services.viva_feedback_service import QUEUED_LEASE
from tests.test_viva_feedback_service import (
    REPORT,
    TRANSCRIPT,
    FakeEvaluator,
    concluded,
)

LEASE = datetime.datetime(2026, 12, 27, 9, 30, 15, 123456, tzinfo=datetime.UTC)


class StubLambda:
    """Stands in for the boto3 Lambda client."""

    def __init__(self, status_code=202, error=None):
        self.status_code = status_code
        self.error = error
        self.calls: list[dict] = []

    def invoke(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"StatusCode": self.status_code}


def test_the_lambda_starter_sends_ids_and_the_lease_only():
    client = StubLambda()
    starter = LambdaReportStarter("ambrace-test-report-worker", client)

    asyncio.run(starter.start("owner", "viva-1", LEASE))

    (call,) = client.calls
    assert call["FunctionName"] == "ambrace-test-report-worker"
    assert call["InvocationType"] == "Event"
    payload = json.loads(call["Payload"])
    assert set(payload) == {"user_id", "session_id", "lease"}
    assert payload["user_id"] == "owner"
    assert payload["session_id"] == "viva-1"
    assert datetime.datetime.fromisoformat(payload["lease"]) == LEASE


def test_the_lambda_starter_raises_when_the_invoke_is_refused():
    denied = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "private words"}},
        "Invoke",
    )
    for client in (StubLambda(error=denied), StubLambda(status_code=500)):
        starter = LambdaReportStarter("ambrace-test-report-worker", client)
        with pytest.raises(ReportStartFailed) as raised:
            asyncio.run(starter.start("owner", "viva-1", LEASE))
        assert "private words" not in str(raised.value)


def test_on_lambda_without_a_worker_the_starter_refuses(monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "ambrace-test-api")
    monkeypatch.setattr(settings, "REPORT_WORKER_FUNCTION", "")

    starter = deps.get_report_starter()

    assert isinstance(starter, NoReportStarter)
    with pytest.raises(ReportStartFailed):
        asyncio.run(starter.start("owner", "viva-1", LEASE))


def test_with_a_worker_configured_the_starter_invokes_it(monkeypatch):
    client = StubLambda()
    monkeypatch.setattr(settings, "REPORT_WORKER_FUNCTION", "ambrace-test-worker")
    monkeypatch.setattr(deps, "_lambda_client", lambda: client)

    starter = deps.get_report_starter()
    asyncio.run(starter.start("owner", "viva-1", LEASE))

    assert isinstance(starter, LambdaReportStarter)
    assert client.calls[0]["FunctionName"] == "ambrace-test-worker"


def test_off_lambda_without_a_worker_the_starter_runs_in_process(monkeypatch):
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setattr(settings, "REPORT_WORKER_FUNCTION", "")

    assert isinstance(deps.get_report_starter(), InProcessReportStarter)


def test_the_in_process_starter_runs_the_write():
    received = []

    async def write(session_id, user_id, lease):
        received.append((session_id, user_id, lease))

    async def exercise():
        starter = InProcessReportStarter(write)
        await starter.start("owner", "viva-1", LEASE)
        assert received == []  # Scheduled, not awaited by `start`.
        assert len(starter.tasks) == 1
        await asyncio.gather(*starter.tasks)
        await asyncio.sleep(0)
        assert not starter.tasks

    asyncio.run(exercise())

    assert received == [("viva-1", "owner", LEASE)]


def test_the_in_process_starter_survives_a_write_that_raises():
    async def write(session_id, user_id, lease):
        raise RuntimeError("private words")

    async def exercise():
        starter = InProcessReportStarter(write)
        await starter.start("owner", "viva-1", LEASE)
        await asyncio.gather(*starter.tasks)

    asyncio.run(exercise())


@pytest.fixture
def table(monkeypatch):
    """The sessions table the worker itself would open, on moto."""
    monkeypatch.setattr(settings, "DYNAMODB_ENDPOINT_URL", None)
    monkeypatch.setattr(settings, "MEMORY_TABLE_NAME", None)
    database.get_repository.cache_clear()
    with mock_aws():
        client = boto3.client("dynamodb", region_name=settings.AWS_REGION)
        client.create_table(
            TableName=settings.DYNAMODB_TABLE_NAME,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            ProvisionedThroughput={"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
        )
        yield SessionRepository(client, settings.DYNAMODB_TABLE_NAME)
        client.close()
        database.get_repository.cache_clear()


def test_the_handler_writes_the_report_end_to_end(table, monkeypatch):
    evaluator = FakeEvaluator()
    monkeypatch.setattr(deps, "get_evaluator", lambda: evaluator)
    lease = utc_now() + QUEUED_LEASE
    viva = concluded(feedback_lease_until=lease)

    async def arrange():
        await table.create_session(viva)
        await TranscriptRepository(table.client, table.table_name).save(
            "owner", viva.id, TRANSCRIPT
        )

    asyncio.run(arrange())
    # Through JSON, as Lambda delivers it.
    event = json.loads(
        json.dumps(
            {"user_id": "owner", "session_id": viva.id, "lease": lease.isoformat()}
        )
    )

    assert report_worker.handler(event, None) is None

    stored = asyncio.run(table.get_session_for_user("owner", viva.id))
    assert stored.feedback is not None
    assert stored.feedback.overview == REPORT.overview
    assert stored.feedback_lease_until is None
    assert len(evaluator.inputs) == 1


def test_the_handler_ignores_a_start_with_another_lease(table, monkeypatch):
    evaluator = FakeEvaluator()
    monkeypatch.setattr(deps, "get_evaluator", lambda: evaluator)
    lease = utc_now() + QUEUED_LEASE
    viva = concluded(feedback_lease_until=lease)
    asyncio.run(table.create_session(viva))
    stale = lease - datetime.timedelta(seconds=30)

    report_worker.handler(
        {"user_id": "owner", "session_id": viva.id, "lease": stale.isoformat()}, None
    )

    stored = asyncio.run(table.get_session_for_user("owner", viva.id))
    assert stored.feedback is None
    assert stored.feedback_lease_until == lease
    assert evaluator.inputs == []


@pytest.mark.parametrize(
    "event",
    [
        {"session_id": 1},
        {},
        None,
        "not an object",
        {"user_id": "owner", "session_id": "viva-1"},
        {"user_id": "owner", "session_id": "viva-1", "lease": "soon"},
        {"user_id": "owner", "session_id": "viva-1", "lease": 5},
        {"user_id": "", "session_id": "viva-1", "lease": LEASE.isoformat()},
        # No timezone: it could never equal a stored lease.
        {"user_id": "owner", "session_id": "viva-1", "lease": "2026-12-27T09:30:15"},
    ],
)
def test_the_handler_drops_a_malformed_event(event, monkeypatch, caplog):
    async def never(*args):
        raise AssertionError("a malformed event must not reach the service")

    monkeypatch.setattr(deps, "build_feedback_service", never)

    with caplog.at_level("ERROR"):
        assert report_worker.handler(event, None) is None

    assert "event=report_worker_bad_event" in caplog.text
    assert "owner" not in caplog.text
    assert "viva-1" not in caplog.text


def test_the_handler_does_not_raise_when_the_service_cannot_be_built(
    monkeypatch, caplog
):
    async def broken(starter):
        raise RuntimeError("private words")

    monkeypatch.setattr(deps, "build_feedback_service", broken)
    event = {"user_id": "owner", "session_id": "viva-1", "lease": LEASE.isoformat()}

    with caplog.at_level("ERROR"):
        assert report_worker.handler(event, None) is None

    assert "event=report_worker_failed error_type=RuntimeError" in caplog.text
    assert "private words" not in caplog.text


def test_only_the_worker_side_service_builds_an_evaluator(table, monkeypatch):
    built = 0

    def counting():
        nonlocal built
        built += 1
        return FakeEvaluator()

    monkeypatch.setattr(deps, "get_evaluator", counting)

    # A request reports a state or starts the worker; it never evaluates.
    for_api = asyncio.run(deps.build_feedback_service(NoReportStarter()))
    assert for_api.evaluator is None
    assert built == 0

    for_worker = asyncio.run(deps.build_feedback_service(None))
    assert for_worker.evaluator is not None
    assert built == 1


def test_a_model_setting_that_cannot_build_an_evaluator_is_a_failed_run(
    table, monkeypatch, caplog
):
    # Not a report left queued: every later call would start the worker again.
    def broken():
        raise ValueError("a setting, quoted")

    monkeypatch.setattr(deps, "get_evaluator", broken)
    lease = utc_now() + QUEUED_LEASE
    viva = concluded(feedback_lease_until=lease)
    asyncio.run(table.create_session(viva))
    event = {"user_id": "owner", "session_id": viva.id, "lease": lease.isoformat()}

    with caplog.at_level(logging.ERROR):
        assert report_worker.handler(event, None) is None

    stored = asyncio.run(table.get_session_for_user("owner", viva.id))
    assert stored.feedback is None
    assert stored.feedback_lease_until is None
    assert stored.feedback_failed_at is not None
    assert "event=evaluator_unavailable error_type=ValueError" in caplog.text
    assert "quoted" not in caplog.text
