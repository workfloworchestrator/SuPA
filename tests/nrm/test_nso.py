"""Unit tests for the NSO NRM backend.

``NSOClient`` is mocked, so no NSO is needed. The errors are the ones ``nso_client`` and ``httpx2`` raise, and the
answers are the ones RESTCONF specifies (RFC 8040); how a real NSO answers is for Internet2 to confirm.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import httpx2
import pytest
import structlog
from nso_client import NotFoundError, RestConfError
from pydantic import ValidationError
from sqlalchemy import update

from supa.connection.error import GenericRmError
from supa.db.model import Connection
from supa.job.shared import NsiException
from supa.nrm.backends import nso as nso_module
from supa.nrm.backends.nso import MAX_REASON_LENGTH, Backend, BackendSettings

CIRCUIT_ID = "NSI_L2VPN_10000"
SERVICE_ENTRY = "/tailf-ncs:services/nsi-circuit:nsi-circuit={}"
NSO_URL = "https://nso.test/restconf/data"
REQUEST = httpx2.Request("GET", "https://nso.test/restconf")
YANG_DATA_JSON = {"content-type": "application/yang-data+json"}
CALL_ARGS = (uuid4(), 100, "port-a", 10, "port-b", 20, CIRCUIT_ID)
"""The arguments of every backend primitive: a service from port-a VLAN 10 to port-b VLAN 20 of 100 Mbps."""

MAY_EXIST = "the service may exist or still appear in NSO"
KEPT = "create failed, but the service is in NSO"
IN_USE = "the circuit id is in use in NSO by another service"
NOT_DELETED = "the circuit id is in use in NSO by another service, not deleting"
UNKNOWN_OWNER = "cannot tell whose service this is, deleting it"


def make_backend(prefix: str = "NSI_L2VPN_", **overrides: Any) -> Backend:
    """Build a ``Backend`` with mocked clients, without depending on ``nso.env`` discovery."""
    backend = object.__new__(Backend)
    backend.log = structlog.get_logger()
    backend.backend_settings = BackendSettings(
        nso_username="user",
        nso_password="password",  # noqa: S106
        nso_verify_ssl=False,
        nso_circuit_id_prefix=prefix,
        **overrides,
    )
    backend.nso = MagicMock(name="nso")
    backend.nso.nso_url = NSO_URL
    backend.nso_query = MagicMock(name="nso_query")
    backend.nso_query.nso_url = NSO_URL
    backend._circuit_id_lock = threading.Lock()
    backend._missed = {}
    return backend


def restconf_response(status: int = 500, message: str = "boom") -> httpx2.Response:
    """Build the answer NSO gives to a request that fails: a RESTCONF error."""
    body = {
        "ietf-restconf:errors": {"error": [{"error-type": "application", "error-tag": "x", "error-message": message}]}
    }
    return httpx2.Response(status, json=body, headers=YANG_DATA_JSON, request=REQUEST)


def restconf_error(status: int = 500, message: str = "boom") -> RestConfError:
    """Build the error ``nso_client`` raises for a RESTCONF error answer."""
    return RestConfError(restconf_response(status, message))


def proxy_404() -> httpx2.Response:
    """Build the answer of an ingress without a route to NSO."""
    return httpx2.Response(
        404, content="<html>default backend - 404</html>", headers={"content-type": "text/html"}, request=REQUEST
    )


def service_body(
    src_port_id: str = "port-a",
    src_vlan: int = 10,
    dst_port_id: str = "port-b",
    dst_vlan: int = 20,
    bandwidth: int = 100,
) -> Dict[str, Any]:
    """Build the body of the answer to a read of a service; the default ends are those of ``CALL_ARGS``."""
    return {
        "nsi-circuit:nsi-circuit": [
            {
                "circuit-id": CIRCUIT_ID,
                "admin-state": "in-service",
                "src-port-id": {"interface": src_port_id, "vlan-id": src_vlan},
                "dst-port-id": {"interface": dst_port_id, "vlan-id": dst_vlan},
                "bandwidth": bandwidth,
            }
        ]
    }


def service_response(body: Optional[Dict[str, Any]] = None) -> httpx2.Response:
    """Build the answer of NSO to a read of a service that exists."""
    return httpx2.Response(200, json=service_body() if body is None else body, headers=YANG_DATA_JSON, request=REQUEST)


NO_SUCH_SERVICE = restconf_response(404, "no such list entry")


def set_read(backend: Backend, outcome: Any, client: str = "nso_query") -> None:
    """Let the next reads of ``client``, the read client by default, end in ``outcome``: raised if an exception."""
    session_get = getattr(backend, client).session.get
    match outcome:
        case BaseException():
            session_get.side_effect = outcome
        case _:
            session_get.return_value = outcome


def set_delete_read(backend: Backend, outcome: Any) -> None:
    """Let the read before a delete, which uses the client for writes, end in ``outcome``."""
    set_read(backend, outcome, "nso")


def without_bandwidth(body: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``body`` of a service without its bandwidth, an optional leaf."""
    (entry,) = body["nsi-circuit:nsi-circuit"]
    return {"nsi-circuit:nsi-circuit": [{key: value for key, value in entry.items() if key != "bandwidth"}]}


READ_URL = NSO_URL + SERVICE_ENTRY.format(CIRCUIT_ID)


def fake_db(circuit_ids: List[str]) -> Any:
    """Return a ``db_session`` that finds ``circuit_ids`` in the connections table."""
    session = MagicMock()
    session.scalars.return_value.all.return_value = list(circuit_ids)

    @contextmanager
    def db_session() -> Iterator[MagicMock]:
        yield session

    return db_session


def events(logs: Sequence[Mapping[str, Any]]) -> List[str]:
    """Return the events of captured log lines."""
    return [log["event"] for log in logs]


FAILURES = [
    pytest.param(httpx2.ReadTimeout("timed out"), id="read-timeout"),
    pytest.param(httpx2.ReadError("reset"), id="read-error"),
    pytest.param(httpx2.ConnectError("refused"), id="connect-error"),
    pytest.param(restconf_error(status=500), id="nso-500"),
    pytest.param(restconf_error(status=409, message="object already exists"), id="nso-409"),
]
READ_FAILURES = [
    pytest.param(httpx2.ReadTimeout("timed out"), id="read-timeout"),
    pytest.param(httpx2.ConnectError("refused"), id="connect-error"),
    pytest.param(restconf_response(500), id="nso-500"),
    pytest.param(restconf_response(401, "denied"), id="nso-401"),
    pytest.param(proxy_404(), id="proxy-404"),
    pytest.param(httpx2.Response(200, content="<html>login</html>", request=REQUEST), id="html-answer"),
    pytest.param(httpx2.Response(200, content=b"", request=REQUEST), id="empty-answer"),
]


@pytest.mark.parametrize(
    "stored, prefix, expected",
    [
        pytest.param([], "NSI_L2VPN_", "NSI_L2VPN_10000", id="empty-starts-at-start"),
        pytest.param(["NSI_L2VPN_10000", "NSI_L2VPN_10001"], "NSI_L2VPN_", "NSI_L2VPN_10002", id="highest-plus-one"),
        pytest.param(["NSI_L2VPN_9", "NSI_L2VPN_10"], "NSI_L2VPN_", "NSI_L2VPN_11", id="numeric-not-alphabetic"),
        pytest.param(["NSI10000"], "NSI", "NSI10001", id="prefix-without-underscore"),
        pytest.param(["NSI-10000"], "NSI-", "NSI-10001", id="prefix-with-dash"),
        pytest.param(["NSI_L2VPN_10000", "manual-circuit"], "NSI_L2VPN_", "NSI_L2VPN_10001", id="foreign-id-skipped"),
        pytest.param(
            ["OTHER_10005", "NSI_L2VPN_x"], "NSI_L2VPN_", "NSI_L2VPN_10000", id="no-matching-id-starts-at-start"
        ),
        pytest.param(["NSI_L2VPN_10000_1"], "NSI_L2VPN_", "NSI_L2VPN_10000", id="suffix-after-number-skipped"),
    ],
)
def test_next_circuit_id(stored: List[str], prefix: str, expected: str) -> None:
    """The next id is the highest number with the prefix plus one; other ids in the table are skipped."""
    backend = make_backend(prefix)
    with patch.object(nso_module, "db_session", fake_db(stored)):
        assert backend.provision(*CALL_ARGS) == expected


def test_next_circuit_id_uses_configured_start() -> None:
    """An empty table starts at ``nso_circuit_id_start``."""
    backend = make_backend(nso_circuit_id_start=500)
    with patch.object(nso_module, "db_session", fake_db([])):
        assert backend.provision(*CALL_ARGS) == "NSI_L2VPN_500"


def test_next_circuit_id_counts_the_id_not_stored_yet() -> None:
    """A provision that has not stored its id yet does not get it handed out again."""
    backend = make_backend()
    with patch.object(nso_module, "db_session", fake_db(["NSI_L2VPN_10000"])):
        assert [backend.provision(*CALL_ARGS) for _ in range(3)] == [
            "NSI_L2VPN_10001",
            "NSI_L2VPN_10002",
            "NSI_L2VPN_10003",
        ]


def slow_max(numbers: List[int]) -> int:
    """Take long over the step between reading and storing the last number, so that threads overlap there."""
    time.sleep(0.01)
    return max(numbers)


def test_next_circuit_id_is_unique_across_threads() -> None:
    """Concurrent provisions all get a different id.

    Without the lock every thread reads the same last number while the first one is still at ``max``.
    """
    backend = make_backend()
    with (
        patch.object(nso_module, "db_session", fake_db(["NSI_L2VPN_10000"])),
        patch.object(nso_module, "max", slow_max, create=True),
        ThreadPoolExecutor(8) as pool,
    ):
        ids = list(pool.map(lambda _: backend.provision(*CALL_ARGS), range(8)))
    assert len(set(ids)) == 8


@pytest.mark.parametrize(
    "stored, expected",
    [
        pytest.param("NSI_L2VPN_10041", "NSI_L2VPN_10042", id="stored-number"),
        pytest.param("c5186337-0000-0000-0000-000000000000", "NSI_L2VPN_10000", id="foreign-id"),
        pytest.param(None, "NSI_L2VPN_10000", id="no-circuit-id"),
    ],
)
def test_next_circuit_id_reads_the_connections_table(
    connection: None, connection_id: UUID, stored: Optional[str], expected: str
) -> None:
    """The query finds the ids in the real table; a connection without circuit id is not an id."""
    from supa.db.session import db_session

    with db_session() as session:
        session.execute(update(Connection).where(Connection.connection_id == connection_id).values(circuit_id=stored))
    assert make_backend().provision(*CALL_ARGS) == expected


def test_activate_creates_the_service_and_returns_its_id() -> None:
    """A create that works needs no read."""
    backend = make_backend()
    assert backend.activate(*CALL_ARGS) == CIRCUIT_ID
    backend.nso.post.assert_called_once()
    payload = backend.nso.post.call_args.kwargs["payload"]
    service = payload["nsi-circuit:nsi-circuit"][0]
    assert service["circuit-id"] == CIRCUIT_ID
    assert service["src-port-id"] == {"interface": "port-a", "vlan-id": 10}
    assert service["dst-port-id"] == {"interface": "port-b", "vlan-id": 20}
    assert nso_module._service_ends(payload) == (("port-a", 10, "port-b", 20), 100)  # what a read is matched against
    backend.nso_query.session.get.assert_not_called()


@pytest.mark.parametrize("failure", FAILURES)
def test_activate_keeps_a_service_that_is_in_nso(failure: Exception) -> None:
    """Whatever the failed create said, a service in NSO with the requested ends is kept and its id returned."""
    backend = make_backend()
    backend.nso.post.side_effect = failure
    set_read(backend, service_response())
    with structlog.testing.capture_logs() as logs:
        assert backend.activate(*CALL_ARGS) == CIRCUIT_ID
    backend.nso_query.session.get.assert_called_once_with(READ_URL)
    backend.nso.delete.assert_not_called()
    assert KEPT in events(logs)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(service_body(src_port_id="port-x"), id="other-source-port"),
        pytest.param(service_body(src_vlan=11), id="other-source-vlan"),
        pytest.param(service_body(dst_port_id="port-x"), id="other-destination-port"),
        pytest.param(service_body(dst_vlan=21), id="other-destination-vlan"),
        pytest.param(service_body(bandwidth=1000), id="other-bandwidth"),
        pytest.param(without_bandwidth(service_body()), id="no-bandwidth"),
        pytest.param({}, id="not-a-service"),
        pytest.param({"nsi-circuit:nsi-circuit": []}, id="no-entry"),
        pytest.param({"nsi-circuit:nsi-circuit": [{"circuit-id": CIRCUIT_ID}]}, id="entry-without-ends"),
    ],
)
def test_activate_does_not_keep_another_service(body: Dict[str, Any]) -> None:
    """A service that is not the requested one is not adopted: a terminate would delete it."""
    backend = make_backend()
    failure = restconf_error(status=409, message="object already exists")
    backend.nso.post.side_effect = failure
    set_read(backend, service_response(body))
    with structlog.testing.capture_logs() as logs, pytest.raises(NsiException) as exc_info:
        backend.activate(*CALL_ARGS)
    assert exc_info.value.__cause__ is failure
    assert IN_USE in events(logs)
    assert KEPT not in events(logs)
    backend.nso.delete.assert_not_called()


@pytest.mark.parametrize("unreadable", READ_FAILURES)
def test_activate_fails_when_nso_cannot_be_asked(unreadable: Any) -> None:
    """When the read fails as well, the service may exist; the activate fails with the first failure."""
    backend = make_backend()
    failure = restconf_error(status=409, message="object already exists")
    backend.nso.post.side_effect = failure
    set_read(backend, unreadable)
    with structlog.testing.capture_logs() as logs, pytest.raises(NsiException) as exc_info:
        backend.activate(*CALL_ARGS)
    assert exc_info.value.__cause__ is failure
    assert MAY_EXIST in events(logs)


@pytest.mark.parametrize(
    "failure, warned",
    [
        pytest.param(httpx2.ReadTimeout("timed out"), True, id="read-timeout"),
        pytest.param(httpx2.ReadError("reset"), True, id="read-error"),
        pytest.param(httpx2.RemoteProtocolError("closed"), True, id="remote-protocol-error"),
        pytest.param(restconf_error(status=408), True, id="status-408"),
        pytest.param(restconf_error(status=502), True, id="status-502"),
        pytest.param(restconf_error(status=503), True, id="status-503"),
        pytest.param(restconf_error(status=504), True, id="status-504"),
        pytest.param(httpx2.ConnectError("refused"), False, id="connect-error"),
        pytest.param(httpx2.ConnectTimeout("timed out"), False, id="connect-timeout"),
        pytest.param(httpx2.PoolTimeout("no connection"), False, id="pool-timeout"),
        pytest.param(httpx2.ProxyError("proxy refused"), False, id="proxy-error"),
        pytest.param(httpx2.UnsupportedProtocol("no scheme"), False, id="unsupported-protocol"),
        pytest.param(httpx2.LocalProtocolError("bad request"), False, id="local-protocol-error"),
        pytest.param(httpx2.WriteError("broken pipe"), False, id="write-error"),
        pytest.param(restconf_error(status=400, message="vlan not allowed"), False, id="nso-400"),
        pytest.param(restconf_error(status=500), False, id="nso-500"),
    ],
)
def test_activate_fails_when_the_service_is_not_in_nso(failure: Exception, warned: bool) -> None:
    """A failed create with no service in NSO fails the activate; the log warns only if the create may have landed.

    That is when it was sent and may have been carried out without an answer coming back.
    """
    backend = make_backend()
    backend.nso.post.side_effect = failure
    set_read(backend, NO_SUCH_SERVICE)
    with structlog.testing.capture_logs() as logs, pytest.raises(NsiException) as exc_info:
        backend.activate(*CALL_ARGS)
    assert exc_info.value.nsi_error is GenericRmError
    assert exc_info.value.__cause__ is failure
    assert (MAY_EXIST in events(logs)) is warned
    backend.nso.delete.assert_not_called()


DELETING_PRIMITIVES = pytest.mark.parametrize("primitive", ["deactivate", "terminate"])
"""The primitives that delete the service of the connection."""


@DELETING_PRIMITIVES
def test_primitive_deletes_the_service_after_reading_it_with_the_write_client(primitive: str) -> None:
    """The service is read first, with the client for writes so that a slow read does not fail a deactivate."""
    backend = make_backend()
    set_delete_read(backend, service_response())
    assert getattr(backend, primitive)(*CALL_ARGS) is None
    backend.nso.session.get.assert_called_once_with(READ_URL)
    backend.nso_query.session.get.assert_not_called()
    backend.nso.delete.assert_called_once_with(SERVICE_ENTRY, CIRCUIT_ID)


@DELETING_PRIMITIVES
def test_primitive_of_a_service_that_is_gone_succeeds(primitive: str) -> None:
    """A service that NSO says it does not have counts as deleted: a deactivate after a terminate succeeds."""
    backend = make_backend()
    set_delete_read(backend, NO_SUCH_SERVICE)
    with structlog.testing.capture_logs() as logs:
        assert getattr(backend, primitive)(*CALL_ARGS) is None
    assert "service not in NSO, nothing to delete" in events(logs)
    backend.nso.delete.assert_not_called()


@DELETING_PRIMITIVES
def test_primitive_of_a_service_that_went_after_the_read_succeeds(primitive: str) -> None:
    """A service that is gone between the read and the delete is as good as deleted."""
    backend = make_backend()
    set_delete_read(backend, service_response())
    backend.nso.delete.side_effect = NotFoundError(NO_SUCH_SERVICE)
    with structlog.testing.capture_logs() as logs:
        assert getattr(backend, primitive)(*CALL_ARGS) is None
    assert "service not in NSO, nothing to delete" in events(logs)


@pytest.mark.parametrize(
    "primitive, fails",
    [
        pytest.param("terminate", False, id="terminate-leaves-it-alone"),
        pytest.param("deactivate", True, id="deactivate-fails"),
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(service_body(src_port_id="port-x"), id="other-source-port"),
        pytest.param(service_body(src_vlan=11), id="other-source-vlan"),
        pytest.param(service_body(dst_port_id="port-x"), id="other-destination-port"),
        pytest.param(service_body(dst_vlan=21), id="other-destination-vlan"),
        pytest.param(without_bandwidth(service_body(src_port_id="port-x")), id="other-route-and-no-bandwidth"),
    ],
)
def test_primitive_does_not_delete_the_service_of_another_connection(
    primitive: str, fails: bool, body: Dict[str, Any]
) -> None:
    """A service with the id but another route is not ours: a terminate is done, a deactivate fails, as it would lie."""
    backend = make_backend()
    set_delete_read(backend, service_response(body))
    outcome = pytest.raises(NsiException) if fails else nullcontext()
    with structlog.testing.capture_logs() as logs, outcome:
        assert getattr(backend, primitive)(*CALL_ARGS) is None
    assert NOT_DELETED in events(logs)
    backend.nso.delete.assert_not_called()


def test_deactivate_of_the_service_of_another_connection_fails_with_a_reason() -> None:
    """The requester gets an RM error that says what is wrong, not a confirmation for a circuit that is still up."""
    backend = make_backend()
    set_delete_read(backend, service_response(service_body(src_port_id="port-x")))
    with pytest.raises(NsiException) as exc_info:
        backend.deactivate(*CALL_ARGS)
    assert exc_info.value.nsi_error is GenericRmError
    assert "other ports or VLANs" in exc_info.value.extra_info


@DELETING_PRIMITIVES
@pytest.mark.parametrize(
    "body, warning",
    [
        pytest.param(service_body(bandwidth=1000), None, id="other-bandwidth"),
        pytest.param(without_bandwidth(service_body()), None, id="no-bandwidth"),
        pytest.param({}, UNKNOWN_OWNER, id="not-a-service"),
        pytest.param({"nsi-circuit:nsi-circuit": []}, UNKNOWN_OWNER, id="no-entry"),
        pytest.param(
            {"nsi-circuit:nsi-circuit": [{"circuit-id": CIRCUIT_ID}]}, UNKNOWN_OWNER, id="entry-without-route"
        ),
    ],
)
def test_primitive_deletes_a_service_that_has_other_bandwidth_or_cannot_be_compared(
    primitive: str, body: Dict[str, Any], warning: Optional[str]
) -> None:
    """Bandwidth is not compared, as a modify never reaches NSO; what cannot be compared is deleted with a warning."""
    backend = make_backend()
    set_delete_read(backend, service_response(body))
    with structlog.testing.capture_logs() as logs:
        assert getattr(backend, primitive)(*CALL_ARGS) is None
    backend.nso.delete.assert_called_once_with(SERVICE_ENTRY, CIRCUIT_ID)
    assert (UNKNOWN_OWNER in events(logs)) is (warning is not None)
    assert NOT_DELETED not in events(logs)


@DELETING_PRIMITIVES
@pytest.mark.parametrize(
    "read, delete_error, event",
    [
        pytest.param(proxy_404(), None, "cannot get service", id="read"),
        pytest.param(service_response(), NotFoundError(proxy_404()), "cannot delete service", id="delete"),
    ],
)
def test_primitive_fails_on_a_404_that_is_not_from_nso(
    primitive: str, read: httpx2.Response, delete_error: Optional[Exception], event: str
) -> None:
    """The 404 of an ingress without a route says nothing about the service, so the circuit may still carry traffic."""
    backend = make_backend()
    set_delete_read(backend, read)
    backend.nso.delete.side_effect = delete_error
    with structlog.testing.capture_logs() as logs, pytest.raises(NsiException) as exc_info:
        getattr(backend, primitive)(*CALL_ARGS)
    assert exc_info.value.nsi_error is GenericRmError
    assert event in events(logs)
    assert "service not in NSO, nothing to delete" not in events(logs)


@DELETING_PRIMITIVES
@pytest.mark.parametrize("unreadable", READ_FAILURES)
def test_primitive_that_cannot_read_the_service_fails_without_deleting(primitive: str, unreadable: Any) -> None:
    """What is not known about the service is not deleted; the failure leaves a terminate to be retried."""
    backend = make_backend()
    set_delete_read(backend, unreadable)
    with pytest.raises(NsiException) as exc_info:
        getattr(backend, primitive)(*CALL_ARGS)
    assert exc_info.value.nsi_error is GenericRmError
    backend.nso.delete.assert_not_called()


@DELETING_PRIMITIVES
@pytest.mark.parametrize("failure", FAILURES)
def test_primitive_failure_is_raised_once(primitive: str, failure: Exception) -> None:
    """Any other failure of the delete fails the primitive; the delete is not repeated."""
    backend = make_backend()
    set_delete_read(backend, service_response())
    backend.nso.delete.side_effect = failure
    with pytest.raises(NsiException) as exc_info:
        getattr(backend, primitive)(*CALL_ARGS)
    assert exc_info.value.nsi_error is GenericRmError
    backend.nso.delete.assert_called_once()


@DELETING_PRIMITIVES
@pytest.mark.parametrize("circuit_id", [pytest.param(None, id="none"), pytest.param("", id="empty")])
def test_primitive_without_circuit_id_does_not_contact_nso(primitive: str, circuit_id: Optional[str]) -> None:
    """The circuit id is set at provision: without one the connection never had a service."""
    backend = make_backend()
    assert getattr(backend, primitive)(*CALL_ARGS[:-1], circuit_id) is None
    backend.nso.delete.assert_not_called()
    backend.nso.session.get.assert_not_called()
    backend.nso_query.session.get.assert_not_called()


def test_terminate_can_be_retried_after_a_failed_delete() -> None:
    """A delete that failed after NSO carried it out leaves a retry that finds the service gone and succeeds."""
    backend = make_backend()
    backend.nso.session.get.side_effect = [service_response(), NO_SUCH_SERVICE]
    backend.nso.delete.side_effect = httpx2.ReadTimeout("timed out")
    with pytest.raises(NsiException):
        backend.terminate(*CALL_ARGS)
    assert backend.terminate(*CALL_ARGS) is None
    assert backend.nso.delete.call_count == 1


@pytest.mark.parametrize(
    "answer, expected",
    [
        pytest.param(service_response(), True, id="service-present"),
        pytest.param(NO_SUCH_SERVICE, False, id="service-gone"),
    ],
)
def test_health_check_follows_the_service(answer: httpx2.Response, expected: bool) -> None:
    """The connection is healthy while NSO has its service; the read client is used."""
    backend = make_backend(nso_health_check_misses=1)
    set_read(backend, answer)
    assert backend.health_check(*CALL_ARGS) is expected
    backend.nso_query.session.get.assert_called_once_with(READ_URL)
    backend.nso.session.get.assert_not_called()


@pytest.mark.parametrize(
    "answers, expected",
    [
        pytest.param([NO_SUCH_SERVICE] * 3, [True, True, False], id="third-miss-in-a-row"),
        pytest.param(
            [NO_SUCH_SERVICE, NO_SUCH_SERVICE, service_response(), *[NO_SUCH_SERVICE] * 3],
            [True, True, True, True, True, False],
            id="a-hit-resets-the-count",
        ),
        pytest.param(
            [NO_SUCH_SERVICE] * 3 + [NO_SUCH_SERVICE], [True, True, False, True], id="count-restarts-after-unhealthy"
        ),
    ],
)
def test_health_check_needs_misses_in_a_row_before_unhealthy(
    answers: List[httpx2.Response], expected: List[bool]
) -> None:
    """Unhealthy ends the connection for good, so a service must be missing several times in a row."""
    backend = make_backend()
    backend.nso_query.session.get.side_effect = answers
    assert [backend.health_check(*CALL_ARGS) for _ in answers] == expected


def test_health_check_error_neither_counts_as_a_miss_nor_resets_the_count() -> None:
    """A read that fails says nothing about the service: the misses before and after it still add up."""
    backend = make_backend()
    backend.nso_query.session.get.side_effect = [
        NO_SUCH_SERVICE,
        httpx2.ReadTimeout("timed out"),
        NO_SUCH_SERVICE,
        NO_SUCH_SERVICE,
    ]
    assert backend.health_check(*CALL_ARGS) is True
    with pytest.raises(NsiException):
        backend.health_check(*CALL_ARGS)
    assert backend.health_check(*CALL_ARGS) is True
    assert backend.health_check(*CALL_ARGS) is False


def test_health_check_counts_the_misses_of_each_circuit_separately() -> None:
    """One circuit that is missing twice does not bring the other one nearer to unhealthy."""
    backend = make_backend()
    backend.nso_query.session.get.return_value = NO_SUCH_SERVICE
    other = (*CALL_ARGS[:-1], "NSI_L2VPN_10001")
    assert [backend.health_check(*args) for args in (CALL_ARGS, other, CALL_ARGS, other)] == [True] * 4
    assert backend.health_check(*CALL_ARGS) is False


def test_health_check_misses_must_be_positive() -> None:
    """Zero misses would call every connection unhealthy without asking NSO."""
    with pytest.raises(ValidationError):
        make_backend(nso_health_check_misses=0)


class DropsKeyAfterSet(Dict[str, int]):
    """A ``_missed`` that another thread empties right after the count is stored, as a terminate does."""

    def __setitem__(self, key: str, value: int) -> None:
        """Store the count, then lose it."""
        super().__setitem__(key, value)
        self.pop(key)


def test_health_check_survives_a_terminate_that_resets_the_count() -> None:
    """A terminate that pops the count while the third miss is being handled does not fail the health check."""
    backend = make_backend(nso_health_check_misses=1)
    backend._missed = DropsKeyAfterSet()
    set_read(backend, NO_SUCH_SERVICE)
    assert backend.health_check(*CALL_ARGS) is False


@pytest.mark.parametrize("circuit_id", [pytest.param(None, id="none"), pytest.param("", id="empty")])
def test_health_check_without_circuit_id_raises_without_asking_nso(circuit_id: Optional[str]) -> None:
    """There is nothing to look for, which is no proof of anything: the check fails and leaves the connection alone."""
    backend = make_backend()
    with pytest.raises(NsiException) as exc_info:
        backend.health_check(*CALL_ARGS[:-1], circuit_id)
    assert exc_info.value.nsi_error is GenericRmError
    backend.nso_query.session.get.assert_not_called()


@pytest.mark.parametrize("unreadable", READ_FAILURES)
def test_health_check_error_raises_instead_of_unhealthy(unreadable: Any) -> None:
    """A failed read is no proof that the service is gone: it raises, which leaves the connection as it is.

    This includes a 404 that does not come from NSO, which would otherwise end every connection for good.
    """
    backend = make_backend()
    set_read(backend, unreadable)
    with pytest.raises(NsiException) as exc_info:
        backend.health_check(*CALL_ARGS)
    assert exc_info.value.nsi_error is GenericRmError


def test_circuit_id_is_encoded_in_the_url_of_a_read() -> None:
    """A circuit id with characters that are special in a URL still addresses its own service."""
    backend = make_backend()
    set_read(backend, service_response())
    backend.health_check(*CALL_ARGS[:-1], "a/b c")
    backend.nso_query.session.get.assert_called_once_with(NSO_URL + SERVICE_ENTRY.format("a%2Fb%20c"))


@pytest.mark.parametrize(
    "failure, reason",
    [
        pytest.param(httpx2.ReadTimeout("timed out"), "timed out", id="transport-error"),
        pytest.param(httpx2.ReadTimeout(""), "ReadTimeout", id="transport-error-without-message"),
        pytest.param(httpx2.InvalidURL("bad url"), "bad url", id="invalid-url"),
        pytest.param(
            restconf_error(status=500, message="device unreachable"), "application: device unreachable", id="nso-error"
        ),
        pytest.param(
            json.JSONDecodeError("Expecting value", "<html>", 0),
            "Expecting value: line 1 column 1 (char 0)",
            id="not-json",
        ),
        pytest.param(
            UnicodeDecodeError("utf-8", b"\xc3\x28", 0, 1, "invalid continuation byte"),
            "'utf-8' codec can't decode byte 0xc3 in position 0: invalid continuation byte",
            id="not-utf8",
        ),
    ],
)
def test_nso_errors_become_nsi_exceptions(failure: Exception, reason: str) -> None:
    """Every kind of NSO failure is logged and raised as an NSI exception with the reason."""
    backend = make_backend()
    backend.nso.post.side_effect = failure
    with structlog.testing.capture_logs() as logs, pytest.raises(NsiException) as exc_info:
        backend.topology()
    assert exc_info.value.nsi_error is GenericRmError
    assert exc_info.value.extra_info == reason
    assert exc_info.value.__cause__ is failure
    assert any(log["event"] == "cannot get topology" and log["reason"] == reason for log in logs)


def test_long_reason_is_shortened_for_the_requester_only() -> None:
    """A whole HTML page from a proxy does not become the error message; the log keeps all of it."""
    backend = make_backend()
    backend.nso.post.side_effect = restconf_error(message="x" * 5000)
    with structlog.testing.capture_logs() as logs, pytest.raises(NsiException) as exc_info:
        backend.topology()
    assert len(exc_info.value.extra_info) == MAX_REASON_LENGTH
    assert exc_info.value.extra_info.endswith("...")
    assert next(log["reason"] for log in logs if log["event"] == "cannot get topology").endswith("x" * 5000)


def test_other_errors_are_not_wrapped() -> None:
    """A bug is not an NSO failure: it keeps its type."""
    backend = make_backend()
    backend.nso.post.side_effect = KeyError("bug")
    with pytest.raises(KeyError):
        backend.topology()


@pytest.mark.parametrize(
    "primitive, client, read, event",
    [
        pytest.param("activate", "nso_query", NO_SUCH_SERVICE, "cannot create service", id="activate"),
        pytest.param("deactivate", "nso", service_response(), "cannot delete service", id="deactivate"),
        pytest.param("terminate", "nso", service_response(), "cannot delete service", id="terminate"),
    ],
)
def test_failed_call_is_logged_with_circuit_and_connection(
    primitive: str, client: str, read: httpx2.Response, event: str
) -> None:
    """A failure can be matched to its connection and circuit without debug logging."""
    backend = make_backend()
    backend.nso.post.side_effect = backend.nso.delete.side_effect = httpx2.ReadTimeout("timed out")
    set_read(backend, read, client)
    with (
        structlog.testing.capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs,
        pytest.raises(NsiException),
    ):
        getattr(backend, primitive)(*CALL_ARGS)
    entry = next(log for log in logs if log["event"] == event)
    assert (entry["primitive"], entry["circuit_id"], entry["connection_id"]) == (
        primitive,
        CIRCUIT_ID,
        str(CALL_ARGS[0]),
    )


def test_clients_have_their_own_timeouts(tmp_path: Path) -> None:
    """The client for writes waits for a commit; the one for reads gives up after ``nso_query_timeout``."""
    env_file = tmp_path / "nso.env"
    env_file.write_text("nso_username=user\nnso_password=password\nnso_verify_ssl=False\nnso_query_timeout=7\n")
    with (
        patch.object(nso_module, "find_file", return_value=env_file),
        patch.object(nso_module, "NSOClient", side_effect=lambda **_: MagicMock()) as client,
    ):
        backend = Backend()
    write_timeout, query_timeout = (call.kwargs["timeout"] for call in client.call_args_list)
    assert (write_timeout.connect, write_timeout.read, write_timeout.write) == (10.0, 120.0, 120.0)
    assert (query_timeout.connect, query_timeout.read, query_timeout.write) == (10.0, 7.0, 7.0)
    assert backend.nso is not backend.nso_query
