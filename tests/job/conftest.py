# from fake_servicer import Servicer
from typing import Any
from uuid import UUID

import pytest
from fake_servicer import Servicer

from supa.db.model import Connection
from supa.grpc_nsi.connection_requester_pb2_grpc import ConnectionRequesterStub
from supa.nrm import backend as backend_module
from supa.nrm.backends.ciena8190 import Backend
from tests.shared.ciena import FakeDevice, new_backend

CIRCUIT_ID = "d3b0f0c4-0c1c-4f3b-8d38-1f6f1d4a7b11"


@pytest.fixture(scope="module")
def grpc_add_to_server() -> Any:
    """Add our own ConnectionRequesterServicer to the fake gRPC server."""
    from supa.grpc_nsi.connection_requester_pb2_grpc import add_ConnectionRequesterServicer_to_server

    return add_ConnectionRequesterServicer_to_server


@pytest.fixture(scope="module")
def grpc_servicer() -> Any:
    """Use the fake servicer implementation to mock replies."""
    return Servicer()


@pytest.fixture(scope="module")
def grpc_stub_cls(grpc_channel: Any) -> Any:
    """Use our own ConnectionRequesterStub."""
    return ConnectionRequesterStub


@pytest.fixture(scope="function")
def get_stub(grpc_stub_cls: Any, grpc_channel: Any, monkeypatch: Any) -> Any:
    """Monkey patch requester.get_stub to return the fake stub."""
    from supa.connection import requester

    def mock_get_stub() -> Any:
        return grpc_stub_cls(grpc_channel)

    monkeypatch.setattr(requester, "get_stub", mock_get_stub)


@pytest.fixture
def device() -> FakeDevice:
    """Return the device that a ciena8190 backend talks to, with a candidate datastore."""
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
