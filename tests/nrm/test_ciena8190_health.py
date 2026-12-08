"""The health check of the Ciena 8190 backend on a fake device: when a circuit is down, and when the device is read."""

import threading
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from supa import settings
from supa.job.shared import NsiException
from supa.nrm.backends.ciena8190 import Backend
from tests.shared.ciena import FORWARDING_DOMAIN, FakeDevice, connection_args, new_backend, rpc_error


@pytest.fixture
def clock() -> Iterator[list[float]]:
    """Make the time of the backend a list of one number that the test sets."""
    now = [1000.0]
    with patch("supa.nrm.backends.ciena8190.monotonic", lambda: now[0]):
        yield now


@pytest.fixture(autouse=True)
def round_interval(monkeypatch: Any) -> None:
    """Use the default interval between the rounds of health checks, whatever an earlier test set."""
    monkeypatch.setattr(settings, "backend_health_check_interval", 60)


def checks(backend: Backend, count: int, clock: list[float] | None = None, **overrides: Any) -> list[bool]:
    """Run ``count`` health checks of the circuit, a round apart when there is a ``clock``."""
    results = []
    for _ in range(count):
        results.append(backend.health_check(**connection_args(**overrides)))
        if clock is not None:
            clock[0] += 60
    return results


def up(device: FakeDevice) -> FakeDevice:
    """Put the circuit of ``connection_args`` on the device, whole and enabled."""
    device.add_circuit()
    return device


def test_circuit_that_is_up_is_healthy(clock: list[float]) -> None:
    """Both flow points there and enabled."""
    backend = new_backend(up(FakeDevice()))
    assert checks(backend, 5, clock) == [True] * 5
    assert backend._missed == {}


def test_circuit_that_is_gone_is_unhealthy_after_three_checks_in_a_row(clock: list[float]) -> None:
    """Two misses are waited out, the third says unhealthy, and the count starts again."""
    backend = new_backend(FakeDevice())
    assert checks(backend, 3, clock) == [True, True, False]
    assert backend._missed == {}, "the count starts again"
    assert checks(backend, 3, clock) == [True, True, False]


def test_circuit_that_is_down_again_after_a_healthy_check_starts_counting_again(clock: list[float]) -> None:
    """Misses count only in a row: a healthy check resets them."""
    device = FakeDevice()
    backend = new_backend(device)
    assert checks(backend, 2, clock) == [True, True]
    assert backend._missed == {"circuit": 2}
    up(device)
    assert checks(backend, 1, clock) == [True]
    assert backend._missed == {}
    device.clear()
    assert checks(backend, 2, clock) == [True, True]


def test_circuit_with_a_disabled_flow_point_is_down(clock: list[float]) -> None:
    """A flow point that is disabled carries no traffic, as far as the public YANG says."""
    device = up(FakeDevice())
    device.running["fps"]["FP-22-2394"]["admin-state"] = "disabled"
    backend = new_backend(device)
    assert checks(backend, 3, clock) == [True, True, False]


def test_circuit_with_one_flow_point_left_is_down(clock: list[float]) -> None:
    """What a terminate that failed half way leaves is found by the name of its forwarding domain, and is not up."""
    device = FakeDevice()
    device.add_circuit(fd=FORWARDING_DOMAIN)
    del device.running["fps"]["FP-23-2394"]
    backend = new_backend(device)
    assert checks(backend, 3, clock) == [True, True, False]


def test_circuit_that_someone_changed_is_neither_healthy_nor_down(clock: list[float]) -> None:
    """It raises: no answer counts as a miss, and none resets the count."""
    device = up(FakeDevice())
    backend = new_backend(device)
    backend._missed["circuit"] = 2
    device.add("fps", "FP-extra", **{"fd-name": "FD-22-23", "logical-port": "24", "classifier-list": "CL-22-2394"})
    with pytest.raises(NsiException, match="was changed on the device"):
        checks(backend, 1)
    assert backend._missed == {"circuit": 2}


def test_device_that_cannot_be_read_is_no_answer(clock: list[float]) -> None:
    """A read that fails raises, and counts neither as a miss nor as healthy."""
    device = FakeDevice()
    backend = new_backend(device)
    assert checks(backend, 1, clock) == [True]
    device.faults["get"] = [rpc_error("busy")]
    with pytest.raises(NsiException, match="Failed to parse"):
        checks(backend, 1)
    clock[0] += 60
    assert backend._missed == {"circuit": 1}
    assert checks(backend, 1, clock) == [True]
    assert checks(backend, 1, clock) == [False]


def test_connection_without_a_circuit_id_raises() -> None:
    """There is nothing to look for, and no device to ask."""
    device = FakeDevice()
    backend = new_backend(device)
    with pytest.raises(NsiException, match="no circuit id"):
        backend.health_check(**connection_args(circuit_id=None))
    assert device.calls == []


def test_device_that_is_busy_is_no_answer(clock: list[float]) -> None:
    """A health check does not wait for a primitive that uses the device, which can take a minute: it raises."""
    device = up(FakeDevice())
    backend = new_backend(device)
    outcome: list[Any] = []

    def check() -> None:
        try:
            outcome.append(backend.health_check(**connection_args()))
        except NsiException as exc:
            outcome.append(exc)

    with patch("supa.nrm.backends.ciena8190.HEALTH_LOCK_TIMEOUT", 0.05):
        with backend._lock:  # another thread is using the device
            thread = threading.Thread(target=check)
            thread.start()
            thread.join(5)
    assert not thread.is_alive()
    assert len(outcome) == 1 and "The device is busy" in str(outcome[0])
    assert device.calls == []
    assert backend._missed == {}


def test_one_read_serves_the_health_checks_of_a_round(clock: list[float]) -> None:
    """The checks of a round come one after the other: the device is read once, not once per connection."""
    device = up(FakeDevice())
    backend = new_backend(device)
    for _ in range(5):
        assert backend.health_check(**connection_args())
        clock[0] += 1
    assert device.calls == ["get"] * 3


@pytest.mark.parametrize(
    ("interval", "age"),
    [
        pytest.param(60, 10, id="one-minute-rounds-share-ten-seconds"),
        pytest.param(8, 4, id="short-rounds-share-half-of-one"),
    ],
)
def test_the_next_round_reads_the_device_again(clock: list[float], interval: int, age: int, monkeypatch: Any) -> None:
    """Three misses in a row must be three reads, so a read never serves two rounds."""
    monkeypatch.setattr(settings, "backend_health_check_interval", interval)
    device = up(FakeDevice())
    backend = new_backend(device)
    backend.health_check(**connection_args())
    clock[0] += age - 0.5
    backend.health_check(**connection_args())
    assert device.calls == ["get"] * 3
    clock[0] += 0.5
    backend.health_check(**connection_args())
    assert device.calls == ["get"] * 6


@pytest.mark.parametrize("method", ["activate", "deactivate", "terminate"])
def test_a_primitive_makes_what_the_health_checks_read_out_of_date(clock: list[float], method: str) -> None:
    """A read from before an ``activate`` has not got its circuit, and would count a miss for it."""
    device = up(FakeDevice())
    backend = new_backend(device)
    backend.health_check(**connection_args())
    assert backend._health_read is not None
    getattr(backend, method)(**connection_args(circuit_id=None if method == "activate" else "circuit"))
    assert backend._health_read is None


def test_primitive_that_failed_makes_it_out_of_date_too(clock: list[float]) -> None:
    """The device may have changed before the failure."""
    device = up(FakeDevice())
    backend = new_backend(device)
    backend.health_check(**connection_args())
    device.faults["commit"] = [rpc_error("invalid")]
    with pytest.raises(NsiException, match="Failed to commit"):
        backend.terminate(**connection_args())
    assert backend._health_read is None


def test_device_that_cannot_be_read_is_asked_once_per_round(clock: list[float]) -> None:
    """A failure is kept like a read: a device that does not answer is not asked again for every connection."""
    device = FakeDevice()
    backend = new_backend(device)
    device.faults["get"] = [OSError("connection reset")]
    with patch("supa.nrm.backends.ciena8190.manager.connect", side_effect=OSError("unreachable")) as connect:
        for _ in range(4):
            with pytest.raises(NsiException, match="Failed to parse"):
                backend.health_check(**connection_args())
    assert device.calls == ["get"]
    connect.assert_called_once()  # the first read finds the session dead, and tries once on a new one


@pytest.mark.parametrize("method", ["deactivate", "terminate"])
def test_deactivate_and_terminate_forget_the_misses(clock: list[float], method: str) -> None:
    """A connection that ended must not leave its count behind."""
    device = up(FakeDevice())
    backend = new_backend(device)
    backend._missed["circuit"] = 2
    getattr(backend, method)(**connection_args())
    assert backend._missed == {}


def test_misses_are_counted_per_circuit(clock: list[float]) -> None:
    """One circuit that is down does not use up the misses of another."""
    device = up(FakeDevice())
    backend = new_backend(device)
    assert checks(backend, 3, clock, circuit_id="gone", src_vlan=2000, dst_vlan=2000) == [True, True, False]
    assert checks(backend, 2, clock) == [True, True]
    assert backend._missed == {}


def test_misses_needed_is_a_setting(clock: list[float]) -> None:
    """``health_check_misses`` is how many checks in a row it takes."""
    backend = new_backend(FakeDevice())
    backend._settings.health_check_misses = 1
    assert checks(backend, 1) == [False]
