import logging
from typing import Any
from uuid import uuid4

import grpc
import pytest
from apscheduler.events import EVENT_JOB_ERROR, JobExecutionEvent

from supa import _job_error_event_listener
from supa.util.timestamp import current_timestamp


class FakeRpcError(grpc.RpcError):
    """A failed call to the requester, which is what makes a job fail on its scheduler thread."""

    def details(self) -> str:
        """Return the text that the listener logs."""
        return "requester unreachable"


@pytest.mark.parametrize(
    ("job_id", "expected_level", "connection_logged", "job_name"),
    [
        pytest.param(f"ReserveJob={uuid4()}", logging.WARNING, True, "ReserveJob", id="job-of-a-connection"),
        pytest.param("HealthCheckJob", logging.ERROR, False, "HealthCheckJob", id="job-without-a-connection"),
    ],
)
def test_job_error_event_listener_logs_the_error_of_the_job(
    job_id: str, expected_level: int, connection_logged: bool, job_name: str, caplog: Any
) -> None:
    """Test that a job that failed is logged as a warning when it has a connection, and as an error when it has not."""
    event = JobExecutionEvent(EVENT_JOB_ERROR, job_id, "default", current_timestamp(), exception=FakeRpcError())

    _job_error_event_listener(event)

    [record] = [record for record in caplog.records if record.name == "supa"]
    assert record.levelno == expected_level
    assert record.msg["event"] == "requester unreachable"
    assert record.msg["job"] == job_name
    assert ("connection_id" in record.msg) == connection_logged


@pytest.mark.parametrize(
    ("job_id", "expected_level", "connection_logged", "job_name"),
    [
        pytest.param(f"ReserveJob={uuid4()}", logging.WARNING, True, "ReserveJob", id="job-of-a-connection"),
        pytest.param(
            "TopologyRefreshJob-timer",
            logging.ERROR,
            False,
            "TopologyRefreshJob-timer",
            id="job-without-a-connection",
        ),
    ],
)
def test_job_error_event_listener_logs_other_exceptions_with_traceback(
    job_id: str, expected_level: int, connection_logged: bool, job_name: str, caplog: Any
) -> None:
    """Test that a failed job with a non-gRPC exception logs its type, message, and traceback."""
    traceback = "Traceback (most recent call last): ..."
    event = JobExecutionEvent(
        EVENT_JOB_ERROR,
        job_id,
        "default",
        current_timestamp(),
        exception=RuntimeError("db down"),
        traceback=traceback,
    )

    _job_error_event_listener(event)

    [record] = [record for record in caplog.records if record.name == "supa"]
    assert record.levelno == expected_level
    assert record.msg["event"] == "RuntimeError: db down"
    assert record.msg["job"] == job_name
    assert record.msg["traceback"] == traceback
    assert ("connection_id" in record.msg) == connection_logged
