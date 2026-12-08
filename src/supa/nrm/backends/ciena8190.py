# Contributed by Andrew Lytvynov (CANARIE Inc.), 2025
import logging
from contextlib import suppress
from functools import wraps
from itertools import groupby
from operator import itemgetter
from threading import RLock, Thread
from typing import Any, Callable, Concatenate, Generator, Optional
from uuid import UUID, uuid4

import xmltodict
from ncclient import manager
from ncclient.operations import RPCError
from pydantic_settings import BaseSettings

from supa.connection.error import GenericRmError
from supa.job.shared import NsiException
from supa.nrm.backend import STP, BaseBackend
from supa.util.find import find_file
from supa.util.vlan import VlanRanges

logging.getLogger("ncclient").setLevel(logging.WARNING)


class BackendSettings(BaseSettings):
    """Settings for the Ciena 8190 backend."""

    host: str = ""
    port: int = 0
    username: str = ""
    password: str = ""
    rpc_timeout: float = 60.0  # seconds to wait for the answer to a request that changes the device, a commit included
    read_timeout: float = 12.0  # seconds to wait for the answer to a read or a discard, which are quick


class Ciena8190:
    """Ciena 8190 NETCONF XML templates."""

    CANDIDATE = "candidate"
    RUNNING = "running"
    CONFIG = """
      <config xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">
        {config}
      </config>
    """

    # Classifiers
    GET_CLASSIFIERS = """
      <classifiers xmlns="urn:ciena:params:xml:ns:yang:ciena-pn::ciena-mef-classifier" />
    """
    CREATE_CLASSIFIER = """
      <classifiers xmlns="urn:ciena:params:xml:ns:yang:ciena-pn::ciena-mef-classifier">
        <classifier operation="{operation}">
          <name>{name}</name>
          <filter-entry>
            <filter-parameter>vtag-stack</filter-parameter>
            <vtags>
              <tag>1</tag>
              <vlan-id>{vlan}</vlan-id>
            </vtags>
          </filter-entry>
        </classifier>
      </classifiers>
    """
    DELETE_CLASSIFIER = """
      <classifiers xmlns="urn:ciena:params:xml:ns:yang:ciena-pn::ciena-mef-classifier">
        <classifier operation="delete">
          <name>{name}</name>
        </classifier>
      </classifiers>
    """

    # Flow Points
    GET_FLOW_POINTS = """
      <fps xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fp" />
    """
    CREATE_FLOW_POINT = """
      <fps xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fp">
        <fp operation="{operation}">
          <name>{name}</name>
          <admin-state>enabled</admin-state>
          <description>{description}</description>
          <fd-name>{fd}</fd-name>
          <logical-port>{port}</logical-port>
          <classifier-list>{classifier}</classifier-list>
          <stats-collection>on</stats-collection>
        </fp>
      </fps>
    """
    DELETE_FLOW_POINT = """
      <fps xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fp">
        <fp operation="delete">
          <name>{name}</name>
        </fp>
      </fps>
    """
    DISABLE_FLOW_POINT = """
      <fps xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fp">
        <fp operation="merge">
          <name>{name}</name>
          <admin-state>disabled</admin-state>
        </fp>
      </fps>
    """

    # Forwarding Domains
    GET_FORWARDING_DOMAINS = """
      <fds xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fd" />
    """
    CREATE_FORWADING_DOMAIN = """
      <fds xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fd">
        <fd operation="{operation}">
          <name>{name}</name>
          <description>{description}</description>
          <mode>vpls</mode>
          <mac-learning>enabled</mac-learning>
        </fd>
      </fds>
    """
    DELETE_FORWADING_DOMAIN = """
      <fds xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fd">
        <fd operation="delete">
          <name>{name}</name>
        </fd>
      </fds>
    """

    @staticmethod
    def create_classifier(
        name: str,
        vlan: int,
        operation: str = "merge",
    ) -> str:
        """Create a classifier on the device.

        Attributes:
            name: The name of the classifier
            vlan: The VLAN ID to match
            operation: The NETCONF operation to perform, default is 'merge'
        """
        return Ciena8190.CONFIG.format(
            config=Ciena8190.CREATE_CLASSIFIER.format(name=name, vlan=vlan, operation=operation)
        )

    @staticmethod
    def create_forwarding_domain(
        name: str,
        description: str = "",
        operation: str = "merge",
    ) -> str:
        """Create a forwarding domain on the device.

        Attributes:
            name: The name of the forwarding domain,
            description: A description for the forwarding domain
            operation: The NETCONF operation to perform, default is 'merge'
        """
        return Ciena8190.CONFIG.format(
            config=Ciena8190.CREATE_FORWADING_DOMAIN.format(name=name, description=description, operation=operation)
        )

    @staticmethod
    def create_flow_point(
        name: str,
        fd: str,
        port: str,
        classifier: str,
        description: str = "",
        operation: str = "merge",
    ) -> str:
        """Create a flow point on the device.

        Attributes:
            name: The name of the flow point
            fd: The name of the forwarding domain to associate with the flow point
            port: The logical port to associate with the flow point
            classifier: The name of the classifier to associate with the flow point
            description: A description for the flow point
            operation: The NETCONF operation to perform, default is 'merge'
        """
        return Ciena8190.CONFIG.format(
            config=Ciena8190.CREATE_FLOW_POINT.format(
                name=name,
                description=description,
                fd=fd,
                port=port,
                classifier=classifier,
                operation=operation,
            )
        )

    @staticmethod
    def delete_classifier(
        name: str,
    ) -> str:
        """Delete a classifier on the device.

        Attributes:
            name: The name of the classifier
        """
        return Ciena8190.CONFIG.format(config=Ciena8190.DELETE_CLASSIFIER.format(name=name))

    @staticmethod
    def delete_forwarding_domain(
        name: str,
    ) -> str:
        """Delete a forwarding domain on the device.

        Attributes:
            name: The name of the forwarding domain
        """
        return Ciena8190.CONFIG.format(config=Ciena8190.DELETE_FORWADING_DOMAIN.format(name=name))

    @staticmethod
    def delete_flow_point(
        name: str,
    ) -> str:
        """Delete a flow point on the device.

        Attributes:
            name: The name of the flow point
        """
        return Ciena8190.CONFIG.format(config=Ciena8190.DELETE_FLOW_POINT.format(name=name))

    @staticmethod
    def disable_flow_point(
        name: str,
    ) -> str:
        """Disable a flow point on the device.

        Attributes:
            name: The name of the flow point
        """
        return Ciena8190.CONFIG.format(config=Ciena8190.DISABLE_FLOW_POINT.format(name=name))


CONNECT_TIMEOUT = 5  # seconds to wait for the SSH connection to the device


def _serialized[**P, R](method: Callable[Concatenate["Backend", P], R]) -> Callable[Concatenate["Backend", P], R]:
    """Run a primitive with the device lock held.

    All threads share one NETCONF session and one candidate datastore. The edits, validate and commit of one
    connection must not interleave with those of another: the discard after a failed edit would drop the
    pending edits of the other, and its commit would then succeed without them.
    """

    @wraps(method)
    def wrapper(self: "Backend", *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def _close_quietly(session: Any) -> None:
    """Close a NETCONF session that was dropped. Closing a dead one can block, so this runs in its own thread."""
    with suppress(Exception):
        session.session.close()


def _forwarding_domain_name(src_stp: str, dst_stp: str, src_vlan: int, dst_vlan: int) -> str:
    """Return the name of the forwarding domain of a circuit, which is unique to its two ends."""
    return "opennsa-{src_stp}-{dst_stp}-{src_vlan}-{dst_vlan}".format(
        src_stp=src_stp, dst_stp=dst_stp, src_vlan=src_vlan, dst_vlan=dst_vlan
    )


def _object_name(stp: str, vlan: int) -> str:
    """Return the name of the classifier and of the flow point of one end of a circuit."""
    return "opennsa-{stp}-{vlan}".format(stp=stp, vlan=vlan)


def _flow_point_end(fp: dict, classifiers: dict) -> Optional[tuple[str, int]]:
    """Return the port and VLAN of a flow point, or None when it is not one that ``activate`` creates.

    Those have one classifier, and the classifier has a VLAN.
    """
    match fp["classifiers"]:
        case [name] if name in classifiers:
            return fp["port"], classifiers[name]["vlan"]
        case _:
            return None


def _whole_circuit(
    members: dict[str, list[dict]], fd_ends: dict[str, set], ends: set[tuple[str, int]]
) -> Optional[str]:
    """Return the forwarding domain with two flow points, one at each end, whatever its name, or None."""
    return next((name for name, fps in members.items() if len(fps) == 2 and fd_ends[name] == ends), None)


def _partly_deleted_circuit(
    members: dict[str, list[dict]], fd_ends: dict[str, set], ends: set[tuple[str, int]], derived_name: Optional[str]
) -> Optional[str]:
    """Return ``derived_name`` if that forwarding domain is a circuit between two ends that was deleted in part.

    It has fewer than two flow points, which are all at these ends. A flow point at one end is not enough without
    the name: it may belong to another circuit that uses that port and VLAN.
    """
    if derived_name is None or derived_name not in members:
        return None
    return derived_name if len(members[derived_name]) < 2 and fd_ends[derived_name] <= ends else None


def _touched_ends(fps: list[dict], classifiers: dict) -> set[tuple[str, int]]:
    """Return the port and VLAN of every classifier of the flow points, one flow point having more than one."""
    return {(fp["port"], classifiers[name]["vlan"]) for fp in fps for name in fp["classifiers"] if name in classifiers}


def _changed_forwarding_domain(
    members: dict[str, list[dict]], classifiers: dict, ends: set[tuple[str, int]], derived_name: Optional[str]
) -> Optional[str]:
    """Return a forwarding domain that is the circuit between two ends, changed by someone, or None.

    It connects both ends or has the name ``activate`` gives the forwarding domain of these ends, but it is not a
    circuit as ``activate`` creates it: a flow point or a classifier was added. Neither disabling nor deleting it is
    safe, and it is not gone either.
    """
    return next(
        (name for name, fps in members.items() if name == derived_name or ends <= _touched_ends(fps, classifiers)),
        None,
    )


class Backend(BaseBackend):
    """Ciena 8190 (SAOS 10.x) NRM backend."""

    def _iter(self, element: list | dict) -> Generator:
        """Iterate over a list or a single element.

        Based on how xmltodict parses XML, YANG containers may be represented
        as a single element instead of a list. This helper function ensures
        consistent iteration over either a list or a single element within
        such containers.

        Args:
            element (list or dict): A list or a single element of a container.

        Yields:
            dict: A single element of the container.

        Doctest:
            >>> list(Backend._iter([1, 2, 3]))
            [1, 2, 3]
            >>> list(Backend._iter(1))
            [1]
        """
        if isinstance(element, list):
            for e in element:
                yield e
        else:
            yield element

    def __init__(self) -> None:
        """Initialize the Ciena 8190 backend."""
        super(Backend, self).__init__()
        self._settings = BackendSettings(_env_file=(env_file := find_file("ciena8190.env")))  # type: ignore[call-arg]
        self.log.info("Read backend properties", path=str(env_file))
        self._manager: Optional[Any] = None
        self._lock = RLock()

    def _get_ports(self) -> dict:
        """Get a mapping of ports to STP IDs and VLAN ranges, read from the topology on every call.

        Return Example:
            {
                'et-0/0/19': {
                    (1100, 4000): 'AMST1',
                },
                'et-0/0/13': {
                    (1100, 4000): 'NYCN1',
                },
            }
        """
        ports: dict[str, dict[tuple[int, int], str]] = {}
        for stp in self.topology():
            ports.setdefault(stp.port_id, {}).update(
                dict.fromkeys(VlanRanges(stp.vlans).to_list_of_tuples(), stp.stp_id)
            )
        return ports

    def _get_stp_ids(self, src_port_id: str, src_vlan: int, dst_port_id: str, dst_vlan: int) -> tuple[str, str]:
        """Get the STP IDs of both ends, reading the topology once."""
        ports = self._get_ports()
        return self._get_stp_id(src_port_id, src_vlan, ports), self._get_stp_id(dst_port_id, dst_vlan, ports)

    def _get_stp_id(
        self,
        port_id: str,
        vlan: int,
        ports: Optional[dict] = None,
    ) -> Any:
        """Get the STP ID for a given port and VLAN, from ``ports`` or else from the topology.

        Example:
            >>> Backend._get_stp_id(port_id='et-0/0/19', vlan=1100)
            'AMST1'
        """
        ports = self._get_ports() if ports is None else ports
        if port_id not in ports:
            raise NsiException(GenericRmError, "Port {port} not found".format(port=port_id))
        for (start_vlan, end_vlan), stp_id in ports[port_id].items():
            if start_vlan <= vlan <= end_vlan:
                return stp_id
        raise NsiException(GenericRmError, "VLAN {vlan} not found on the port {port}".format(port=port_id, vlan=vlan))

    def _get_manager(self) -> manager.Manager:
        """Return the NETCONF session, opening one when there is none."""
        if self._manager is None:
            self._connect()
        return self._manager

    def _connect(self) -> None:
        """Open a NETCONF session and discard what an earlier session left in the candidate datastore.

        Only the first call of a primitive, or the first after a dropped session, gets here, never one in the
        middle of its edits: after a failure ``_call`` drops the session and the primitive raises.
        """
        try:
            self._manager = manager.connect(
                host=self._settings.host,
                port=self._settings.port,
                username=self._settings.username,
                password=self._settings.password,
                hostkey_verify=False,
                timeout=CONNECT_TIMEOUT,
                # Enables the use of an SSH agent to provide authentication credentials
                # from memory.
                allow_agent=False,
                # Controls whether to search the filesystem for SSH private keys stored
                # in the default directories (like ~/.ssh).
                look_for_keys=False,
            )
        except Exception as e:
            self.log.warning("Failed to connect to device", reason=str(e))
            raise NsiException(GenericRmError, str(e)) from e
        self.log.info(
            "Connected to device",
            host=self._settings.host,
            port=self._settings.port,
            username=self._settings.username,
        )
        try:
            self._discard()
        except NsiException:
            if self._manager is not None:  # a failure other than an rpc-error dropped it already
                self._drop_session(self._manager)  # one that could not be cleaned is not kept: the next call tries
            raise

    def _call(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        """Run a NETCONF operation on the session.

        An rpc-error is the answer of the device and leaves the session usable. Any other failure, a timeout
        included, leaves it in doubt, so it is dropped and the next call opens a new one.
        """
        session = self._get_manager()
        quick = operation in ("get", "discard_changes")  # a short table, and nothing to undo
        session.timeout = self._settings.read_timeout if quick else self._settings.rpc_timeout
        try:
            return getattr(session, operation)(*args, **kwargs)
        except RPCError:
            raise
        except Exception:
            self._drop_session(session)
            raise

    def _drop_session(self, session: Any) -> None:
        """Forget a session that may be dead, and close it in the background."""
        if self._manager is session:
            self._manager = None
        self.log.warning("Dropped the device session, the next call opens a new one")
        Thread(target=_close_quietly, args=(session,), daemon=True).start()

    def _read_tables(self) -> tuple[dict, dict, dict]:
        """Read the classifiers, flow points and forwarding domains of the device."""
        return self._parse_classifiers(), self._parse_flow_points(), self._parse_forwarding_domains()

    def _read_device(self) -> tuple[dict, dict, dict]:
        """Read the tables of the device. A session that died while idle shows up here, and is replaced once.

        Every primitive starts with it, so that happens before anything is written.
        """
        had_session = self._manager is not None
        try:
            return self._read_tables()
        except NsiException:
            if not had_session or self._manager is not None:  # the session is fine, or there was none to replace
                raise
        self.log.info("Reading the device again on a new session")
        return self._read_tables()

    def _is_candidate(self) -> bool:
        """Check whether the session offers a candidate datastore."""
        return "urn:ietf:params:netconf:capability:candidate:1.0" in self._get_manager().server_capabilities

    def _get_target(self) -> str:
        """Return the appropriate target datastore."""
        return Ciena8190.CANDIDATE if self._is_candidate() else Ciena8190.RUNNING

    def _create_classifier(
        self,
        name: str,
        vlan: int,
    ) -> None:
        """Create a classifier on the device."""
        self.log.info("Creating source classifier", name=name, vlan=vlan)
        try:
            self._call(
                "edit_config",
                target=self._get_target(),
                config=Ciena8190.create_classifier(name=name, vlan=vlan),
            )
        except Exception as e:
            self.log.warning("Failed to create source classifier", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to create source classifier") from e
        self.log.info("Source classifier created successfully", name=name, vlan=vlan)

    def _create_forwarding_domain(
        self,
        name: str,
        description: str = "",
    ) -> None:
        """Create a forwarding domain on the device."""
        self.log.info("Creating forwarding domain", name=name)
        try:
            self._call(
                "edit_config",
                target=self._get_target(),
                config=Ciena8190.create_forwarding_domain(name=name, description=description),
            )
        except Exception as e:
            self.log.warning("Failed to create forwarding domain", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to create forwarding domain") from e
        self.log.info("Forwarding domain created successfully", name=name)

    def _create_flow_point(
        self,
        name: str,
        fd: str,
        port: str,
        classifier: str,
        description: str = "",
    ) -> None:
        """Create a flow point on the device."""
        self.log.info("Creating flow point", name=name, fd=fd, port=port, classifier=classifier)
        try:
            self._call(
                "edit_config",
                target=self._get_target(),
                config=Ciena8190.create_flow_point(
                    name=name,
                    description=description,
                    fd=fd,
                    port=port,
                    classifier=classifier,
                ),
            )
        except Exception as e:
            self.log.warning("Failed to create flow point", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to create flow point") from e
        self.log.info(
            "Flow point created successfully",
            name=name,
            fd=fd,
            port=port,
            classifier=classifier,
        )

    def _validate(self) -> None:
        """Validate the candidate configuration on the device."""
        self.log.info("Validating configuration")
        try:
            self._call("validate", source=self._get_target())
        except Exception as e:
            self.log.warning("Failed to validate the configuration", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to validate the configuration") from e
        self.log.info("Configuration validated successfully")

    def _discard(self) -> None:
        """Discard the candidate configuration on the device.

        Nothing to do without a session: a failure dropped it, and the next one discards on connecting.
        """
        if self._manager is not None and self._is_candidate():
            self.log.info("Discarding configuration")
            try:
                self._call("discard_changes")
            except Exception as e:
                self.log.warning("Failed to discard the configuration", reason=str(e))
                raise NsiException(GenericRmError, "Failed to discard the configuration") from e
            self.log.info("Configuration discarded successfully")

    def _commit(self) -> None:
        """Commit the candidate configuration on the device."""
        if self._is_candidate():
            self.log.info("Committing configuration")
            try:
                self._call("commit")
            except Exception as e:
                self.log.warning("Failed to commit the configuration", reason=str(e))
                self._discard()
                raise NsiException(GenericRmError, "Failed to commit the configuration") from e
            self.log.info("Configuration committed successfully")

    def _parse_classifiers(self) -> dict:
        """Parse existing classifiers on the device.

        Return Example:
          "CL-opennsa-20-111": {
            "name": "CL-opennsa-20-111",
            "vlan": 111
          }
        """
        self.log.info("Parsing classifiers")
        try:
            response = self._call("get", ("subtree", Ciena8190.GET_CLASSIFIERS))
            config = xmltodict.parse(response.data_xml)

            classifiers = {}
            _classifiers = self._iter(config.get("data", {}).get("classifiers", {}).get("classifier", []))
            for classifier in _classifiers:
                name = classifier["name"]
                try:
                    vlan = int(classifier.get("filter-entry", {}).get("vtags", {}).get("vlan-id", None))
                    classifiers[name] = {
                        "name": name,
                        "vlan": vlan,
                    }
                except Exception:
                    self.log.warning("Skipping classifier %s due to missing VLAN", name)
        except Exception as e:
            self.log.warning("Failed to parse classifiers", reason=str(e))
            raise NsiException(GenericRmError, "Failed to parse classifiers") from e
        self.log.info("Classifiers parsed successfully", count=len(classifiers))
        return classifiers

    def _parse_forwarding_domains(self) -> dict:
        """Parse existing forwarding domains on the device.

        Return Example:
          "FD-opennsa-19-20-111-111": {
            "name": "FD-opennsa-19-20-111-111"
          }
        """
        self.log.info("Parsing forwarding domains")
        try:
            response = self._call("get", ("subtree", Ciena8190.GET_FORWARDING_DOMAINS))
            config = xmltodict.parse(response.data_xml)

            fds = {}
            _fds = self._iter(config.get("data", {}).get("fds", {}).get("fd", []))
            for fd in _fds:
                name = fd["name"]
                fds[name] = {
                    "name": name,
                }
        except Exception as e:
            self.log.warning("Failed to parse forwarding domains", reason=str(e))
            raise NsiException(GenericRmError, "Failed to parse forwarding domains") from e
        self.log.info("Forwarding domains parsed successfully", count=len(fds))
        return fds

    def _parse_flow_point(self, fp: dict) -> Optional[tuple[str, dict]]:
        """Parse one flow point, or skip it when it lacks what the flow points that ``activate`` creates all have.

        One such flow point of someone else must not fail every primitive.
        """
        try:
            name, port, fd = fp["name"], fp["logical-port"], fp["fd-name"]
            classifiers = list(self._iter(fp.get("classifier-list", [])))
            if not all(isinstance(value, str) for value in (name, port, fd, *classifiers)):
                raise TypeError("an element with attributes where a name is expected")
            return name, {
                "name": name,
                "admin_state": fp.get("admin-state", "enabled") == "enabled",
                "port": port,
                "fd": fd,
                "classifiers": classifiers,
            }
        except (KeyError, AttributeError, TypeError) as e:
            self.log.warning("Skipping a flow point that cannot be parsed", reason=repr(e))
            return None

    def _parse_flow_points(self) -> dict:
        """Parse existing flow points on the device.

        Return Example:
          "FP-opennsa-19-111": {
            "name": "FP-opennsa-19-111",
            "port": "19",
            "fd": "FD-opennsa-19-20-111-111",
            "classifiers": [
              "CL-opennsa-19-111"
            ]
          }
        """
        self.log.info("Parsing flow points")
        try:
            response = self._call("get", ("subtree", Ciena8190.GET_FLOW_POINTS))
            config = xmltodict.parse(response.data_xml)

            _fps = self._iter(config.get("data", {}).get("fps", {}).get("fp", []))
            fps = dict(filter(None, map(self._parse_flow_point, _fps)))
        except Exception as e:
            self.log.warning("Failed to parse flow points", reason=str(e))
            raise NsiException(GenericRmError, "Failed to parse flow points") from e
        self.log.info("Flow points parsed successfully", count=len(fps))
        return fps

    def _delete_classifier(self, name: str) -> None:
        """Delete a classifier on the device."""
        self.log.info("Deleting classifier", name=name)
        try:
            self._call("edit_config", target=self._get_target(), config=Ciena8190.delete_classifier(name=name))
        except Exception as e:
            self.log.warning("Failed to delete classifier", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to delete classifier") from e
        self.log.info("Classifier deleted successfully", name=name)

    def _delete_forwarding_domain(self, name: str) -> None:
        """Delete a forwarding domain on the device."""
        self.log.info("Deleting forwarding domain", name=name)
        try:
            self._call(
                "edit_config",
                target=self._get_target(),
                config=Ciena8190.delete_forwarding_domain(name=name),
            )
        except Exception as e:
            self.log.warning("Failed to delete forwarding domain", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to delete forwarding domain") from e
        self.log.info("Forwarding domain deleted successfully", name=name)

    def _delete_flow_point(self, name: str) -> None:
        """Delete a flow point on the device."""
        self.log.info("Deleting flow point", name=name)
        try:
            self._call("edit_config", target=self._get_target(), config=Ciena8190.delete_flow_point(name=name))
        except Exception as e:
            self.log.warning("Failed to delete flow point", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to delete flow point") from e
        self.log.info("Flow point deleted successfully", name=name)

    def _disable_flow_point(self, name: str) -> None:
        """Disable a flow point on the device."""
        self.log.info("Disabling flow point", name=name)
        try:
            self._call(
                "edit_config",
                target=self._get_target(),
                config=Ciena8190.disable_flow_point(name=name),
            )
        except Exception as e:
            self.log.warning("Failed to disable flow point", reason=str(e))
            self._discard()
            raise NsiException(GenericRmError, "Failed to disable flow point") from e
        self.log.info("Flow point disabled successfully", name=name)

    def _derived_names(
        self, src_port_id: str, src_vlan: int, dst_port_id: str, dst_vlan: int
    ) -> tuple[Optional[str], set[str]]:
        """Return the names ``activate`` gives the forwarding domain and the classifiers of the two ends.

        No names when the topology has no STP for an end, or cannot be read: the circuit can then only be found by
        its two flow points.
        """
        try:
            src_stp, dst_stp = self._get_stp_ids(src_port_id, src_vlan, dst_port_id, dst_vlan)
        except Exception as e:  # one STP that cannot be read must not stop a circuit that is found without names
            self.log.warning("Cannot name the circuit from the topology", reason=str(e))
            return None, set()
        return _forwarding_domain_name(src_stp, dst_stp, src_vlan, dst_vlan), {
            _object_name(src_stp, src_vlan),
            _object_name(dst_stp, dst_vlan),
        }

    def _get_circuit(self, src_port_id: str, src_vlan: int, dst_port_id: str, dst_vlan: int) -> Optional[dict]:
        """Get what the device holds of the circuit between two ends, or None.

        The forwarding domain with a flow point at each end is the circuit, whatever its name. One that was deleted
        in part is found by the name ``activate`` gave it, and so are the classifiers of its flow points that are
        gone. Anything else is someone else's and left alone, but a forwarding domain that connects the two ends or
        has that name without being a circuit as ``activate`` creates it was changed: that raises, as None would
        report a circuit that is still there as gone. Of the classifiers only those that no other flow point uses
        are returned, as the device refuses to delete one that is in use.

        Return Example:
          {
            'fd': 'opennsa-AMST1-NYCN1-111-111',
            'flow_points': {'opennsa-AMST1-111', 'opennsa-NYCN1-111'},
            'classifiers': {'opennsa-AMST1-111', 'opennsa-NYCN1-111'}
          }
        """
        classifiers, fps, fds = self._read_device()
        by_fd = {fd: list(group) for fd, group in groupby(sorted(fps.values(), key=itemgetter("fd")), itemgetter("fd"))}
        members = {fd: by_fd.get(fd, []) for fd in fds}
        fd_ends = {fd: {_flow_point_end(fp, classifiers) for fp in group} for fd, group in members.items()}
        ends = {(src_port_id, src_vlan), (dst_port_id, dst_vlan)}
        gone_classifiers: set[str] = set()
        fd = _whole_circuit(members, fd_ends, ends)
        if fd is None:
            derived_fd, derived_classifiers = self._derived_names(src_port_id, src_vlan, dst_port_id, dst_vlan)
            if (fd := _partly_deleted_circuit(members, fd_ends, ends, derived_fd)) is None:
                if (changed := _changed_forwarding_domain(members, classifiers, ends, derived_fd)) is not None:
                    raise NsiException(
                        GenericRmError, f"The circuit was changed on the device: forwarding domain {changed}"
                    )
                return None
            gone_classifiers = derived_classifiers & classifiers.keys()
        used_elsewhere = {
            name for other, group in by_fd.items() if other != fd for fp in group for name in fp["classifiers"]
        }
        return {
            "fd": fd,
            "flow_points": {fp["name"] for fp in members[fd]},
            "classifiers": ({name for fp in members[fd] for name in fp["classifiers"]} | gone_classifiers)
            - used_elsewhere,
        }

    @_serialized
    def activate(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> str:
        """Activate resources on the device."""
        if not src_vlan == dst_vlan:
            raise NsiException(GenericRmError, "VLANs must match")

        _src_stp, _dst_stp = self._get_stp_ids(src_port_id, src_vlan, dst_port_id, dst_vlan)
        forwarding_domain = _forwarding_domain_name(_src_stp, _dst_stp, src_vlan, dst_vlan)
        src_classifier = src_flow_point = _object_name(_src_stp, src_vlan)
        dst_classifier = dst_flow_point = _object_name(_dst_stp, dst_vlan)

        # A session that died while idle must not fail the first edit: that ends in the final ActivateFailed
        self._read_device()

        # Create classifiers
        self._create_classifier(name=src_classifier, vlan=src_vlan)
        self._create_classifier(name=dst_classifier, vlan=dst_vlan)

        # Create forwarding domain
        self._create_forwarding_domain(name=forwarding_domain, description=forwarding_domain)

        # Create flow points
        self._create_flow_point(
            name=src_flow_point,
            fd=forwarding_domain,
            port=src_port_id,
            classifier=src_classifier,
            description=src_flow_point,
        )
        self._create_flow_point(
            name=dst_flow_point,
            fd=forwarding_domain,
            port=dst_port_id,
            classifier=dst_classifier,
            description=dst_flow_point,
        )

        # Validate configuration
        self._validate()

        # Commit configuration
        self._commit()

        # Report success
        circuit_id = str(uuid4())
        self.log.info(
            "Link up",
            src_port_id=src_port_id,
            dst_port_id=dst_port_id,
            src_vlan=src_vlan,
            dst_vlan=dst_vlan,
            circuit_id=circuit_id,
        )
        return circuit_id

    @_serialized
    def deactivate(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> None:
        """Deactivate resources on the device, instead of deleting.

        A circuit that is no longer on the device is down, so deactivate succeeds. That is the case for the
        deactivate that follows a terminate, which deleted the circuit. A device that cannot be read is
        not the same as a circuit that is not there: that fails.
        """
        self.log.info(
            "Lookup for the link to deactivate",
            src_port_id=src_port_id,
            dst_port_id=dst_port_id,
            src_vlan=src_vlan,
            dst_vlan=dst_vlan,
        )
        circuit = self._get_circuit(src_port_id, src_vlan, dst_port_id, dst_vlan)
        if circuit is None:
            self.log.warning(
                "No such circuit exists, nothing to deactivate",
                src_port_id=src_port_id,
                dst_port_id=dst_port_id,
                src_vlan=src_vlan,
                dst_vlan=dst_vlan,
            )
            return

        # Disable flow points
        for fp in circuit["flow_points"]:
            self._disable_flow_point(name=fp)

        # Validate configuration
        self._validate()

        # Commit configuration
        self._commit()

        self.log.info(
            "Link down",
            src_port_id=src_port_id,
            dst_port_id=dst_port_id,
            src_vlan=src_vlan,
            dst_vlan=dst_vlan,
            circuit_id=circuit_id,
        )

    def terminate(
        self,
        connection_id: UUID,
        bandwidth: int,
        src_port_id: str,
        src_vlan: int,
        dst_port_id: str,
        dst_vlan: int,
        circuit_id: str,
    ) -> None:
        """Terminate resources.

        Without a circuit_id the connection was never activated, so there is nothing to delete. A circuit
        that is no longer on the device was already deleted, e.g. by an earlier terminate whose reply was
        lost, so terminate succeeds: it is idempotent and can be retried. One that is only partly there, after a
        terminate that failed on a device without a candidate datastore, is deleted by what remains.
        """
        if not circuit_id:
            self.log.info("Connection was never activated, nothing to delete", connection_id=str(connection_id))
            return
        self._delete_circuit(src_port_id, src_vlan, dst_port_id, dst_vlan, circuit_id)

    @_serialized
    def _delete_circuit(
        self, src_port_id: str, src_vlan: int, dst_port_id: str, dst_vlan: int, circuit_id: str
    ) -> None:
        """Delete the circuit between two ends, if the device has it.

        The part of ``terminate`` that uses the device. A connection that never activated does not wait for the lock.
        """
        self.log.info(
            "Lookup for the link to delete",
            src_port_id=src_port_id,
            dst_port_id=dst_port_id,
            src_vlan=src_vlan,
            dst_vlan=dst_vlan,
        )
        circuit = self._get_circuit(src_port_id, src_vlan, dst_port_id, dst_vlan)
        if circuit is None:
            self.log.warning(
                "No such circuit exists, nothing to delete",
                src_port_id=src_port_id,
                dst_port_id=dst_port_id,
                src_vlan=src_vlan,
                dst_vlan=dst_vlan,
            )
            return
        self.log.info(
            "Link found",
            src_port_id=src_port_id,
            dst_port_id=dst_port_id,
            src_vlan=src_vlan,
            dst_vlan=dst_vlan,
            circuit=circuit,
        )

        # NOTE: The order of deletion is important for Ciena 8190 devices
        # especially when using writable running datastore.

        # Delete flow points
        for fp in circuit["flow_points"]:
            self._delete_flow_point(name=fp)

        # Delete forwarding domain
        self._delete_forwarding_domain(name=circuit["fd"])

        # Delete classifiers
        for classifier in circuit["classifiers"]:
            self._delete_classifier(name=classifier)

        # Validate configuration
        self._validate()

        # Commit configuration
        self._commit()

        self.log.info(
            "Link Deleted",
            src_port_id=src_port_id,
            dst_port_id=dst_port_id,
            src_vlan=src_vlan,
            dst_vlan=dst_vlan,
            circuit_id=circuit_id,
        )


if __name__ == "__main__":
    import logging

    def __init__(self: Any) -> None:
        # Mock BaseBackend
        self.topology = lambda: [
            STP(
                stp_id="AMST1",
                port_id="19",
                vlans="1100-4000",
                description=None,
                is_alias_in="test.com:2025:production#out",
                is_alias_out="test.com:2025:production#in",
                bandwidth=800000,
                enabled=True,
                topology="topology",
            ),
            STP(
                stp_id="NYCN1",
                port_id="13",
                vlans="1100-4000",
                description=None,
                is_alias_in=None,
                is_alias_out=None,
                bandwidth=800000,
                enabled=True,
                topology="topology",
            ),
        ]
        self._str = lambda *args, **kwargs: " ".join(
            [str(a) for a in args] + list({'%s="%s"' % (k, v) for k, v in kwargs.items()})
        )
        self.log = type(
            "Object",
            (),
            {
                "info": lambda *args, **kwargs: logging.info(self._str(*args, **kwargs)),
                "debug": lambda *args, **kwargs: logging.debug(self._str(*args, **kwargs)),
                "warning": lambda *args, **kwargs: logging.warning(self._str(*args, **kwargs)),
            },
        )()
        #
        # Original __init__
        self._settings = BackendSettings(_env_file=(env_file := find_file("ciena8190.env")))  # type: ignore[call-arg]
        self.log.info("Read backend properties", path=str(env_file))
        self._manager = None
        self._lock = RLock()

    Backend.__init__ = __init__  # type: ignore[method-assign]
    backend = Backend()

    input("Press Enter to continue to activate...")
    backend.activate(
        connection_id=UUID(int=0),
        bandwidth=999,
        src_port_id="19",
        src_vlan=1111,
        dst_port_id="13",
        dst_vlan=1111,
        circuit_id="any",
    )
    input("Press Enter to continue to deactivate...")
    backend.deactivate(
        connection_id=UUID(int=0),
        bandwidth=999,
        src_port_id="19",
        src_vlan=1111,
        dst_port_id="13",
        dst_vlan=1111,
        circuit_id="any",
    )
    input("Press Enter to continue to terminate...")
    backend.terminate(
        connection_id=UUID(int=0),
        bandwidth=999,
        src_port_id="19",
        src_vlan=1111,
        dst_port_id="13",
        dst_vlan=1111,
        circuit_id="any",
    )
