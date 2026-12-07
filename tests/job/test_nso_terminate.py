"""The NSO backend in the terminate flow: the real jobs run against the backend, with mocked NSO clients."""

from typing import Any, Generator, Tuple
from uuid import UUID

import httpx2
import pytest
from sqlalchemy import update

import tests.shared.state_machine as state_machine
from supa.connection.fsm import DataPlaneStateMachine
from supa.db.model import Connection, Reservation
from supa.job.dataplane import DeactivateJob
from supa.job.lifecycle import TerminateJob
from supa.nrm import backend as backend_module
from supa.nrm.backends.nso import Backend
from tests.nrm.test_nso import (
    CIRCUIT_ID,
    NO_SUCH_SERVICE,
    SERVICE_ENTRY,
    make_backend,
    service_body,
    service_response,
    set_delete_read,
)
from tests.shared.result import result_types

Ends = Tuple[str, int, str, int, int]
"""Source port and VLAN, destination port and VLAN, and bandwidth of the service of a connection."""


@pytest.fixture
def nso_backend(monkeypatch: Any) -> Backend:
    """Make the jobs use an NSO backend with mocked clients; they read it from the module when they run."""
    backend = make_backend()
    monkeypatch.setattr(backend_module, "backend", backend)
    return backend


@pytest.fixture
def circuit(connection_id: UUID, connection: None) -> Generator[Ends, None, None]:
    """Give the connection the circuit id that provision allocates; yield the ends of the service it would have."""
    from supa.db.session import db_session

    with db_session() as session:
        session.execute(
            update(Connection).where(Connection.connection_id == connection_id).values(circuit_id=CIRCUIT_ID)
        )
        row = session.query(Connection).filter(Connection.connection_id == connection_id).one()
        ends = (row.src_port_id, row.src_vlan, row.dst_port_id, row.dst_vlan, row.bandwidth)
    yield ends


def set_data_plane_state(connection_id: UUID, state: DataPlaneStateMachine.State) -> None:
    """Put the data plane of the reservation in ``state``, as an earlier job would have left it."""
    from supa.db.session import db_session

    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        reservation.data_plane_state = state.value


def test_terminate_deletes_the_service_and_the_deactivate_after_it_succeeds(
    connection_id: UUID, nso_backend: Backend, circuit: Ends, terminating: None, activated: None, get_stub: None
) -> None:
    """The service goes in TerminateJob; the DeactivateJob it schedules finds it gone, which is not a failure."""
    set_delete_read(nso_backend, service_response(service_body(*circuit)))
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    assert state_machine.is_deactivating(connection_id)
    nso_backend.nso.delete.assert_called_once_with(SERVICE_ENTRY, CIRCUIT_ID)

    set_delete_read(nso_backend, NO_SUCH_SERVICE)
    DeactivateJob(connection_id).__call__()
    assert state_machine.is_deactivated(connection_id)
    nso_backend.nso.delete.assert_called_once()


def test_terminate_that_failed_is_retried_and_finds_the_service_gone(
    connection_id: UUID, nso_backend: Backend, circuit: Ends, terminating: None, activated: None, get_stub: None
) -> None:
    """A delete that failed after NSO carried it out leaves the reservation Terminating; the retry terminates it."""
    nso_backend.nso.session.get.side_effect = [service_response(service_body(*circuit)), NO_SUCH_SERVICE]
    # the text is the one the fake requester servicer expects for a failed terminate
    nso_backend.nso.delete.side_effect = httpx2.ReadTimeout("Terminate failed in NRM")
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminating(connection_id)
    assert state_machine.is_activated(connection_id)
    assert result_types(connection_id) == ["Error"]

    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    assert result_types(connection_id) == ["TerminateConfirmed"]


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(DataPlaneStateMachine.AutoStart, id="auto-start"),
        pytest.param(DataPlaneStateMachine.ActivateFailed, id="activate-failed"),
        pytest.param(DataPlaneStateMachine.DeactivateFailed, id="deactivate-failed"),
    ],
)
def test_terminate_removes_a_service_that_a_failed_job_left_behind(
    connection_id: UUID,
    nso_backend: Backend,
    circuit: Ends,
    terminating: None,
    get_stub: None,
    state: DataPlaneStateMachine.State,
) -> None:
    """Whatever the data plane state, terminate deletes the service, so one a failed job left in NSO is removed."""
    set_data_plane_state(connection_id, state)
    set_delete_read(nso_backend, service_response(service_body(*circuit)))
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    nso_backend.nso.delete.assert_called_once_with(SERVICE_ENTRY, CIRCUIT_ID)


def test_terminate_does_not_delete_a_service_of_another_connection_that_activate_refused(
    connection_id: UUID, nso_backend: Backend, circuit: Ends, terminating: None, get_stub: None
) -> None:
    """Activate refuses a service with the id that has other ends; the terminate that follows must leave it alone."""
    foreign = service_response(service_body(src_port_id="somebody-elses-port", src_vlan=999))
    set_delete_read(nso_backend, foreign)
    set_data_plane_state(connection_id, DataPlaneStateMachine.ActivateFailed)
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    nso_backend.nso.delete.assert_not_called()


def test_terminate_of_a_connection_that_was_never_provisioned_does_not_contact_nso(
    connection_id: UUID, nso_backend: Backend, connection: None, terminating: None, get_stub: None
) -> None:
    """The circuit id is allocated at provision, so a connection without one never had a service."""
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    nso_backend.nso.delete.assert_not_called()
    nso_backend.nso.session.get.assert_not_called()
    nso_backend.nso_query.session.get.assert_not_called()
