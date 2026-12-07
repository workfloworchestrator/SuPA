#  Copyright 2025 Internet2.
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

import re
import threading
from typing import Callable, Dict, Iterable, List, Optional, Tuple, TypeVar
from urllib.parse import quote
from uuid import UUID

import httpx2
from httpx2 import BasicAuth
from nso_client import NotFoundError, NSOClient, RestConfError, YangData
from pydantic import PositiveInt
from pydantic_settings import BaseSettings
from sqlalchemy import select
from structlog.contextvars import bound_contextvars

from supa import settings
from supa.connection.error import GenericRmError
from supa.db.model import Connection
from supa.db.session import db_session
from supa.job.shared import NsiException
from supa.nrm.backend import STP, BaseBackend
from supa.util.find import find_file

SERVICE_ENTRY = "/tailf-ncs:services/nsi-circuit:nsi-circuit={}"
"""RESTCONF path of one ``nsi-circuit`` service; the circuit id is the path parameter."""

MAX_REASON_LENGTH = 200
"""Longest error reason handed to the requester, as NSO or a proxy may answer with a whole HTML page."""

RESTCONF_MEDIA_TYPE = "application/yang-data"
"""Start of the Content-Type of every RESTCONF answer, an error answer included (RFC 8040)."""

LOST_ANSWER_STATUSES = frozenset({408, 502, 503, 504})
"""Statuses that a proxy in front of NSO answers when it got no answer from NSO."""

T = TypeVar("T")

Route = Tuple[str, int, str, int]
"""Source port and VLAN, and destination port and VLAN, of a service."""


def _shorten(reason: str) -> str:
    """Cut ``reason`` to ``MAX_REASON_LENGTH`` characters."""
    return reason if len(reason) <= MAX_REASON_LENGTH else f"{reason[: MAX_REASON_LENGTH - 3]}..."


def _is_restconf_answer(response: httpx2.Response) -> bool:
    """Tell whether NSO itself gave ``response``, not a proxy or ingress in front of it."""
    return response.headers.get("content-type", "").startswith(RESTCONF_MEDIA_TYPE)


def _answer_lost(failure: NsiException) -> bool:
    """Tell whether the request behind ``failure`` was sent and may have been carried out, without an answer."""
    match failure.__cause__:
        case httpx2.ReadTimeout() | httpx2.ReadError() | httpx2.RemoteProtocolError():
            return True
        case RestConfError(response=response):
            return response.status_code in LOST_ANSWER_STATUSES
        case _:
            return False


def _service_ends(service: YangData) -> Optional[Tuple[Route, Optional[int]]]:
    """Return the route and the bandwidth of a service as read from NSO, or ``None`` when it has no route.

    The bandwidth is an optional leaf of the service, so it can be missing; the route is read without it.
    """
    match service:
        case {
            "nsi-circuit:nsi-circuit": [
                {
                    "src-port-id": {"interface": str() as src_port_id, "vlan-id": int() as src_vlan},
                    "dst-port-id": {"interface": str() as dst_port_id, "vlan-id": int() as dst_vlan},
                    **rest,
                }
            ]
        }:
            route: Route = (src_port_id, src_vlan, dst_port_id, dst_vlan)
            match rest.get("bandwidth"):
                case int() as bandwidth:
                    return route, bandwidth
            return route, None
        case _:
            return None


def _circuit_numbers(prefix: str, circuit_ids: Iterable[str]) -> List[int]:
    """Return the numbers of the circuit ids that consist of ``prefix`` and a number; skip all others."""
    pattern = re.compile(re.escape(prefix) + "([0-9]+)")
    return [int(match[1]) for circuit_id in circuit_ids if (match := pattern.fullmatch(circuit_id))]


class BackendSettings(BaseSettings):
    """Backend settings with default values.

    See also: the ``src/supa/nrm/backends/nso.env`` file
    """

    nso_url: str = "https://localhost:8443"
    nso_username: str
    nso_password: str
    nso_verify_ssl: bool
    nso_circuit_id_prefix: str = "NSI_L2VPN_"
    nso_circuit_id_start: int = 10000
    nso_connect_timeout: float = 10.0
    nso_read_timeout: float = 120.0
    nso_write_timeout: float = 120.0
    nso_query_timeout: float = 12.0
    nso_health_check_misses: PositiveInt = 3


class Backend(BaseBackend):
    """NSO backend interface."""

    nso: NSOClient
    nso_query: NSOClient
    """Client for single reads, with ``nso_query_timeout`` instead of the timeouts that wait for a commit."""

    _last_circuit_number: Optional[int] = None

    def __init__(self) -> None:
        """Load properties from 'nso.env'."""
        super(Backend, self).__init__()
        self.log.info("Loading NSO backend")
        self.backend_settings = BackendSettings(_env_file=(env_file := find_file("nso.env")))  # type: ignore[call-arg]

        self.log.info("Read backend properties", path=str(env_file))

        self.nso = self._new_client(self.backend_settings.nso_read_timeout, self.backend_settings.nso_write_timeout)
        self.nso_query = self._new_client(
            self.backend_settings.nso_query_timeout, self.backend_settings.nso_query_timeout
        )
        self._circuit_id_lock = threading.Lock()
        self._missed: Dict[str, int] = {}

    def _new_client(self, read: float, write: float) -> NSOClient:
        return NSOClient(
            nso_url=self.backend_settings.nso_url,
            auth=BasicAuth(
                self.backend_settings.nso_username,
                self.backend_settings.nso_password,
            ),
            verify=self.backend_settings.nso_verify_ssl,
            logger=self.log,
            timeout=httpx2.Timeout(
                connect=self.backend_settings.nso_connect_timeout, read=read, write=write, pool=10.0
            ),
        )

    def _call(self, event: str, send: Callable[[], T]) -> T:
        """Run one NSO request; log a failure as ``event`` and raise it as ``NsiException``.

        A transport error, an error answer of NSO or an answer that is not JSON is raised as
        ``NsiException(GenericRmError, reason)``, as the wfo backend does.
        """
        try:
            return send()
        except (httpx2.HTTPError, httpx2.InvalidURL, RestConfError, ValueError) as exc:
            reason = str(exc) or type(exc).__name__
            self.log.warning(event, reason=reason)
            raise NsiException(GenericRmError, _shorten(reason)) from exc

    def _service_create(
        self,
        circuit_id: str,
        topology: str,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        bandwidth: int,
    ) -> None:
        self.log.info("Create service in NSO")

        payload: YangData = {
            "nsi-circuit:nsi-circuit": [
                {
                    "circuit-id": circuit_id,
                    "topology": topology,
                    "admin-state": "in-service",
                    "src-port-id": {
                        "interface": src_port_id,
                        "vlan-id": src_vlan,
                    },
                    "dst-port-id": {
                        "interface": dst_port_id,
                        "vlan-id": dst_vlan,
                    },
                    "bandwidth": bandwidth,
                }
            ]
        }

        self._call("cannot create service", lambda: self.nso.post(path="/tailf-ncs:services/", payload=payload))

    def _read_service(self, client: NSOClient, circuit_id: str) -> Optional[YangData]:
        """Read the service of ``circuit_id``; ``None`` when NSO answers that it has no such service.

        NSOClient.get returns ``None`` for any 404, one from an ingress or proxy included, and a service that is
        taken for gone ends its connection. So this reads with the session of the client and accepts only a 404
        that is a RESTCONF answer. Anything else that is not a success raises.
        """
        url = client.nso_url + SERVICE_ENTRY.format(quote(circuit_id, safe=""))
        response = client.session.get(url)
        self.log.debug("NSO Query", method="GET", url=url, status_code=response.status_code)
        if response.is_success:
            return response.json()  # type: ignore[no-any-return]
        if response.status_code == 404 and _is_restconf_answer(response):
            return None
        raise RestConfError(response)

    def _get_service(self, circuit_id: str, client: Optional[NSOClient] = None) -> Optional[YangData]:
        """Read the service of ``circuit_id``, with the read client unless ``client`` is given."""
        reader = self.nso_query if client is None else client
        return self._call("cannot get service", lambda: self._read_service(reader, circuit_id))

    def _service_kept(self, circuit_id: str, route: Route, bandwidth: int, failure: NsiException) -> bool:
        """Tell whether the service is in NSO although creating it failed.

        Only a service with the requested route and bandwidth is kept. One with another is not ours, an id that is
        used twice for instance, and adopting it would let a terminate delete it. An NSO that cannot be asked counts
        as no; the log then says that the service may exist.
        """
        try:
            service = self._get_service(circuit_id)
        except NsiException:  # logged by _call
            self._warn_service_may_exist()
            return False
        if service is None:
            if _answer_lost(failure):
                self._warn_service_may_exist()
            return False
        if (found := _service_ends(service)) != (route, bandwidth):
            self.log.warning(
                "the circuit id is in use in NSO by another service", found=found, requested=(route, bandwidth)
            )
            return False
        self.log.warning("create failed, but the service is in NSO", reason=failure.extra_info)
        return True

    def _warn_service_may_exist(self) -> None:
        self.log.warning("the service may exist or still appear in NSO")

    def _get_next_circuit_id(self) -> str:
        """Return the prefix and the number after the highest one in use.

        Ids in the SuPA DB that are not the prefix and a number are left out. The number handed out last counts as
        well, as the provision job stores it only when it ends; the lock keeps concurrent provisions apart. The
        table is read outside the lock: the last number covers every id of this process, so a stale read of the
        table cannot hand one out twice.
        """
        self.log.info("Get next circuit_id from SuPA DB")
        prefix = self.backend_settings.nso_circuit_id_prefix

        with db_session() as session:
            ids = session.scalars(select(Connection.circuit_id).where(Connection.circuit_id.is_not(None))).all()
        numbers = _circuit_numbers(prefix, ids)  # type: ignore[arg-type]
        with self._circuit_id_lock:
            if self._last_circuit_number is not None:
                numbers.append(self._last_circuit_number)
            self._last_circuit_number = max(numbers) + 1 if numbers else self.backend_settings.nso_circuit_id_start
            return f"{prefix}{self._last_circuit_number}"

    def _service_delete(self, circuit_id: str, route: Route, *, leave_foreign: bool) -> None:
        """Delete the service of ``circuit_id``, if it has the route of the connection.

        A service with another route is not ours, as when an id is used twice. It is left alone if ``leave_foreign``,
        and otherwise the delete fails, as a deactivate that confirms leaves the circuit up. The bandwidth is not
        compared: a bandwidth change of an active connection never reaches NSO, as no backend implements ``modify``,
        so the connection can hold another bandwidth than its own service. A service whose route cannot be read is
        deleted, as there is nothing to compare. The service is read with the client for writes: a read that times
        out too soon would fail a deactivate for good. Without a circuit id there is nothing to delete.
        """
        if not circuit_id:
            self.log.info("Connection has no circuit id, nothing to delete")
            return
        self.log.info("Delete service in NSO")
        self._missed.pop(circuit_id, None)
        service = self._get_service(circuit_id, self.nso)
        if service is None:
            self.log.info("service not in NSO, nothing to delete")
            return
        found = _service_ends(service)
        if found is None:
            self.log.warning("cannot tell whose service this is, deleting it")
        elif found[0] != route:
            self.log.warning(
                "the circuit id is in use in NSO by another service, not deleting", found=found[0], requested=route
            )
            if leave_foreign:
                return
            raise NsiException(GenericRmError, "the service in NSO has other ports or VLANs than the connection")

        def delete() -> None:
            try:
                self.nso.delete(SERVICE_ENTRY, circuit_id)
            except NotFoundError as exc:
                if not _is_restconf_answer(exc.response):  # a 404 of a proxy says nothing about the service
                    raise
                self.log.info("service not in NSO, nothing to delete")  # gone since the read

        self._call("cannot delete service", delete)

    def _get_topology(self) -> List[STP]:
        self.log.info("Get topology from NSO")
        ports: List[STP] = []

        payload: YangData = {"input": {"name": settings.topology}}

        nso_stp = self._call(
            "cannot get topology",
            lambda: self.nso.post(path="/common:workflow/nsi-circuit:get-nsi-stp", payload=payload),
        )
        self.log.debug("NSO STPs", nso_stp=nso_stp)

        if nso_stp is None:
            self.log.error(
                "NSO returned no data for topology request",
                topology=settings.topology,
                payload=payload,
            )
            raise ValueError(
                f"NSO returned no data for topology {settings.topology}. "
                "Check that the topology exists in NSO and the configuration is correct."
            )

        if "nsi-circuit:output" not in nso_stp or "stp-list" not in nso_stp.get("nsi-circuit:output", {}):
            self.log.error(
                "NSO response missing expected structure",
                nso_stp=nso_stp,
                topology=settings.topology,
            )
            raise ValueError(f"NSO response missing 'nsi-circuit:output' or 'stp-list'. Response: {nso_stp}")

        for stp in nso_stp["nsi-circuit:output"]["stp-list"]:
            ports.append(
                STP(
                    stp_id=stp["stp-id"],
                    port_id=stp["port-id"],
                    vlans=stp["vlans"],
                    description=stp.get("description"),
                    bandwidth=stp.get("bandwidth", 1000000000),
                    is_alias_in=stp.get("is-alias-in"),
                    is_alias_out=stp.get("is-alias-out"),
                )
            )
        return ports

    def provision(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> Optional[str]:
        """Provision resources in NRM."""
        with bound_contextvars(primitive="provision"):
            self.log.info(
                "Provision circuit_id in connections table",
                connection_id=str(connection_id),
            )
            circuit_id = self._get_next_circuit_id()
            self.log.info("Provisioning circuit_id", circuit_id=circuit_id)
            return circuit_id

    def activate(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> Optional[str]:
        """Activate resources in NRM.

        A create that fails is followed by a read of the service. One that is in NSO with the requested route and
        bandwidth is kept and its id returned, see the activate contract in CLAUDE.md; this also covers a create that
        is run again after a restart.
        """
        with bound_contextvars(primitive="activate", circuit_id=circuit_id, connection_id=str(connection_id)):
            self.log.debug(
                "Activate resource",
                bandwidth=bandwidth,
                src_port_id=src_port_id,
                src_vlan=src_vlan,
                dst_port_id=dst_port_id,
                dst_vlan=dst_vlan,
            )
            route: Route = (src_port_id, src_vlan, dst_port_id, dst_vlan)
            try:
                self._service_create(circuit_id, settings.topology, *route, bandwidth)
            except NsiException as failure:
                if not self._service_kept(circuit_id, route, bandwidth, failure):
                    raise
            return circuit_id

    def deactivate(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> Optional[str]:
        """Deactivate resources in NRM.

        A service that is not in NSO counts as deactivated, so a deactivate that runs again after a restart, or for a
        service that was removed by hand, succeeds. A service with another route than the connection fails the
        deactivate: it was not ours, or NSO shows it in a form we do not recognise, and confirming would leave the
        circuit up. A delete that fails is not repeated: ``DeactivateFailed`` is final, and a later terminate removes
        the service.
        """
        with bound_contextvars(primitive="deactivate", circuit_id=circuit_id, connection_id=str(connection_id)):
            self.log.debug(
                "Deactivate resource",
                bandwidth=bandwidth,
                src_port_id=src_port_id,
                src_vlan=src_vlan,
                dst_port_id=dst_port_id,
                dst_vlan=dst_vlan,
            )
            self._service_delete(circuit_id, (src_port_id, src_vlan, dst_port_id, dst_vlan), leave_foreign=False)
            return None

    def health_check(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> bool:
        """Check if the connection/circuit is healthy in NRM.

        Only a service that NSO itself says it does not have is unhealthy, and only after ``nso_health_check_misses``
        checks in a row say so: unhealthy ends the connection for good, and a 404 can also come from NSO while it
        has no service model loaded. An error reading it, a 404 of a proxy included, raises and neither counts as a
        miss nor resets the count.
        """
        with bound_contextvars(primitive="health_check", circuit_id=circuit_id, connection_id=str(connection_id)):
            if not circuit_id:
                raise NsiException(GenericRmError, "connection has no circuit id")
            if self._get_service(circuit_id) is not None:
                self._missed.pop(circuit_id, None)
                self.log.debug("healthy")
                return True
            misses = self._missed[circuit_id] = self._missed.get(circuit_id, 0) + 1
            needed = self.backend_settings.nso_health_check_misses
            if misses < needed:
                self.log.warning("service not found in NSO, waiting for confirmation", misses=misses, needed=needed)
                return True
            self._missed.pop(circuit_id, None)
            self.log.warning("service not found in NSO, unhealthy", misses=misses)
            return False

    def terminate(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> Optional[str]:
        """Terminate resources in NRM.

        Delete the service, whatever the data plane state: a service that a failed activate or deactivate left in NSO
        goes here, where a failure leaves the reservation ``Terminating`` and can be retried, see the terminate
        contract in CLAUDE.md. A service that is not in NSO counts as deleted, so it is idempotent. A service of
        another connection that has the same id is left alone. The circuit id is set at provision, so without one
        the connection never had a service.
        """
        with bound_contextvars(primitive="terminate", circuit_id=circuit_id, connection_id=str(connection_id)):
            self._service_delete(circuit_id, (src_port_id, src_vlan, dst_port_id, dst_vlan), leave_foreign=True)
            return None

    def topology(self) -> List[STP]:
        """Get exposed topology from NRM."""
        with bound_contextvars(primitive="topology"):
            return self._get_topology()
