"""The Ciena 8190 backend in the terminate flow: the real jobs run against the backend, with a fake device."""

from typing import Any
from uuid import UUID

import pytest

import tests.shared.state_machine as state_machine
from supa.connection.error import GenericRmError
from supa.db.model import Connection
from supa.job.dataplane import DeactivateJob
from supa.job.lifecycle import TerminateJob
from supa.job.shared import NsiException
from supa.nrm import backend as backend_module
from supa.nrm.backends.ciena8190 import Backend
from tests.shared.ciena import FakeDevice, new_backend, rpc_error
from tests.shared.result import result_types

CIRCUIT_ID = "d3b0f0c4-0c1c-4f3b-8d38-1f6f1d4a7b11"


@pytest.fixture
def device() -> FakeDevice:
    """Return the device that the backend talks to, with a candidate datastore."""
    return FakeDevice()


@pytest.fixture
def ciena_backend(monkeypatch: Any, device: FakeDevice) -> Backend:
    """Make the jobs use a ciena8190 backend on the fake device; they read it from the module when they run."""
    backend = new_backend(device)
    monkeypatch.setattr(backend_module, "backend", backend)
    return backend


@pytest.fixture
def circuit(connection_id: UUID, connection: None, device: FakeDevice) -> None:
    """Give the connection the circuit id that activate returns and put its circuit on the device."""
    from supa.db.session import db_session

    with db_session() as session:
        row = session.query(Connection).filter(Connection.connection_id == connection_id).one()
        row.circuit_id = CIRCUIT_ID
        device.add_circuit(src_port=row.src_port_id, dst_port=row.dst_port_id, vlan=row.src_vlan)


def test_terminate_deletes_the_circuit_and_the_deactivate_after_it_succeeds(
    connection_id: UUID,
    ciena_backend: Backend,
    device: FakeDevice,
    circuit: None,
    terminating: None,
    activated: None,
    get_stub: None,
) -> None:
    """The circuit goes in TerminateJob; the DeactivateJob it schedules finds it gone, which is not a failure."""
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    assert state_machine.is_deactivating(connection_id)
    assert device.left() == {}

    DeactivateJob(connection_id).__call__()
    assert state_machine.is_deactivated(connection_id)
    assert not state_machine.is_deactivate_failed(connection_id)


def test_terminate_that_failed_is_retried(
    connection_id: UUID,
    ciena_backend: Backend,
    device: FakeDevice,
    circuit: None,
    terminating: None,
    activated: None,
    get_stub: None,
    monkeypatch: Any,
) -> None:
    """A commit that the device refuses leaves the reservation Terminating and the circuit; the retry works."""
    commit = ciena_backend._commit

    def commit_with_the_text_the_requester_expects() -> None:
        try:
            commit()
        except NsiException as exc:
            raise NsiException(GenericRmError, "Terminate failed in NRM") from exc

    monkeypatch.setattr(ciena_backend, "_commit", commit_with_the_text_the_requester_expects)
    device.faults["commit"] = [rpc_error("invalid")]
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminating(connection_id)
    assert state_machine.is_activated(connection_id)
    assert result_types(connection_id) == ["Error"]
    assert "fps" in device.left(), "the circuit is still on the device"

    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    assert result_types(connection_id) == ["TerminateConfirmed"]
    assert device.left() == {}


def test_terminate_of_a_connection_that_never_activated_does_not_contact_the_device(
    connection_id: UUID,
    ciena_backend: Backend,
    device: FakeDevice,
    connection: None,
    terminating: None,
    get_stub: None,
) -> None:
    """Without a circuit id the connection never had a circuit, so a device that is down does not stop the terminate."""
    TerminateJob(connection_id).__call__()
    assert state_machine.is_terminated(connection_id)
    assert device.calls == []
