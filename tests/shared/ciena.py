"""A fake NETCONF session to a Ciena 8190, for the tests of its backend.

The device keeps its classifiers, flow points and forwarding domains and has a candidate datastore, so that the
tests can follow what a sequence of requests leaves behind, which a mock that returns canned XML cannot.
"""

from copy import deepcopy
from itertools import chain
from threading import RLock
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock
from uuid import uuid4

import structlog
import xmltodict
from ncclient.operations import RPCError
from ncclient.xml_ import to_ele

from supa.nrm.backend import STP
from supa.nrm.backends.ciena8190 import Backend, BackendSettings, Ciena8190

CANDIDATE_CAPABILITY = "urn:ietf:params:netconf:capability:candidate:1.0"
ITEMS = {"classifiers": "classifier", "fps": "fp", "fds": "fd"}
TABLES = {
    Ciena8190.GET_CLASSIFIERS: "classifiers",
    Ciena8190.GET_FLOW_POINTS: "fps",
    Ciena8190.GET_FORWARDING_DOMAINS: "fds",
}
NAMESPACES = {table: xmltodict.parse(get)[table]["@xmlns"] for get, table in TABLES.items()}
CIRCUIT = {"src_port_id": "22", "src_vlan": 2394, "dst_port_id": "23", "dst_vlan": 2394}
"""The route of the circuits in the tests: from port 22 (STP ams) to port 23 (STP nyc) on VLAN 2394."""
FORWARDING_DOMAIN = "opennsa-ams-nyc-2394-2394"
"""The name that ``activate`` gives the forwarding domain of ``CIRCUIT`` on the topology of ``TopologyBackend``."""


class TopologyBackend(Backend):
    """Backend with a fixed topology instead of the one from the database."""

    def topology(self) -> List[STP]:
        """Return two STPs, one with a VLAN range and one with a list of VLANs."""
        return [
            STP(stp_id="ams", port_id="22", vlans="2300-2400"),
            STP(stp_id="nyc", port_id="23", vlans="2394,3000-3100"),
        ]


def connection_args(circuit_id: str | None = "circuit", **overrides: Any) -> Dict[str, Any]:
    """Return the backend method arguments for ``CIRCUIT``."""
    return {"connection_id": uuid4(), "bandwidth": 1000, **CIRCUIT, "circuit_id": circuit_id, **overrides}


def new_backend(session: Any) -> Backend:
    """Build a backend on ``session`` without ``ciena8190.env`` discovery or a connection to a device."""
    backend = object.__new__(TopologyBackend)
    backend.log = structlog.get_logger()
    backend._settings = BackendSettings(host="device.test", port=830, username="supa", password="secret")  # noqa: S106
    backend._manager = session
    backend._lock = RLock()
    backend._patient = False
    backend._missed = {}
    backend._health_read = None
    return backend


def rpc_error(message: str) -> RPCError:
    """Build the error of an ``rpc-error`` reply, which is how a device refuses a request."""
    return RPCError(
        to_ele(
            "<rpc-error xmlns='urn:ietf:params:xml:ns:netconf:base:1.0'>"
            "<error-type>application</error-type><error-tag>operation-failed</error-tag>"
            f"<error-severity>error</error-severity><error-message>{message}</error-message></rpc-error>"
        )
    )


class FakeDevice:
    """A NETCONF session to a device that keeps its objects.

    With a candidate datastore an edit waits for ``commit`` and ``discard_changes`` drops it; without one it applies
    at once. Deleting an object that is not there is refused, as ``operation="delete"`` is on the device.
    ``faults`` maps an operation to the exceptions its next calls raise, ``None`` for a call that goes through.
    """

    def __init__(self, candidate: bool = True) -> None:
        """Start with an empty device."""
        self.server_capabilities = [CANDIDATE_CAPABILITY] if candidate else []
        self.running: Dict[str, Dict[str, Dict[str, Any]]] = {table: {} for table in ITEMS}
        self.candidate = deepcopy(self.running)
        self.faults: Dict[str, List[Optional[Exception]]] = {}
        self.timeout: Optional[float] = None
        self.timeouts: List[Tuple[str, Optional[float]]] = []
        self.session = MagicMock(name="session")

    @property
    def calls(self) -> List[str]:
        """Return the operations that were called, in order."""
        return [operation for operation, _ in self.timeouts]

    def _enter(self, operation: str) -> None:
        """Record a call and the timeout it was made with, and raise the fault that is due for it."""
        self.timeouts.append((operation, self.timeout))
        fault = self.faults[operation].pop(0) if self.faults.get(operation) else None
        if fault is not None:
            raise fault

    def edit_config(self, target: str, config: str) -> None:
        """Apply the edit to the candidate datastore, or to the running one when that is the target."""
        self._enter("edit_config")
        store = self.candidate if target == Ciena8190.CANDIDATE else self.running
        body = xmltodict.parse(config)["config"]
        table = next(key for key in body if key in ITEMS)
        item = dict(body[table][ITEMS[table]])
        operation, name = item.pop("@operation"), item["name"]
        match operation:
            case "delete" if name not in store[table]:
                raise rpc_error(f"data-missing: {name}")
            case "delete":
                del store[table][name]
            case _:
                store[table][name] = {**store[table].get(name, {}), **item}

    def get(self, subtree: tuple) -> SimpleNamespace:
        """Return one table of the running datastore as the device does."""
        self._enter("get")
        table = TABLES[subtree[1]]
        items = list(self.running[table].values())
        content = {"@xmlns": NAMESPACES[table], **({ITEMS[table]: items} if items else {})}
        return SimpleNamespace(data_xml=xmltodict.unparse({"data": {table: content}}, full_document=False))

    def validate(self, source: str) -> None:
        """Accept the configuration."""
        self._enter("validate")

    def commit(self) -> None:
        """Make the candidate datastore the running one."""
        self._enter("commit")
        self.running = deepcopy(self.candidate)

    def discard_changes(self) -> None:
        """Drop the edits that were not committed."""
        self._enter("discard_changes")
        self.candidate = deepcopy(self.running)

    def add(self, table: str, name: str, **fields: Any) -> None:
        """Put an object on the device, as if it had been there before the test."""
        for datastore in (self.running, self.candidate):
            datastore[table][name] = {"name": name, **fields}

    def add_circuit(
        self, src_port: str = "22", dst_port: str = "23", vlan: int = 2394, fd: Optional[str] = None
    ) -> str:
        """Put the objects of a circuit on the device and return the name of its forwarding domain."""
        fd = fd or f"FD-{src_port}-{dst_port}"
        self.add("fds", fd)
        for port in (src_port, dst_port):
            self.add("classifiers", f"CL-{port}-{vlan}", **{"filter-entry": {"vtags": {"vlan-id": str(vlan)}}})
            self.add(
                "fps",
                f"FP-{port}-{vlan}",
                **{"fd-name": fd, "logical-port": port, "classifier-list": f"CL-{port}-{vlan}"},
            )
        return fd

    def clear(self) -> None:
        """Remove every object, as if the device was reset."""
        for table in chain(self.running.values(), self.candidate.values()):
            table.clear()

    def left(self) -> Dict[str, List[str]]:
        """Return the names of the objects in the running datastore, per table, without the empty tables."""
        return {table: sorted(objects) for table, objects in self.running.items() if objects}
