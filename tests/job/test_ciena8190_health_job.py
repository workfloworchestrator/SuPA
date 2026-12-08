"""The Ciena 8190 backend in the health check job: the real job runs against the backend, with a fake device."""

from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

import tests.shared.state_machine as state_machine
from supa import settings
from supa.job.lifecycle import HealthCheckJob
from supa.nrm.backends.ciena8190 import Backend
from tests.shared.ciena import FakeDevice


@pytest.fixture(autouse=True)
def one_read_per_run(monkeypatch: Any) -> None:
    """Let every run of the job read the device, as runs that are an interval apart do."""
    monkeypatch.setattr(settings, "backend_health_check_interval", 0)


def test_circuit_that_is_up_keeps_the_connection_activated(
    connection_id: UUID,
    ciena_backend: Backend,
    device: FakeDevice,
    circuit: None,
    activated: None,
    scheduler: MagicMock,
    get_stub: None,
) -> None:
    """Rounds of health checks find the circuit on the device, and leave the connection as it is."""
    for _ in range(4):
        HealthCheckJob()()
    assert state_machine.is_activated(connection_id)
    assert state_machine.is_created(connection_id)
    assert device.calls == ["get"] * 12, "one read per run"


def test_circuit_that_is_gone_fails_the_connection_after_three_rounds(
    connection_id: UUID,
    ciena_backend: Backend,
    device: FakeDevice,
    circuit: None,
    activated: None,
    scheduler: MagicMock,
    get_stub: None,
) -> None:
    """Two rounds that miss the circuit are waited out, the third ends the connection."""
    device.clear()
    for _ in range(2):
        HealthCheckJob()()
        assert state_machine.is_activated(connection_id)
    HealthCheckJob()()
    assert state_machine.is_failed(connection_id)
    assert state_machine.is_unhealthy(connection_id)


def test_device_that_cannot_be_read_does_not_fail_the_connection(
    connection_id: UUID,
    ciena_backend: Backend,
    device: FakeDevice,
    circuit: None,
    activated: None,
    scheduler: MagicMock,
    get_stub: None,
) -> None:
    """A device that is down says nothing about the circuit: the rounds that cannot read it count nothing."""
    device.clear()
    device.faults["get"] = [OSError("connection reset")]
    with patch("supa.nrm.backends.ciena8190.manager.connect", side_effect=OSError("unreachable")):
        for _ in range(5):
            HealthCheckJob()()
    assert state_machine.is_activated(connection_id)
    assert not state_machine.is_failed(connection_id)
    assert ciena_backend._missed == {}
