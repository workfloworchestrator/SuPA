"""The Ciena 8190 backend on a fake device: what its primitives leave behind and how it treats its session."""

import threading
from types import SimpleNamespace
from typing import Any, Dict, Iterator
from unittest.mock import patch

import pytest
from ncclient.operations import TimeoutExpiredError
from ncclient.transport.errors import SessionCloseError

from supa.job.shared import NsiException
from tests.shared.ciena import CIRCUIT, FORWARDING_DOMAIN, FakeDevice, connection_args, new_backend, rpc_error

ACTIVATED = {
    "classifiers": ["opennsa-ams-2394", "opennsa-nyc-2394"],
    "fps": ["opennsa-ams-2394", "opennsa-nyc-2394"],
    "fds": [FORWARDING_DOMAIN],
}
"""What ``activate`` leaves on the device for ``CIRCUIT``."""


def run_in_place(target: Any, args: Any, daemon: bool) -> SimpleNamespace:
    """Stand in for ``Thread``: start runs the target at once."""
    return SimpleNamespace(start=lambda: target(*args))


@pytest.fixture
def close_in_place() -> Iterator[None]:
    """Close a dropped session at once, so that a test can see it, instead of in a thread."""
    with patch("supa.nrm.backends.ciena8190.Thread", run_in_place):
        yield


def connecting_to(device: FakeDevice) -> Any:
    """Patch the connect of the backend to return ``device``."""
    return patch("supa.nrm.backends.ciena8190.manager.connect", return_value=device)


@pytest.mark.parametrize("candidate", [True, False], ids=["candidate", "running"])
def test_activate_creates_the_circuit_that_terminate_removes(candidate: bool) -> None:
    """The objects that ``activate`` creates are found again by route, and ``terminate`` leaves nothing behind."""
    device = FakeDevice(candidate)
    backend = new_backend(device)
    backend.activate(**connection_args(circuit_id=None))
    assert device.left() == ACTIVATED
    assert backend._get_circuit(**CIRCUIT) == {
        "fd": FORWARDING_DOMAIN,
        "flow_points": {"opennsa-ams-2394", "opennsa-nyc-2394"},
        "classifiers": {"opennsa-ams-2394", "opennsa-nyc-2394"},
    }
    backend.terminate(**connection_args())
    assert device.left() == {}


@pytest.mark.parametrize("candidate", [True, False], ids=["candidate", "running"])
def test_deactivate_after_terminate_succeeds(candidate: bool) -> None:
    """The deactivate that follows a terminate finds the circuit gone, which is not a failure."""
    device = FakeDevice(candidate)
    device.add_circuit(fd=FORWARDING_DOMAIN)
    backend = new_backend(device)
    backend.terminate(**connection_args())
    edits = device.calls.count("edit_config")
    backend.deactivate(**connection_args())
    assert device.calls.count("edit_config") == edits


@pytest.mark.parametrize(
    ("done", "remaining"),
    [
        pytest.param(0, 0, id="first-flow-point-fails"),
        pytest.param(1, 0, id="second-flow-point-fails"),
        pytest.param(2, 0, id="forwarding-domain-fails"),
        pytest.param(3, 2, id="first-classifier-fails"),
        pytest.param(4, 1, id="second-classifier-fails"),
    ],
)
def test_failed_terminate_is_finished_by_the_retry(done: int, remaining: int) -> None:
    """Without a candidate datastore a failed terminate leaves a part of the circuit, and the retry deletes it.

    Once the forwarding domain is gone nothing identifies the circuit any more, so the retry leaves the classifiers
    that the failed terminate did not delete. They are not used by any flow point.
    """
    device = FakeDevice(candidate=False)
    backend = new_backend(device)
    backend.activate(**connection_args(circuit_id=None))
    device.faults["edit_config"] = [None] * done + [rpc_error("busy")]
    with pytest.raises(NsiException, match="Failed to delete"):
        backend.terminate(**connection_args())
    backend.terminate(**connection_args())
    left = device.left()
    assert sum(len(names) for names in left.values()) == remaining
    assert "fps" not in left and "fds" not in left


def test_failed_terminate_leaves_a_candidate_device_as_it_was() -> None:
    """With a candidate datastore a failed terminate is discarded, and the retry deletes the whole circuit."""
    device = FakeDevice()
    device.add_circuit(fd=FORWARDING_DOMAIN)
    backend = new_backend(device)
    before = device.left()
    device.faults["edit_config"] = [None, rpc_error("busy")]
    with pytest.raises(NsiException, match="Failed to delete"):
        backend.terminate(**connection_args())
    assert device.left() == before
    backend.terminate(**connection_args())
    assert device.left() == {}


@pytest.mark.parametrize(
    ("failure", "kept"),
    [
        pytest.param(rpc_error("invalid"), True, id="rpc-error-is-an-answer"),
        pytest.param(OSError("connection reset"), False, id="os-error"),
        pytest.param(TimeoutExpiredError("timed out"), False, id="timeout-is-not-a-transport-error"),
        pytest.param(SessionCloseError("", ""), False, id="session-closed"),
    ],
)
def test_failed_request_drops_the_session_unless_it_is_an_answer(
    failure: Exception, kept: bool, close_in_place: None
) -> None:
    """A session that failed in an unknown way is closed in the background and not used again.

    The device refusing a request is an answer: the session stays, and the candidate configuration is discarded.
    A dropped session is not discarded, the next one is.
    """
    device = FakeDevice()
    device.add_circuit(fd=FORWARDING_DOMAIN)
    backend = new_backend(device)
    device.faults["commit"] = [failure]
    with pytest.raises(NsiException, match="Failed to commit"):
        backend.terminate(**connection_args())
    assert (backend._manager is device) is kept
    assert (device.session.close.call_count == 0) is kept
    assert ("discard_changes" in device.calls) is kept


@pytest.mark.parametrize("candidate", [True, False], ids=["candidate", "running"])
def test_new_session_discards_what_an_earlier_one_left_in_the_candidate_datastore(candidate: bool) -> None:
    """Edits of a session that was dropped may still be pending, so a new session starts from the running config."""
    device = FakeDevice(candidate)
    device.candidate["fds"]["left-behind"] = {"name": "left-behind"}
    backend = new_backend(None)
    with connecting_to(device) as connect:
        backend._get_manager()
    connect.assert_called_once()
    assert ("discard_changes" in device.calls) is candidate
    assert (device.candidate["fds"] == {}) is candidate


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(rpc_error("locked by another session"), id="refused"),
        pytest.param(OSError("connection reset"), id="session-lost"),
    ],
)
def test_session_that_cannot_be_cleaned_is_not_kept(failure: Exception, close_in_place: None) -> None:
    """A device that fails the discard on connecting keeps its candidate datastore, so the next call tries again.

    The session is closed once, also when the failure dropped it already.
    """
    device = FakeDevice()
    device.faults["discard_changes"] = [failure]
    backend = new_backend(None)
    with connecting_to(device):
        with pytest.raises(NsiException, match="Failed to discard"):
            backend._get_manager()
        assert backend._manager is None
        device.session.close.assert_called_once()
        assert backend._get_manager() is device, "the second attempt discards and keeps the session"


@pytest.mark.parametrize(
    ("method", "fresh_has_the_circuit", "expected"),
    [
        pytest.param("terminate", True, {}, id="terminate"),
        pytest.param("activate", False, ACTIVATED, id="activate"),
    ],
)
def test_session_that_died_while_idle_is_replaced_by_the_first_read(
    method: str, fresh_has_the_circuit: bool, expected: Dict[str, Any], close_in_place: None
) -> None:
    """Every primitive starts with a read: a dead session shows there, not as a failed first edit.

    That matters for ``activate``, where a failed first edit is final.
    """
    dead, fresh = FakeDevice(), FakeDevice()
    if fresh_has_the_circuit:
        fresh.add_circuit(fd=FORWARDING_DOMAIN)
    dead.faults["get"] = [OSError("connection reset")]
    backend = new_backend(dead)
    with connecting_to(fresh) as connect:
        getattr(backend, method)(**connection_args())
    connect.assert_called_once()
    assert "edit_config" not in dead.calls
    assert fresh.left() == expected
    assert backend._manager is fresh


def test_discard_on_connecting_waits_as_long_as_a_read() -> None:
    """A device that accepts the connection but does not answer holds the lock for the time of a read, not a commit."""
    device = FakeDevice()
    backend = new_backend(None)
    with connecting_to(device):
        backend._get_manager()
        backend._call("discard_changes")
    assert device.timeouts == [("discard_changes", 12.0)] * 2


def test_reads_wait_less_than_requests_that_change_the_device() -> None:
    """A read is a short table, so a session that does not answer is found in 12 s, not after the time of a commit."""
    device = FakeDevice()
    backend = new_backend(device)
    backend.activate(**connection_args(circuit_id=None))
    backend.terminate(**connection_args())
    waits = {
        operation: {timeout for name, timeout in device.timeouts if name == operation} for operation in device.calls
    }
    assert waits == {"get": {12.0}, "edit_config": {60.0}, "validate": {60.0}, "commit": {60.0}}


def test_terminate_of_a_connection_that_never_activated_does_not_wait_for_the_device() -> None:
    """A connection without circuit id never used the device, so it need not wait for a primitive that is using it."""
    backend = new_backend(FakeDevice())
    terminate = threading.Thread(target=backend.terminate, kwargs=connection_args(circuit_id=None))
    with backend._lock:  # another thread is using the device
        terminate.start()
        terminate.join(2)
        assert not terminate.is_alive(), "terminate waited for the lock"


def test_new_session_reads_the_capabilities_again(close_in_place: None) -> None:
    """A device that was changed between two sessions can offer another datastore."""
    device = FakeDevice(candidate=True)
    backend = new_backend(device)
    assert backend._get_target() == "candidate"
    device.faults["get"] = [OSError("connection reset")]
    with connecting_to(FakeDevice(candidate=False)):
        with pytest.raises(NsiException, match="Failed to parse"):
            backend._parse_classifiers()  # drops the session
        assert backend._get_target() == "running"


def test_refused_read_is_not_tried_again_on_a_new_session() -> None:
    """Only a session that is in doubt is replaced: a refused read fails, and the session stays."""
    device = FakeDevice()
    device.faults["get"] = [rpc_error("access denied")]
    backend = new_backend(device)
    with patch("supa.nrm.backends.ciena8190.manager.connect") as connect:
        with pytest.raises(NsiException, match="Failed to parse"):
            backend.terminate(**connection_args())
    connect.assert_not_called()
    assert backend._manager is device


def test_failed_write_does_not_open_a_new_session_in_the_middle_of_a_primitive(close_in_place: None) -> None:
    """After a failed edit the primitive stops: it does not reconnect and go on with edits against a new session."""
    device = FakeDevice()
    device.add_circuit(fd=FORWARDING_DOMAIN)
    backend = new_backend(device)
    device.faults["edit_config"] = [None, OSError("connection reset")]
    with patch("supa.nrm.backends.ciena8190.manager.connect") as connect:
        with pytest.raises(NsiException, match="Failed to delete"):
            backend.terminate(**connection_args())
    connect.assert_not_called()
    assert device.calls.count("edit_config") == 2


class RaceDevice(FakeDevice):
    """A device that stops thread A in ``validate`` and refuses the second edit of thread B."""

    def __init__(self) -> None:
        """Start with an empty device and nobody waiting."""
        super().__init__()
        self.a_in_validate = threading.Event()
        self.resume_a = threading.Event()
        self.b_edited = threading.Event()
        self.b_edits = 0

    def edit_config(self, target: str, config: str) -> None:
        """Count the edits of B and refuse its second."""
        if threading.current_thread().name == "B":
            self.b_edited.set()
            self.b_edits += 1
            if self.b_edits == 2:
                raise rpc_error("rejected")
        super().edit_config(target, config)

    def validate(self, source: str) -> None:
        """Keep A here until the test lets it go."""
        if threading.current_thread().name == "A":
            self.a_in_validate.set()
            assert self.resume_a.wait(5)
        super().validate(source)


def test_primitives_of_two_connections_do_not_interleave() -> None:
    """B must wait while A is between its edits and its commit: B's failure would otherwise discard A's edits.

    The discard drops what A has not committed yet, and A's commit then succeeds with nothing in it.
    """
    device = RaceDevice()
    backend = new_backend(device)
    results: Dict[str, Any] = {}

    def activate(name: str) -> None:
        try:
            results[name] = backend.activate(**connection_args())
        except NsiException as exc:
            results[name] = exc

    thread_a = threading.Thread(target=activate, args=("A",), name="A")
    thread_a.start()
    assert device.a_in_validate.wait(5), "A made its edits and waits for its validate"
    thread_b = threading.Thread(target=activate, args=("B",), name="B")
    thread_b.start()
    assert not device.b_edited.wait(0.3), "B did not start editing while A holds the device"
    device.resume_a.set()
    thread_a.join(5)
    thread_b.join(5)

    assert isinstance(results["A"], str), "A got a circuit id"
    assert isinstance(results["B"], NsiException), "B failed on its second edit"
    assert device.left() == ACTIVATED, "everything A edited is on the device"
