from datetime import timedelta
from typing import Any, Generator
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from apscheduler.jobstores.base import JobLookupError

import tests.shared.state_machine as state_machine
from supa.connection.error import GenericRmError
from supa.db.model import Connection, Reservation
from supa.db.session import db_session
from supa.job.reserve import ReserveAbortJob, ReserveCommitJob, ReserveJob, ReserveTimeoutJob, _select_vlans
from supa.job.shared import NsiException
from supa.util.timestamp import current_timestamp
from supa.util.vlan import VlanRanges
from tests.shared.result import error_ids


def test_reserve_job_reserve_confirmed(connection_id: UUID, reserve_checking: None, get_stub: None) -> None:
    """Test ReserveJob to transition to ReserveHeld."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert state_machine.is_reserve_held(connection_id)


def test_reserve_job_reserve_failed_src_stp_id_equals_dst_stp_id(
    connection_id: UUID,
    reserve_checking: None,
    src_stp_id_equals_dst_stp_id: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when src_stp_id is equal to dst_stp_id."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_unknown_stp_id(
    connection_id: UUID,
    reserve_checking: None,
    unknown_stp_id: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when one of the STP's is unknown."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_disabled_stp_id(
    connection_id: UUID,
    reserve_checking: None,
    disabled_stp: Generator,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when one of the ports is disabled."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_unknown_domain_stp_id(
    connection_id: UUID,
    reserve_checking: None,
    unknown_domain_stp_id: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when dst_domain is unknown."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_unknown_topology_stp_id(
    connection_id: UUID,
    reserve_checking: None,
    unknown_topology_stp_id: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when dst_topology is unknown."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_empty_vlans_stp_id(
    connection_id: UUID,
    reserve_checking: None,
    empty_vlans_stp_id: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when dst_vlans is empty."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_to_much_bandwidth(
    connection_id: UUID,
    reserve_checking: None,
    to_much_bandwidth: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when requested bandwidth is not available."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_no_matching_vlan(
    connection_id: UUID,
    reserve_checking: None,
    no_matching_vlan: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when requested vlan is not available."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_reserve_failed_all_vlans_in_use(
    connection_id: UUID,
    reserve_checking: None,
    all_vlans_in_use: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveJob to transition to ReserveFailed when port has no available vlans."""
    reserve_job = ReserveJob(connection_id)
    reserve_job.__call__()
    assert "Reservation failed" in caplog.text
    assert state_machine.is_reserve_failed(connection_id)


def test_reserve_job_stp_resources_in_use_reserve_held_not_terminated(
    connection_id: UUID,
    reserve_held: None,
) -> None:
    """Test reserve job flags vlans in use when held by other reservation."""
    reserve_job = ReserveJob(connection_id)
    with db_session() as session:
        ports = reserve_job._stp_resources_in_use(session)
    assert len(ports) == 2
    assert 1783 in ports["port1"].vlans
    assert 1783 in ports["port2"].vlans


def test_reserve_job_stp_resources_in_use_reserve_held_terminated(
    connection_id: UUID,
    reserve_held: None,
    terminated: None,
) -> None:
    """Test reserve job flags vlans in use when held and terminated by other reservation."""
    reserve_job = ReserveJob(connection_id)
    with db_session() as session:
        ports = reserve_job._stp_resources_in_use(session)
    assert len(ports) == 0


def test_reserve_job_stp_resources_in_use_reserve_failed_not_terminated(
    connection_id: UUID,
    reserve_failed: None,
) -> None:
    """Test reserve job flags vlans as free when other reserve failed."""
    reserve_job = ReserveJob(connection_id)
    with db_session() as session:
        ports = reserve_job._stp_resources_in_use(session)
    assert len(ports) == 0


def test_reserve_job_stp_resources_in_use_released_not_terminated(
    connection_id: UUID,
    released: None,
) -> None:
    """Test reserve job flags vlans in use when other reservation is released but not terminated."""
    reserve_job = ReserveJob(connection_id)
    with db_session() as session:
        ports = reserve_job._stp_resources_in_use(session)
    assert len(ports) == 2
    assert 1783 in ports["port1"].vlans
    assert 1783 in ports["port2"].vlans


def test_reserve_job_stp_resources_in_use_provisioned_passed_end_time(
    connection_id: UUID,
    provisioned: None,
    passed_end_time: None,
) -> None:
    """Test reserve job flags vlans as free when other reservation is is passed end time."""
    reserve_job = ReserveJob(connection_id)
    with db_session() as session:
        ports = reserve_job._stp_resources_in_use(session)
    assert len(ports) == 0


@pytest.mark.parametrize(
    ("src_vlans", "dst_vlans", "allowed"),
    [
        pytest.param("100", "100", {(100, 100)}, id="same-single"),
        pytest.param("100", "90-110", {(100, 100)}, id="src-single-in-dst"),
        pytest.param("90-110", "100", {(100, 100)}, id="dst-single-in-src"),
        pytest.param("100-102", "101-105", {(101, 101), (102, 102)}, id="overlapping-ranges"),
        pytest.param("100", "200-201", {(100, 200), (100, 201)}, id="disjoint"),
    ],
)
def test_select_vlans(src_vlans: str, dst_vlans: str, allowed: set[tuple[int, int]]) -> None:
    """``_select_vlans`` uses one VLAN on both ends when both have it, else one VLAN from each end."""
    assert _select_vlans(VlanRanges(src_vlans), VlanRanges(dst_vlans)) in allowed


def test_reserve_job_selects_same_vlan(connection_id: UUID, reserve_checking: None, get_stub: None) -> None:
    """ReserveJob selects the same VLAN on both STPs when both request a range."""
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        reservation.p2p_criteria.src_vlans = "1779-1799"
        reservation.p2p_criteria.dst_vlans = "1779-1799"
    ReserveJob(connection_id).__call__()
    assert state_machine.is_reserve_held(connection_id)
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        assert reservation.p2p_criteria.src_selected_vlan == reservation.p2p_criteria.dst_selected_vlan


def test_reserve_job_recover(connection_id: UUID, reserve_checking: None, get_stub: None, caplog: Any) -> None:
    """Test ReserveJob to recover reservations in state ReserveChecking."""
    reserve_job = ReserveJob(connection_id)
    job_list = reserve_job.recover()
    assert len(job_list) == 1
    assert job_list[0].connection_id == connection_id
    assert state_machine.is_reserve_checking(connection_id)
    msgs = [
        logrecord.msg for logrecord in caplog.records if "job" in logrecord.msg and logrecord.msg["job"] == "ReserveJob"
    ]
    assert len(msgs) == 1
    assert msgs[0]["connection_id"] == str(connection_id)
    assert msgs[0]["event"] == "Recovering job"


def test_reserve_job_trigger(connection_id: UUID, caplog: Any) -> None:
    """Test ReserveJob to return trigger to run immediately."""
    reserve_job = ReserveJob(connection_id)
    job_trigger = reserve_job.trigger()
    assert current_timestamp() - job_trigger.run_date < timedelta(seconds=5)  # more or less now


#
# TODO rewrite test to check correct reservation timeout handling
#
# def test_reserve_commit_job_invalid_transition(caplog: Any, connection_id: UUID, reserve_held: None) -> None:
#     """Test ReserveCommitJob to detect an invalid transition.
#
#     Verify that a ReserveCommitJob will detect an invalid transition
#     when the reservation reserve state machine is not in state ReserveCommitting.
#     """
#     reserve_commit_job = ReserveCommitJob(connection_id)
#     caplog.clear()
#     reserve_commit_job.__call__()
#     assert "Cannot commit reservation" in caplog.text
#
#     # verify that reservation is still in state ReserveHeld
#     with db_session() as session:
#         reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
#         assert reservation.reservation_state == ReservationStateMachine.ReserveHeld.value


def test_reserve_commit_job_reserve_commit_confirmed(
    connection_id: UUID, connection: None, reserve_committing: None, get_stub: None
) -> None:
    """Test ReserveCommitJob to transition to ReserveStart.

    Verify (see fake_servicer) that a ReserveCommitJob will
    transition the reserve state machine to state ReserveStart when in state ReserveCommitting.
    """
    reserve_commit_job = ReserveCommitJob(connection_id)
    reserve_commit_job.__call__()
    assert state_machine.is_reserve_start(connection_id)


def test_reserve_commit_modified_start_time(
    connection_id: UUID,
    connection: None,
    reserve_committing: None,
    modified_start_time: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveCommitJob to reschedule AutoStartJob when start time is modified.

    Verify (see fake_servicer) that a ReserveCommitJob will
    ......
    """
    reserve_commit_job = ReserveCommitJob(connection_id)
    reserve_commit_job.__call__()
    assert state_machine.is_reserve_start(connection_id)
    assert "Reschedule auto start" in caplog.text


def test_reserve_commit_modified_no_end_time(
    connection_id: UUID,
    connection: None,
    reserve_committing: None,
    modified_no_end_time: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveCommitJob to reschedule AutoStartJob when start time is modified.

    Verify (see fake_servicer) that a ReserveCommitJob will
    transition reservation state machine to ReserveStart,
    and transition data plane state machine from AutoEnd to Activated,
    and that the previous auto end job is canceled.
    """
    reserve_commit_job = ReserveCommitJob(connection_id)
    reserve_commit_job.__call__()
    assert state_machine.is_reserve_start(connection_id)
    assert state_machine.is_activated(connection_id)
    assert "Cancel previous auto end" in caplog.text


def test_reserve_commit_modified_set_end_time(
    connection_id: UUID,
    connection: None,
    reserve_committing: None,
    modified_end_time: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveCommitJob to schedule AutoEndJob when end time is set on connection without end time.

    Verify (see fake_servicer) that a ReserveCommitJob will
    transition reservation state machine to ReserveStart,
    and transition data plane state machine from Activated to AutoEnd,
    and that a auto end job is scheduled.
    """
    reserve_commit_job = ReserveCommitJob(connection_id)
    reserve_commit_job.__call__()
    assert state_machine.is_reserve_start(connection_id)
    assert state_machine.is_auto_end(connection_id)
    assert "Schedule new auto end" in caplog.text


def test_reserve_commit_modified_change_bandwidth(
    connection_id: UUID,
    connection: None,
    reserve_committing: None,
    modified_bandwidth: None,
    get_stub: None,
    caplog: Any,
) -> None:
    """Test ReserveCommitJob to call modify() on backend of activated connection without end time.

    Verify (see fake_servicer) that a ReserveCommitJob will
    transition reservation state machine to ReserveStart,
    and that modify() is called on the backend.
    """
    reserve_commit_job = ReserveCommitJob(connection_id)
    reserve_commit_job.__call__()
    assert state_machine.is_reserve_start(connection_id)
    assert state_machine.is_activated(connection_id)
    assert "modify bandwidth on connection" in caplog.text
    assert "Modify resources in NRM" in caplog.text


def test_reserve_commit_job_recover(connection_id: UUID, reserve_committing: None, get_stub: None, caplog: Any) -> None:
    """Test ReserveCommitJob to recover reservations in state ReserveCommitting."""
    reserve_commit_job = ReserveCommitJob(connection_id)
    job_list = reserve_commit_job.recover()
    assert len(job_list) == 1
    assert job_list[0].connection_id == connection_id
    assert state_machine.is_reserve_committing(connection_id)
    msgs = [
        logrecord.msg
        for logrecord in caplog.records
        if "job" in logrecord.msg and logrecord.msg["job"] == "ReserveCommitJob"
    ]
    assert len(msgs) == 1
    assert msgs[0]["connection_id"] == str(connection_id)
    assert msgs[0]["event"] == "Recovering job"


def test_reserve_commit_job_trigger(connection_id: UUID, caplog: Any) -> None:
    """Test ReserveCommitJob to return trigger to run immediately."""
    reserve_commit_job = ReserveCommitJob(connection_id)
    job_trigger = reserve_commit_job.trigger()
    assert current_timestamp() - job_trigger.run_date < timedelta(seconds=5)  # more or less now


def test_reserve_abort_job_reserve_abort_confirmed(
    connection_id: UUID,
    connection_id_modified: None,
    connection: None,
    connection_modified: None,
    reserve_aborting: None,
    get_stub: None,
) -> None:
    """Test ReserveAbortJob to transition to ReserveStart.

    Verify that a ReserveAbortJob will transition the reserve state machine
    to state ReserveStart when in state ReserveAborting. Also Check that
    the return to the previous version of the reservation.
    """
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        connection_from_db = session.query(Connection).filter(Connection.connection_id == connection_id).one()
        assert len(reservation.p2p_criteria_list) == 2
        assert len(reservation.schedules) == 2
        assert reservation.version == 1
        assert connection_from_db.bandwidth == reservation.p2p_criteria.bandwidth
        assert connection_from_db.bandwidth == 20
    reserve_abort_job = ReserveAbortJob(connection_id)
    reserve_abort_job.__call__()
    assert state_machine.is_reserve_start(connection_id)
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        connection_from_db = session.query(Connection).filter(Connection.connection_id == connection_id).one()
        assert len(reservation.p2p_criteria_list) == 1
        assert len(reservation.schedules) == 1
        assert reservation.version == 0
        assert connection_from_db.bandwidth == reservation.p2p_criteria.bandwidth
        assert connection_from_db.bandwidth == 10


def test_reserve_abort_job_initial_reserve_request(
    connection_id: UUID,
    connection: None,
    reserve_aborting: None,
    get_stub: None,
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ReserveAbortJob to answer with an Error, without calling the backend, when there is only one version.

    The server refuses to schedule an abort of an initial reserve request, so the job should not get here.
    """
    reserve_abort = MagicMock()
    monkeypatch.setattr("supa.nrm.backend.BaseBackend.reserve_abort", reserve_abort)

    ReserveAbortJob(connection_id).__call__()
    reserve_abort.assert_not_called()
    assert "cannot abort an initial reserve request" in caplog.text
    assert state_machine.is_reserve_aborting(connection_id)
    assert error_ids(connection_id) == ["00201"]
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        assert len(reservation.p2p_criteria_list) == 1
        assert reservation.version == 0


@pytest.mark.parametrize(
    ("error", "error_id"),
    [
        pytest.param(NsiException(GenericRmError, "Reserve abort failed in NRM"), "00800", id="nsi-exception"),
        pytest.param(RuntimeError("unexpected"), "00500", id="unexpected-exception"),
    ],
)
def test_reserve_abort_job_backend_failure(
    connection_id: UUID,
    connection_id_modified: None,
    connection: None,
    reserve_aborting: None,
    get_stub: None,
    error: Exception,
    error_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ReserveAbortJob to answer with an Error and to leave the reservation as it was when the backend fails."""
    monkeypatch.setattr("supa.nrm.backend.BaseBackend.reserve_abort", MagicMock(side_effect=error))

    ReserveAbortJob(connection_id).__call__()
    assert state_machine.is_reserve_aborting(connection_id)
    assert error_ids(connection_id) == [error_id]
    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        assert len(reservation.p2p_criteria_list) == 2
        assert reservation.version == 1


def test_reserve_abort_job_stores_the_circuit_id_of_the_backend(
    connection_id: UUID,
    connection_id_modified: None,
    connection: None,
    reserve_aborting: None,
    get_stub: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test ReserveAbortJob to store the circuit id that the backend returns."""
    monkeypatch.setattr("supa.nrm.backend.BaseBackend.reserve_abort", MagicMock(return_value="circuit-1"))

    ReserveAbortJob(connection_id).__call__()
    assert state_machine.is_reserve_start(connection_id)
    with db_session() as session:
        connection_from_db = session.query(Connection).filter(Connection.connection_id == connection_id).one()
        assert connection_from_db.circuit_id == "circuit-1"


def test_reserve_abort_job_recover(connection_id: UUID, reserve_aborting: None, get_stub: None, caplog: Any) -> None:
    """Test ReserveAbortJob to recover reservations in state ReserveAborting."""
    reserve_abort_job = ReserveAbortJob(connection_id)
    job_list = reserve_abort_job.recover()
    assert len(job_list) == 1
    assert job_list[0].connection_id == connection_id
    assert state_machine.is_reserve_aborting(connection_id)
    msgs = [
        logrecord.msg
        for logrecord in caplog.records
        if "job" in logrecord.msg and logrecord.msg["job"] == "ReserveAbortJob"
    ]
    assert len(msgs) == 1
    assert msgs[0]["connection_id"] == str(connection_id)
    assert msgs[0]["event"] == "Recovering job"


def test_reserve_abort_job_trigger(connection_id: UUID, caplog: Any) -> None:
    """Test ReserveAbortJob to return trigger to run immediately."""
    reserve_abort_job = ReserveAbortJob(connection_id)
    job_trigger = reserve_abort_job.trigger()
    assert current_timestamp() - job_trigger.run_date < timedelta(seconds=5)  # more or less now


def test_reserve_timeout_job_invalid_transition(
    caplog: Any, connection_id: UUID, connection: None, reserve_committing: None
) -> None:
    """Test ReserveTimeoutJob to detect an invalid transition.

    Verify that a ReserveTimeoutJob will detect an invalid transition attempt
    when the reservation reserve state machine is not in a state that accepts an timeout.
    """
    reserve_timeout_job = ReserveTimeoutJob(connection_id)
    caplog.clear()
    reserve_timeout_job.__call__()
    assert "Reserve timeout failed" in caplog.text
    assert state_machine.is_reserve_committing(connection_id)


def test_reserve_timeout_job_reserve_timeout_notification(
    connection_id: UUID, connection: None, reserve_held: None, get_stub: None
) -> None:
    """Test ReserveTimeoutJob to transition to ReserveTimeout.

    Verify that a ReserveTimeoutJob will transition the reserve state machine
    to state ReserveTimeout when in state ReserveHeld.
    """
    reserve_timeout_job = ReserveTimeoutJob(connection_id)
    reserve_timeout_job.__call__()
    assert state_machine.is_reserve_timeout(connection_id)


@pytest.mark.skip(reason="probably best to fix this by rewriting most job tests into functional equivalents")
def test_reserve_timeout_job_recover(connection_id: UUID, reserve_held: None, get_stub: None, caplog: Any) -> None:
    """Test ReserveTimeoutJob to recover reservations in state ReserveHeld."""
    reserve_timeout_job = ReserveTimeoutJob(connection_id)
    job_list = reserve_timeout_job.recover()
    assert len(job_list) == 1
    assert job_list[0].connection_id == connection_id
    assert state_machine.is_reserve_held(connection_id)
    msgs = [
        logrecord.msg
        for logrecord in caplog.records
        if "job" in logrecord.msg and logrecord.msg["job"] == "ReserveTimeoutJob"
    ]
    assert len(msgs) == 1
    assert msgs[0]["connection_id"] == str(connection_id)
    assert msgs[0]["event"] == "Recovering job"


def test_reserve_timeout_job_trigger(connection_id: UUID, caplog: Any) -> None:
    """Test ReserveTimeoutJob to return trigger to when the reservation is timed out."""
    reserve_timeout_job = ReserveTimeoutJob(connection_id)
    job_trigger = reserve_timeout_job.trigger()
    # more or less 30 seconds from now, FIXME: update test when timeout is configurable
    assert (current_timestamp() + timedelta(seconds=30) - job_trigger.run_date) < timedelta(seconds=5)


@pytest.mark.parametrize("modification", ["modified_start_time", "modified_no_end_time"])
def test_reserve_commit_job_auto_job_already_dispatched(
    connection_id: UUID,
    connection: None,
    reserve_committing: None,
    modification: str,
    scheduler: MagicMock,
    get_stub: None,
    request: pytest.FixtureRequest,
) -> None:
    """Test ReserveCommitJob still commits when the AutoStartJob or AutoEndJob to cancel is gone from the scheduler."""
    request.getfixturevalue(modification)
    scheduler.remove_job.side_effect = JobLookupError("job")

    ReserveCommitJob(connection_id).__call__()

    assert state_machine.is_reserve_start(connection_id)
    assert scheduler.remove_job.called
