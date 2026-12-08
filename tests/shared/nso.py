"""Builders for the NSO backend tests: a ``Backend`` with mocked clients and the answers NSO gives (RFC 8040)."""

import threading
from typing import Any, Dict, Optional
from unittest.mock import MagicMock

import httpx2
import structlog
from nso_client import RestConfError

from supa.nrm.backends.nso import Backend, BackendSettings

CIRCUIT_ID = "NSI_L2VPN_10000"
SERVICE_ENTRY = "/tailf-ncs:services/nsi-circuit:nsi-circuit={}"  # not imported, so a changed path fails the tests
NSO_URL = "https://nso.test/restconf/data"
READ_URL = NSO_URL + SERVICE_ENTRY.format(CIRCUIT_ID)
REQUEST = httpx2.Request("GET", "https://nso.test/restconf")
YANG_DATA_JSON = {"content-type": "application/yang-data+json"}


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
