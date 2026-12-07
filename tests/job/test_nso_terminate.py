"""The NSO backend in the terminate flow: the real jobs run against the backend, with mocked NSO clients."""

from typing import Any, Generator
from uuid import UUID

import httpx2
import pytest
from nso_client import NotFoundError
from sqlalchemy import update

import tests.shared.state_machine as state_machine
from supa.connection.fsm import DataPlaneStateMachine
from supa.db.model import Connection, Reservation
from supa.job.dataplane import DeactivateJob
from supa.job.lifecycle import TerminateJob
from supa.nrm import backend as backend_module
from supa.nrm.backends.nso import Backend
from tests.nrm.test_nso import CIRCUIT_ID, NO_SUCH_SERVICE, SERVICE_ENTRY, make_backend
from tests.shared.result import result_types


@pytest.fixture
def nso_backend(monkeypatch: Any) -> Backend:
    """Make the jobs use an NSO backend with mocked clients; they read it from the module when they run."""
    backend = make_backend()
    monkeypatch.setattr(backend_module, "backend", backend)
    return backend


@pytest.fixture
def circuit(connection_id: UUID, connection: None) -> Generator[None, None, None]:
    """Give the connection the circuit id that provision allocates."""
    from supa.db.session import db_session

    with db_session() as session:
        session.execute(
            update(Connection).where(Connection.connection_id == connection_id).values(circuit_id=CIRCUIT_ID)
        )
    yield


def set_data_plane_state(connection_id: UUID, state: DataPlaneStateMachine.State) -> None:
    """Put the data plane of the reservation in ``state``, as an earlier job would have left it."""
    from supa.db.session import db_session

    with db_session() as session:
        reservation = session.query(Reservation).filter(Reservation.connection_id == connection_id).one()
        reservation.data_plane_state = state.value


def test_terminate_deletes_the_service_and_the_deactivate_after_it_succeeds(
    connection_id: UUID, nso_backend: Backend, circuit: None, terminating: None, activated: None, get_stub: None
) -> None:
    """The service goes in TerminateJob; the DeactivateJob it schedules finds it gone, which is not a failure."""
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    assert state_machine.is_deactivating(connection_id)
    nso_backend.nso.delete.assert_called_once_with(SERVICE_ENTRY, CIRCUIT_ID)

    nso_backend.nso.delete.side_effect = NotFoundError(NO_SUCH_SERVICE)
    DeactivateJob(connection_id).__call__()
    assert state_machine.is_deactivated(connection_id)


def test_terminate_that_failed_is_retried_and_finds_the_service_gone(
    connection_id: UUID, nso_backend: Backend, circuit: None, terminating: None, activated: None, get_stub: None
) -> None:
    """A delete that failed after NSO carried it out leaves the reservation Terminating; the retry terminates it."""
    # the text is the one the fake requester servicer expects for a failed terminate
    nso_backend.nso.delete.side_effect = [httpx2.ReadTimeout("Terminate failed in NRM"), NotFoundError(NO_SUCH_SERVICE)]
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
    circuit: None,
    terminating: None,
    get_stub: None,
    state: DataPlaneStateMachine.State,
) -> None:
    """Whatever the data plane state, terminate deletes the service, so one a failed job left in NSO is removed."""
    set_data_plane_state(connection_id, state)
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    nso_backend.nso.delete.assert_called_once_with(SERVICE_ENTRY, CIRCUIT_ID)


def test_terminate_of_a_connection_that_was_never_provisioned_does_not_contact_nso(
    connection_id: UUID, nso_backend: Backend, connection: None, terminating: None, get_stub: None
) -> None:
    """The circuit id is allocated at provision, so a connection without one never had a service."""
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    nso_backend.nso.delete.assert_not_called()
