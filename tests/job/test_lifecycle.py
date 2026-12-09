import datetime
from typing import Any, Generator
from unittest.mock import MagicMock, Mock, call
from uuid import UUID

import pytest
from apscheduler.jobstores.base import JobLookupError

import tests.shared.state_machine as state_machine
from supa import settings
from supa.db.model import Connection, Notification, P2PCriteria, Reservation, Schedule, connection_to_dict
from supa.job.dataplane import AutoEndJob
from supa.job.lifecycle import HealthCheckJob, TerminateJob
from supa.util.timestamp import current_timestamp
from tests.shared.job import filter_caplog_records, set_states
from tests.shared.result import result_types


def test_terminate_job_auto_start(
    connection_id: UUID,
    connection: None,
    terminating: None,
    auto_start: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test TerminateJob to transition to Terminated and transition data plane to Deactivated."""
    terminate_job = TerminateJob(connection_id)
    terminate_job.__call__()
    assert state_machine.is_deactivated(connection_id)
    assert state_machine.is_terminated(connection_id)
    assert "Terminate reservation" in caplog.text
    assert "Cancel auto start" in caplog.text


def test_terminate_job_auto_end(
    connection_id: UUID, connection: None, terminating: None, auto_end: None, get_stub: None, caplog: Any
) -> None:
    """Test TerminateJob to transition to Terminated, add DeactivateJob and canceling AutoEndJob."""
    terminate_job = TerminateJob(connection_id)
    terminate_job.__call__()
    # assert state_machine.is_deactivating(connection_id) # FIXME need DeactivateJob monkey patch
    assert state_machine.is_terminated(connection_id)
    assert "Terminate reservation" in caplog.text
    assert "Cancel auto end" in caplog.text
    assert "Schedule deactivate" in caplog.text


def test_terminate_job_activated(
    connection_id: UUID, connection: None, terminating: None, activated: None, get_stub: None, caplog: Any
) -> None:
    """Test TerminateJob to transition to Terminated and add DeactivateJob."""
    terminate_job = TerminateJob(connection_id)
    terminate_job.__call__()
    # assert state_machine.is_deactivating(connection_id) # FIXME need DeactivateJob monkey patch
    assert state_machine.is_terminated(connection_id)
    assert "Terminate reservation" in caplog.text
    assert "Cancel auto end" not in caplog.text
    assert "Schedule deactivate" in caplog.text


def test_terminate_job_failed_twice(
    connection_id: UUID, connection: None, terminating: None, get_stub: None, monkeypatch: Any
) -> None:
    """Test TerminateJob that fails again after recovery to replace the result of its earlier run."""
    from supa.connection.error import GenericRmError
    from supa.job.shared import NsiException
    from supa.nrm.backend import BaseBackend

    def mocked_terminate(self: BaseBackend, **kwargs: Any) -> None:
        raise NsiException(GenericRmError, "Terminate failed in NRM")

    monkeypatch.setattr(BaseBackend, "terminate", mocked_terminate)

    TerminateJob(connection_id).__call__()
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminating(connection_id)
    assert result_types(connection_id) == ["Error"]


def test_terminate_job_retry_after_failure_terminates(
    connection_id: UUID, connection: None, terminating: None, get_stub: None, monkeypatch: Any
) -> None:
    """A TerminateJob that failed in the NRM leaves the reservation Terminating; a retry that succeeds terminates it."""
    from supa.connection.error import GenericRmError
    from supa.job.shared import NsiException
    from supa.nrm.backend import BaseBackend

    outcomes = iter([NsiException(GenericRmError, "Terminate failed in NRM"), None])

    def mocked_terminate(self: BaseBackend, **kwargs: Any) -> None:
        if (error := next(outcomes)) is not None:
            raise error

    monkeypatch.setattr(BaseBackend, "terminate", mocked_terminate)

    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminating(connection_id)
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    # The retry answers the same request, so its result replaces the earlier Error.
    assert result_types(connection_id) == ["TerminateConfirmed"]


def test_terminate_job_recover(connection_id: UUID, terminating: None, get_stub: None, caplog: Any) -> None:
    """Test TerminateJob to recover reservations in state Terminating."""
    terminate_job = TerminateJob(connection_id)
    job_list = terminate_job.recover()
    assert len(job_list) == 1
    assert job_list[0].connection_id == connection_id
    assert state_machine.is_terminating(connection_id)
    msgs = [
        logrecord.msg
        for logrecord in caplog.records
        if "job" in logrecord.msg and logrecord.msg["job"] == "TerminateJob"
    ]
    assert len(msgs) == 1
    assert msgs[0]["connection_id"] == str(connection_id)
    assert msgs[0]["event"] == "Recovering job"


def test_terminate_job_trigger(connection_id: UUID, caplog: Any) -> None:
    """Test TerminateJob to return trigger to run immediately."""
    terminate_job = TerminateJob(connection_id)
    job_trigger = terminate_job.trigger()
    assert current_timestamp() - job_trigger.run_date < datetime.timedelta(seconds=5)  # more or less now


def notification_count(connection_id: UUID) -> int:
    """Return the number of notifications registered for a connection."""
    from supa.db.session import db_session

    with db_session() as session:
        return int(session.query(Notification).filter(Notification.connection_id == connection_id).count())


def test_health_check_job_healthy_activated(
    connection_id: UUID, connection: None, provisioned: None, activated: None, caplog: Any
) -> None:
    """Test HealthCheckJob to verify one healthy activated connection."""
    health_check_job = HealthCheckJob()
    health_check_job.__call__()
    records = filter_caplog_records(caplog, "event", "Connection health check")
    assert len(records) == 1
    assert records[0].msg["job"] == "HealthCheckJob"
    records = filter_caplog_records(caplog, "event", "Health check resources in NRM")
    assert len(records) == 1
    assert records[0].msg["backend"] == "no-op"
    assert records[0].msg["primitive"] == "health_check"
    assert records[0].msg["connection_id"] == str(connection_id)


def test_health_check_job_healthy_auto_end(
    connection_id: UUID, connection: None, provisioned: None, auto_end: None, caplog: Any
) -> None:
    """Test HealthCheckJob to verify one healthy auto end connection."""
    health_check_job = HealthCheckJob()
    health_check_job.__call__()
    records = filter_caplog_records(caplog, "event", "Connection health check")
    assert len(records) == 1
    assert records[0].msg["job"] == "HealthCheckJob"
    records = filter_caplog_records(caplog, "event", "Health check resources in NRM")
    assert len(records) == 1
    assert records[0].msg["backend"] == "no-op"
    assert records[0].msg["primitive"] == "health_check"
    assert records[0].msg["connection_id"] == str(connection_id)


@pytest.mark.parametrize("data_plane", ["activated", "auto_end"])
def test_health_check_job_unhealthy(
    connection_id: UUID,
    connection: None,
    provisioned: None,
    data_plane: str,
    scheduler: MagicMock,
    caplog: Any,
    monkeypatch: Any,
    get_stub: None,
    request: pytest.FixtureRequest,
) -> None:
    """Test HealthCheckJob for one unhealthy connection, with the data plane activated or in auto end.

    The AutoEndJob of a connection in auto end is removed, so that it does not run for the failed connection.
    """
    from supa.nrm.backend import BaseBackend

    request.getfixturevalue(data_plane)

    def mocked_health_check(
        self: HealthCheckJob,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> bool:
        return False

    monkeypatch.setattr(BaseBackend, "health_check", mocked_health_check)

    health_check_job = HealthCheckJob()
    health_check_job.__call__()
    records = filter_caplog_records(caplog, "event", "Connection health check")
    assert len(records) == 1
    assert records[0].msg["job"] == "HealthCheckJob"
    records = filter_caplog_records(caplog, "event", "State transition")
    assert len(records) == 2
    assert records[0].msg["fsm"] == "LifecycleStateMachine"
    assert records[0].msg["to_state"] == "Failed"
    assert records[0].msg["connection_id"] == str(connection_id)
    assert records[1].msg["fsm"] == "DataPlaneStateMachine"
    assert records[1].msg["to_state"] == "Unhealthy"
    assert records[1].msg["connection_id"] == str(connection_id)
    assert notification_count(connection_id) == 1
    expected_calls = [call(job_id=AutoEndJob(connection_id).job_id)] if data_plane == "auto_end" else []
    assert scheduler.remove_job.call_args_list == expected_calls


def test_health_check_job_unhealthy_auto_end_job_already_ran(
    connection_id: UUID,
    connection: None,
    provisioned: None,
    auto_end: None,
    scheduler: MagicMock,
    monkeypatch: Any,
    get_stub: None,
) -> None:
    """Test HealthCheckJob still fails the connection and sends the errorEvent when the AutoEndJob is already gone."""
    from supa.nrm.backend import BaseBackend

    scheduler.remove_job.side_effect = JobLookupError(AutoEndJob(connection_id).job_id)
    monkeypatch.setattr(BaseBackend, "health_check", lambda self, **kwargs: False)

    HealthCheckJob().__call__()

    assert state_machine.is_failed(connection_id) and state_machine.is_unhealthy(connection_id)
    assert notification_count(connection_id) == 1


def test_health_check_job_unexpected_error_activated(
    connection_id: UUID,
    connection: None,
    provisioned: None,
    activated: None,
    caplog: Any,
    monkeypatch: Any,
    get_stub: None,
) -> None:
    """Test HealthCheckJob for one verify connection with an unexpected error."""
    from supa.nrm.backend import BaseBackend

    def mocked_health_check(
        self: HealthCheckJob,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> bool:
        raise Exception

    monkeypatch.setattr(BaseBackend, "health_check", mocked_health_check)

    health_check_job = HealthCheckJob()
    health_check_job.__call__()
    records = filter_caplog_records(caplog, "event", "Connection health check")
    assert len(records) == 1
    assert records[0].levelname == "DEBUG"
    assert records[0].msg["job"] == "HealthCheckJob"
    records = filter_caplog_records(caplog, "event", "Unexpected error occurred.")
    assert len(records) == 1
    assert records[0].msg["job"] == "HealthCheckJob"
    records = filter_caplog_records(caplog, "event", "Error getting connection health from NRM")
    assert len(records) == 1
    assert records[0].msg["job"] == "HealthCheckJob"
    assert records[0].msg["connection_id"] == str(connection_id)


@pytest.mark.parametrize(
    "lifecycle_state, data_plane_state",
    [
        pytest.param("TERMINATING", "ACTIVATED", id="terminate-requested"),
        pytest.param("TERMINATED", "DEACTIVATED", id="terminated"),
        pytest.param("PASSED_END_TIME", "DEACTIVATING", id="end-time-reached"),
        pytest.param("CREATED", "DEACTIVATED", id="deactivated"),
        pytest.param("FAILED", "UNHEALTHY", id="failed"),
    ],
)
def test_health_check_job_connection_ended_during_run(
    connection_id: UUID,
    connection: None,
    provisioned: None,
    activated: None,
    lifecycle_state: str,
    data_plane_state: str,
    caplog: Any,
    monkeypatch: Any,
    get_stub: None,
) -> None:
    """Test HealthCheckJob skips a connection that ended after the list was read, and does not raise."""
    from supa.db.session import db_session
    from supa.nrm.backend import BaseBackend

    def mocked_health_check(self: BaseBackend, connection_id: UUID, **kwargs: Any) -> bool:
        """End the connection before reporting its circuit gone."""
        set_states(connection_id, lifecycle_state=lifecycle_state, data_plane_state=data_plane_state)
        return False

    monkeypatch.setattr(BaseBackend, "health_check", mocked_health_check)

    HealthCheckJob().__call__()

    records = filter_caplog_records(caplog, "event", "Connection no longer active, not failed")
    assert len(records) == 1
    assert records[0].levelname == "INFO"
    assert records[0].msg["job"] == "HealthCheckJob"
    assert records[0].msg["connection_id"] == str(connection_id)
    assert records[0].msg["lifecycle_state"] == lifecycle_state
    assert records[0].msg["data_plane_state"] == data_plane_state
    assert filter_caplog_records(caplog, "event", "State transition") == []
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        assert reservation.lifecycle_state == lifecycle_state
        assert reservation.data_plane_state == data_plane_state
    assert notification_count(connection_id) == 0


@pytest.fixture
def second_connection_id(
    connection_id: UUID, connection: None, provisioned: None, activated: None
) -> Generator[UUID, None, None]:
    """Add a second connection next to connection_id, provisioned and activated like the first."""
    from supa.db.session import db_session

    reservation_fields = ("protocol_version", "requester_nsa", "provider_nsa", "reply_to", "global_reservation_id")
    state_fields = ("version", "lifecycle_state", "provision_state", "data_plane_state")
    criteria_fields = (
        "version bandwidth symmetric src_domain src_topology src_stp_id src_vlans src_selected_vlan "
        "dst_domain dst_topology dst_stp_id dst_vlans dst_selected_vlan"
    ).split()

    with db_session() as session:
        original = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        second = Reservation(
            **{name: getattr(original, name) for name in reservation_fields + state_fields},
            description="reservation 2",
            last_modified=current_timestamp(),
        )
        second.schedules.extend(
            Schedule(version=schedule.version, start_time=schedule.start_time, end_time=schedule.end_time)
            for schedule in original.schedules
        )
        second.p2p_criteria_list.append(
            P2PCriteria(**{name: getattr(original.p2p_criteria, name) for name in criteria_fields})
        )
        session.add(second)
        session.flush()  # let db generate connection_id
        second_id = second.connection_id
        original_connection = session.query(Connection).filter(Connection.connection_id == connection_id).one()
        session.add(
            Connection(**{**connection_to_dict(original_connection), "connection_id": second_id, "circuit_id": None})
        )

    yield second_id

    with db_session() as session:
        session.delete(session.query(Reservation).filter(Reservation.connection_id == second_id).one())


def test_health_check_job_continues_after_connection_ended_during_run(
    connection_id: UUID, second_connection_id: UUID, monkeypatch: Any, get_stub: None
) -> None:
    """Test HealthCheckJob fails the unhealthy connection that is checked after one that ended during the run."""
    from supa.nrm.backend import BaseBackend

    ended_id = connection_id

    def mocked_health_check(self: BaseBackend, connection_id: UUID, **kwargs: Any) -> bool:
        """Terminate the first connection before reporting its circuit gone, report the second one gone as well."""
        if connection_id == ended_id:
            set_states(connection_id, lifecycle_state="TERMINATING")
        return False

    monkeypatch.setattr(BaseBackend, "health_check", mocked_health_check)

    HealthCheckJob().__call__()

    assert state_machine.is_terminating(ended_id) and state_machine.is_activated(ended_id)
    assert state_machine.is_failed(second_connection_id) and state_machine.is_unhealthy(second_connection_id)
    assert notification_count(ended_id) == 0
    assert notification_count(second_connection_id) == 1


def test_health_check_job_continues_after_force_end_failed(
    connection_id: UUID, second_connection_id: UUID, caplog: Any, monkeypatch: Any
) -> None:
    """Test HealthCheckJob force ends the next connection after the errorEvent of one could not be sent."""
    from supa.connection import requester
    from supa.nrm.backend import BaseBackend

    monkeypatch.setattr(requester, "get_stub", Mock(side_effect=RuntimeError("requester unreachable")))
    monkeypatch.setattr(BaseBackend, "health_check", lambda self, **kwargs: False)

    HealthCheckJob().__call__()

    records = filter_caplog_records(caplog, "event", "Force end of connection failed")
    assert {record.msg["connection_id"] for record in records} == {str(connection_id), str(second_connection_id)}
    assert state_machine.is_failed(connection_id) and state_machine.is_unhealthy(connection_id)
    assert state_machine.is_failed(second_connection_id) and state_machine.is_unhealthy(second_connection_id)


def test_health_check_job_recover(connection_id: UUID, provisioned: None, activated: None) -> None:
    """Test HealthCheckJob to recover zero jobs."""
    health_check_job = HealthCheckJob()
    job_list = health_check_job.recover()
    assert len(job_list) == 0


def test_health_check_job_trigger(caplog: Any) -> None:
    """Test TerminateJob to return trigger to run immediately."""
    health_check_job = HealthCheckJob()
    job_trigger = health_check_job.trigger()
    assert job_trigger.interval.seconds == settings.backend_health_check_interval
    assert job_trigger.timezone == datetime.timezone.utc
    assert job_trigger.end_date is None
    assert current_timestamp() + datetime.timedelta(
        seconds=settings.backend_health_check_interval
    ) - job_trigger.start_date < datetime.timedelta(seconds=5)  # with a marging of 5 seconds


@pytest.mark.parametrize("data_plane", ["auto_start", "auto_end"])
def test_terminate_job_auto_job_already_dispatched(
    connection_id: UUID,
    connection: None,
    terminating: None,
    data_plane: str,
    scheduler: MagicMock,
    get_stub: None,
    request: pytest.FixtureRequest,
) -> None:
    """Test TerminateJob still terminates when the AutoStartJob or AutoEndJob is gone from the scheduler.

    The scheduler drops a job when it dispatches it, before the job has changed the data plane state.
    """
    request.getfixturevalue(data_plane)
    scheduler.remove_job.side_effect = JobLookupError("job")

    TerminateJob(connection_id).__call__()

    assert state_machine.is_terminated(connection_id)
    assert result_types(connection_id) == ["TerminateConfirmed"]
