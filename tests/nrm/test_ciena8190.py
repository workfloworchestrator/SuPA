"""Unit tests for the Ciena 8190 NRM backend.

The NETCONF session is a mock whose ``get`` returns canned device configuration, so no device is needed.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from supa.job.shared import NsiException
from supa.nrm.backend import STP
from supa.nrm.backends.ciena8190 import Backend, Ciena8190
from tests.shared.ciena import (
    CANDIDATE_CAPABILITY,
    CIRCUIT,
    FORWARDING_DOMAIN,
    NAMESPACES,
    TopologyBackend,
    connection_args,
    new_backend,
    rpc_error,
)

# One circuit between port 22 and 23 on VLAN 2394, plus a forwarding domain with a single flow point.
CLASSIFIERS_XML = """
<data>
  <classifiers xmlns="urn:ciena:params:xml:ns:yang:ciena-pn::ciena-mef-classifier">
    <classifier><name>CL-22-2394</name><filter-entry><vtags><vlan-id>2394</vlan-id></vtags></filter-entry></classifier>
    <classifier><name>CL-23-2394</name><filter-entry><vtags><vlan-id>2394</vlan-id></vtags></filter-entry></classifier>
    <classifier><name>CL-no-vlan</name></classifier>
  </classifiers>
</data>
"""
FLOW_POINTS_XML = """
<data>
  <fps xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fp">
    <fp><name>FP-22-2394</name><fd-name>FD-22-23</fd-name><logical-port>22</logical-port>
      <classifier-list>CL-22-2394</classifier-list></fp>
    <fp><name>FP-23-2394</name><admin-state>disabled</admin-state><fd-name>FD-22-23</fd-name>
      <logical-port>23</logical-port><classifier-list>CL-23-2394</classifier-list></fp>
    <fp><name>FP-24-2394</name><fd-name>FD-single</fd-name><logical-port>24</logical-port>
      <classifier-list>CL-22-2394</classifier-list></fp>
  </fps>
</data>
"""
FORWARDING_DOMAINS_XML = """
<data>
  <fds xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fd">
    <fd><name>FD-22-23</name></fd>
    <fd><name>FD-single</name></fd>
  </fds>
</data>
"""
DEVICE = {
    Ciena8190.GET_CLASSIFIERS: CLASSIFIERS_XML,
    Ciena8190.GET_FLOW_POINTS: FLOW_POINTS_XML,
    Ciena8190.GET_FORWARDING_DOMAINS: FORWARDING_DOMAINS_XML,
}


def make_manager(device: Dict[str, str], candidate: bool) -> MagicMock:
    """Build a mock NETCONF manager that answers ``get`` from ``device``."""
    manager = MagicMock(name="Manager")
    manager.get.side_effect = lambda subtree: SimpleNamespace(data_xml=device[subtree[1]])
    manager.server_capabilities = [CANDIDATE_CAPABILITY] if candidate else []
    return manager


def make_backend(device: Dict[str, str] = DEVICE, candidate: bool = True) -> Backend:
    """Build a ``Backend`` without ``ciena8190.env`` discovery or a device connection."""
    return new_backend(make_manager(device, candidate))


def edited_configs(backend: Backend) -> List[str]:
    """Return the config of every ``edit_config`` call, in order."""
    return [call.kwargs["config"] for call in backend._manager.edit_config.call_args_list]


def flow_point_xml(name: str, fd: str, port: str, *classifiers: str) -> str:
    """Build the XML of a flow point of forwarding domain ``fd``."""
    lists = "".join(f"<classifier-list>{classifier}</classifier-list>" for classifier in classifiers)
    return f"<fp><name>{name}</name><fd-name>{fd}</fd-name><logical-port>{port}</logical-port>{lists}</fp>"


def classifier_xml(name: str, vlan: int) -> str:
    """Build the XML of a classifier."""
    vtags = f"<vtags><vlan-id>{vlan}</vlan-id></vtags>"
    return f"<classifier><name>{name}</name><filter-entry>{vtags}</filter-entry></classifier>"


def device_with(flow_points: str, forwarding_domains: str, classifiers: str = "") -> Dict[str, str]:
    """Build a device with these flow points and forwarding domains, given as XML, and the usual classifiers."""
    return {
        Ciena8190.GET_CLASSIFIERS: CLASSIFIERS_XML.replace("</classifiers>", f"{classifiers}</classifiers>"),
        Ciena8190.GET_FLOW_POINTS: f"<data><fps xmlns='{NAMESPACES['fps']}'>{flow_points}</fps></data>",
        Ciena8190.GET_FORWARDING_DOMAINS: f"<data><fds xmlns='{NAMESPACES['fds']}'>{forwarding_domains}</fds></data>",
    }


def with_flow_points(extra: str) -> Dict[str, str]:
    """Build the usual device with more flow points."""
    return {**DEVICE, Ciena8190.GET_FLOW_POINTS: FLOW_POINTS_XML.replace("</fps>", f"{extra}</fps>")}


UNSHARED_DEVICE = device_with(
    flow_point_xml("FP-22-2394", "FD-22-23", "22", "CL-22-2394")
    + flow_point_xml("FP-23-2394", "FD-22-23", "23", "CL-23-2394"),
    "<fd><name>FD-22-23</name></fd>",
)
"""The circuit of ``CIRCUIT`` alone: nothing else uses its classifiers."""
PARTIAL_DEVICE = device_with(
    flow_point_xml("FP-22-2394", FORWARDING_DOMAIN, "22", "CL-22-2394"), f"<fd><name>{FORWARDING_DOMAIN}</name></fd>"
)
"""What a terminate that failed half way leaves: the forwarding domain, one flow point and its classifier."""
FOREIGN_VLAN_LESS_DEVICE = {
    **with_flow_points(
        flow_point_xml("FP-9", "FD-foreign", "9", "CL-no-vlan") + flow_point_xml("FP-10", "FD-foreign", "10", "CL-x")
    ),
    Ciena8190.GET_FORWARDING_DOMAINS: FORWARDING_DOMAINS_XML.replace(
        "</fds>", "<fd><name>FD-foreign</name></fd></fds>"
    ),
}
"""The usual device and a forwarding domain of someone else whose flow point uses a classifier without VLAN."""


def test_init_reads_env_file(tmp_path: Path) -> None:
    """``__init__`` reads the device settings from ``ciena8190.env``."""
    env_file = tmp_path / "ciena8190.env"
    env_file.write_text("host=device.test\nport=830\n", encoding="utf-8")
    with patch("supa.nrm.backends.ciena8190.find_file", return_value=env_file):
        backend = Backend()
    assert (backend._settings.host, backend._settings.port) == ("device.test", 830)
    assert backend._manager is None
    assert backend._lock, "the tests build a backend without __init__, so this is where a missing lock shows"


@pytest.mark.parametrize(
    ("element", "expected"),
    [
        pytest.param([1, 2], [1, 2], id="list"),
        pytest.param({"name": "fp"}, [{"name": "fp"}], id="single-element"),
    ],
)
def test_iter(element: Any, expected: List[Any]) -> None:
    """``_iter`` yields the elements of a list, or the single element itself."""
    assert list(make_backend()._iter(element)) == expected


def test_get_ports_reads_the_topology_every_time() -> None:
    """A topology that could not be read once does not leave the ports empty for good."""
    backend = make_backend()
    stps = TopologyBackend.topology(backend)
    with patch.object(backend, "topology", side_effect=[OSError("database"), stps]):
        with pytest.raises(OSError, match="database"):
            backend._get_ports()
        assert backend._get_ports() == {"22": {(2300, 2400): "ams"}, "23": {(2394, 2394): "nyc", (3000, 3100): "nyc"}}


@pytest.mark.parametrize(
    ("port_id", "vlan", "expected"),
    [
        pytest.param("22", 2394, "ams", id="vlan-range"),
        pytest.param("23", 2394, "nyc", id="single-vlan"),
        pytest.param("23", 3050, "nyc", id="second-range"),
    ],
)
def test_get_stp_id(port_id: str, vlan: int, expected: str) -> None:
    """``_get_stp_id`` finds the STP whose VLANs on the port include the VLAN."""
    assert make_backend()._get_stp_id(port_id, vlan) == expected


@pytest.mark.parametrize(
    ("port_id", "vlan", "message"),
    [
        pytest.param("99", 2394, "Port 99 not found", id="unknown-port"),
        pytest.param("23", 2395, "VLAN 2395 not found on the port 23", id="unknown-vlan"),
    ],
)
def test_get_stp_id_not_found(port_id: str, vlan: int, message: str) -> None:
    """``_get_stp_id`` raises when the port or VLAN is not in the topology."""
    with pytest.raises(NsiException, match=message):
        make_backend()._get_stp_id(port_id, vlan)


def test_get_manager_connects_once() -> None:
    """``_get_manager`` connects with the configured settings and reuses the session."""
    backend = make_backend()
    backend._manager = None
    with patch("supa.nrm.backends.ciena8190.manager.connect") as connect:
        assert backend._get_manager() is backend._get_manager() is connect.return_value
    connect.assert_called_once()
    assert connect.call_args.kwargs["host"] == "device.test"
    assert connect.call_args.kwargs["timeout"] == 5


def test_get_manager_connect_failure() -> None:
    """``_get_manager`` raises an ``NsiException`` when the device cannot be reached."""
    backend = make_backend()
    backend._manager = None
    with patch("supa.nrm.backends.ciena8190.manager.connect", side_effect=OSError("unreachable")):
        with pytest.raises(NsiException, match="unreachable"):
            backend._get_manager()


@pytest.mark.parametrize(
    ("candidate", "target"),
    [
        pytest.param(True, Ciena8190.CANDIDATE, id="candidate"),
        pytest.param(False, Ciena8190.RUNNING, id="running"),
    ],
)
def test_get_target(candidate: bool, target: str) -> None:
    """``_get_target`` uses the candidate datastore when the device supports it."""
    assert make_backend(candidate=candidate)._get_target() == target


def test_parse_classifiers() -> None:
    """``_parse_classifiers`` returns each classifier with its VLAN and skips one without."""
    assert make_backend()._parse_classifiers() == {
        "CL-22-2394": {"name": "CL-22-2394", "vlan": 2394},
        "CL-23-2394": {"name": "CL-23-2394", "vlan": 2394},
    }


def test_parse_flow_points() -> None:
    """``_parse_flow_points`` returns each flow point with its admin state, port, FD and classifiers."""
    fps = make_backend()._parse_flow_points()
    assert fps["FP-22-2394"] == {
        "name": "FP-22-2394",
        "admin_state": True,
        "port": "22",
        "fd": "FD-22-23",
        "classifiers": ["CL-22-2394"],
    }
    assert fps["FP-23-2394"]["admin_state"] is False
    assert len(fps) == 3


def test_parse_forwarding_domains() -> None:
    """``_parse_forwarding_domains`` returns each forwarding domain by name."""
    assert make_backend()._parse_forwarding_domains() == {
        "FD-22-23": {"name": "FD-22-23"},
        "FD-single": {"name": "FD-single"},
    }


@pytest.mark.parametrize("method", ["_parse_classifiers", "_parse_flow_points", "_parse_forwarding_domains"])
def test_parse_failure(method: str) -> None:
    """A failed ``get`` is raised as an ``NsiException``."""
    backend = make_backend()
    backend._manager.get.side_effect = OSError("session closed")
    with pytest.raises(NsiException, match="Failed to parse"):
        getattr(backend, method)()


COMPLETE_CIRCUIT = {"fd": "FD-22-23", "flow_points": {"FP-22-2394", "FP-23-2394"}, "classifiers": {"CL-23-2394"}}
"""CL-22-2394 is also the classifier of FP-24-2394, so it is not part of the circuit."""


@pytest.mark.parametrize(
    ("device", "route", "expected"),
    [
        pytest.param(DEVICE, CIRCUIT, COMPLETE_CIRCUIT, id="two-flow-points"),
        pytest.param(
            DEVICE,
            {"src_port_id": "23", "src_vlan": 2394, "dst_port_id": "22", "dst_vlan": 2394},
            COMPLETE_CIRCUIT,
            id="the-other-direction",
        ),
        pytest.param(DEVICE, {**CIRCUIT, "src_vlan": 2000, "dst_vlan": 2000}, None, id="not-on-the-device"),
        pytest.param(DEVICE, {**CIRCUIT, "dst_port_id": "99"}, None, id="one-end-is-not-enough"),
        pytest.param(
            with_flow_points(
                flow_point_xml("FP-multi", "FD-single", "30", "CL-no-vlan", "CL-x")
                + "<fp><name>FP-no-fd</name><logical-port>31</logical-port></fp>"
            ),
            CIRCUIT,
            COMPLETE_CIRCUIT,
            id="flow-points-of-someone-else-with-two-classifiers-or-without-fd",
        ),
        pytest.param(FOREIGN_VLAN_LESS_DEVICE, CIRCUIT, COMPLETE_CIRCUIT, id="foreign-classifier-without-vlan"),
        pytest.param(
            PARTIAL_DEVICE,
            CIRCUIT,
            {"fd": FORWARDING_DOMAIN, "flow_points": {"FP-22-2394"}, "classifiers": {"CL-22-2394"}},
            id="partly-deleted-found-by-the-name-of-its-forwarding-domain",
        ),
        pytest.param(
            device_with(
                flow_point_xml("opennsa-ams-2394", FORWARDING_DOMAIN, "22", "opennsa-ams-2394"),
                f"<fd><name>{FORWARDING_DOMAIN}</name></fd>",
                classifier_xml("opennsa-ams-2394", 2394) + classifier_xml("opennsa-nyc-2394", 2394),
            ),
            CIRCUIT,
            {
                "fd": FORWARDING_DOMAIN,
                "flow_points": {"opennsa-ams-2394"},
                "classifiers": {"opennsa-ams-2394", "opennsa-nyc-2394"},
            },
            id="partly-deleted-with-the-classifier-of-the-flow-point-that-is-gone",
        ),
        pytest.param(
            device_with(
                flow_point_xml("opennsa-ams-2394", FORWARDING_DOMAIN, "22", "opennsa-ams-2394")
                + flow_point_xml("FP-other", "FD-other", "40", "opennsa-nyc-2394"),
                f"<fd><name>{FORWARDING_DOMAIN}</name></fd><fd><name>FD-other</name></fd>",
                classifier_xml("opennsa-ams-2394", 2394) + classifier_xml("opennsa-nyc-2394", 2394),
            ),
            CIRCUIT,
            {"fd": FORWARDING_DOMAIN, "flow_points": {"opennsa-ams-2394"}, "classifiers": {"opennsa-ams-2394"}},
            id="partly-deleted-but-another-flow-point-uses-a-classifier",
        ),
        pytest.param(
            device_with(
                flow_point_xml("FP-22-2394", "opennsa-ams-lon-2394-2394", "22", "CL-22-2394"),
                "<fd><name>opennsa-ams-lon-2394-2394</name></fd>",
            ),
            CIRCUIT,
            None,
            id="partly-deleted-circuit-to-another-end-is-not-this-one",
        ),
        pytest.param(
            device_with("", f"<fd><name>{FORWARDING_DOMAIN}</name></fd>"),
            CIRCUIT,
            {"fd": FORWARDING_DOMAIN, "flow_points": set(), "classifiers": set()},
            id="forwarding-domain-left-without-flow-points",
        ),
    ],
)
def test_get_circuit(device: Dict[str, str], route: Dict[str, Any], expected: Dict[str, Any] | None) -> None:
    """``_get_circuit`` finds the circuit of two ends, however it is named, and nothing that is someone else's."""
    assert make_backend(device)._get_circuit(**route) == expected


THIRD_FLOW_POINT_DEVICE = with_flow_points(flow_point_xml("FP-monitor", "FD-22-23", "24", "CL-22-2394"))
CHANGED_CIRCUITS = [
    pytest.param(THIRD_FLOW_POINT_DEVICE, id="third-flow-point-in-the-forwarding-domain"),
    pytest.param(
        {
            **DEVICE,
            Ciena8190.GET_FLOW_POINTS: FLOW_POINTS_XML.replace(
                "<classifier-list>CL-22-2394</classifier-list></fp>",
                "<classifier-list>CL-22-2394</classifier-list><classifier-list>CL-x</classifier-list></fp>",
                1,
            ),
        },
        id="second-classifier-on-a-flow-point-of-the-circuit",
    ),
    pytest.param(
        device_with(
            flow_point_xml("FP-99", FORWARDING_DOMAIN, "99", "CL-22-2394"), f"<fd><name>{FORWARDING_DOMAIN}</name></fd>"
        ),
        id="flow-point-that-is-not-an-end-in-the-forwarding-domain-of-the-name",
    ),
]


@pytest.mark.parametrize("device", CHANGED_CIRCUITS)
def test_get_circuit_that_someone_changed_is_not_gone(device: Dict[str, str]) -> None:
    """A circuit with a flow point or a classifier added is not recognised, and not reported as gone either."""
    with pytest.raises(NsiException, match="was changed on the device"):
        make_backend(device)._get_circuit(**CIRCUIT)


@pytest.mark.parametrize("method", ["activate", "deactivate", "terminate"])
def test_circuit_that_someone_changed_is_not_touched_and_not_reported_gone(method: str) -> None:
    """The primitives fail for it: it is not confirmed down or deleted while up, or joined by a new flow point."""
    backend = make_backend(THIRD_FLOW_POINT_DEVICE)
    with pytest.raises(NsiException, match="was changed on the device"):
        getattr(backend, method)(**connection_args())
    backend._manager.edit_config.assert_not_called()


@pytest.mark.parametrize(
    "topology",
    [
        pytest.param({"return_value": [STP("bad", "99", "abc")]}, id="stp-with-vlans-that-are-no-numbers"),
        pytest.param({"side_effect": OSError("database")}, id="database-error"),
    ],
)
@pytest.mark.parametrize(
    ("device", "expected"),
    [
        pytest.param(DEVICE, COMPLETE_CIRCUIT, id="whole-circuit-needs-no-names"),
        pytest.param(PARTIAL_DEVICE, None, id="partly-deleted-circuit-cannot-be-named"),
    ],
)
def test_topology_that_cannot_be_read_does_not_stop_the_primitives(
    device: Dict[str, str], expected: Dict[str, Any] | None, topology: Dict[str, Any]
) -> None:
    """The names of a circuit come from the topology: one STP that cannot be read must not fail every circuit."""
    backend = make_backend(device)
    with patch.object(backend, "topology", **topology):
        assert backend._get_circuit(**CIRCUIT) == expected


@pytest.mark.parametrize(
    "flow_point",
    [
        pytest.param("<fp/>", id="empty"),
        pytest.param("<fp><name>FP-x</name><logical-port>5</logical-port></fp>", id="without-forwarding-domain"),
        pytest.param(
            "<fp><name>FP-x</name><fd-name>FD-x</fd-name><logical-port>5</logical-port>"
            "<classifier-list a='b'>CL-x</classifier-list></fp>",
            id="classifier-with-attribute",
        ),
        pytest.param(
            "<fp><name a='b'>FP-x</name><fd-name>FD-x</fd-name><logical-port>5</logical-port></fp>",
            id="name-with-attribute",
        ),
    ],
)
def test_parse_flow_points_skips_a_flow_point_that_cannot_be_parsed(flow_point: str) -> None:
    """A flow point of someone else that cannot be parsed is left out instead of failing the whole read."""
    flow_points = make_backend(with_flow_points(flow_point))._parse_flow_points()
    assert sorted(flow_points) == ["FP-22-2394", "FP-23-2394", "FP-24-2394"]


@pytest.mark.parametrize(
    ("candidate", "committed"),
    [
        pytest.param(True, True, id="candidate"),
        pytest.param(False, False, id="running"),
    ],
)
def test_activate(candidate: bool, committed: bool) -> None:
    """``activate`` creates classifiers, forwarding domain and flow points, then validates and commits."""
    backend = make_backend(candidate=candidate)
    circuit_id = backend.activate(**connection_args(circuit_id=None))
    assert circuit_id
    assert edited_configs(backend) == [
        Ciena8190.create_classifier(name="opennsa-ams-2394", vlan=2394),
        Ciena8190.create_classifier(name="opennsa-nyc-2394", vlan=2394),
        Ciena8190.create_forwarding_domain(name="opennsa-ams-nyc-2394-2394", description="opennsa-ams-nyc-2394-2394"),
        Ciena8190.create_flow_point(
            name="opennsa-ams-2394",
            fd="opennsa-ams-nyc-2394-2394",
            port="22",
            classifier="opennsa-ams-2394",
            description="opennsa-ams-2394",
        ),
        Ciena8190.create_flow_point(
            name="opennsa-nyc-2394",
            fd="opennsa-ams-nyc-2394-2394",
            port="23",
            classifier="opennsa-nyc-2394",
            description="opennsa-nyc-2394",
        ),
    ]
    backend._manager.validate.assert_called_once_with(source=Ciena8190.CANDIDATE if candidate else Ciena8190.RUNNING)
    assert backend._manager.commit.called is committed


def test_activate_vlans_must_match() -> None:
    """``activate`` refuses VLAN translation."""
    backend = make_backend()
    with pytest.raises(NsiException, match="VLANs must match"):
        backend.activate(**connection_args(dst_vlan=2395))
    backend._manager.edit_config.assert_not_called()


def test_deactivate() -> None:
    """``deactivate`` disables both flow points of the circuit and commits."""
    backend = make_backend()
    backend.deactivate(**connection_args())
    assert sorted(edited_configs(backend)) == sorted(
        [Ciena8190.disable_flow_point(name="FP-22-2394"), Ciena8190.disable_flow_point(name="FP-23-2394")]
    )
    backend._manager.commit.assert_called_once()


@pytest.mark.parametrize(
    ("device", "classifiers"),
    [
        pytest.param(DEVICE, {"CL-23-2394"}, id="classifier-in-use-by-another-flow-point"),
        pytest.param(UNSHARED_DEVICE, {"CL-22-2394", "CL-23-2394"}, id="classifiers-free"),
    ],
)
def test_terminate(device: Dict[str, str], classifiers: set[str]) -> None:
    """``terminate`` deletes flow points, then the forwarding domain, then the classifiers no one else uses."""
    backend = make_backend(device)
    backend.terminate(**connection_args())
    configs = edited_configs(backend)
    assert set(configs[:2]) == {
        Ciena8190.delete_flow_point(name="FP-22-2394"),
        Ciena8190.delete_flow_point(name="FP-23-2394"),
    }
    assert configs[2] == Ciena8190.delete_forwarding_domain(name="FD-22-23")
    assert set(configs[3:]) == {Ciena8190.delete_classifier(name=name) for name in classifiers}
    backend._manager.commit.assert_called_once()


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        pytest.param(
            "terminate",
            [
                Ciena8190.delete_flow_point(name="FP-22-2394"),
                Ciena8190.delete_forwarding_domain(name=FORWARDING_DOMAIN),
                Ciena8190.delete_classifier(name="CL-22-2394"),
            ],
            id="terminate-finishes-it",
        ),
        pytest.param(
            "deactivate", [Ciena8190.disable_flow_point(name="FP-22-2394")], id="deactivate-disables-the-rest"
        ),
    ],
)
def test_partly_deleted_circuit(method: str, expected: List[str]) -> None:
    """A circuit that an earlier terminate left with one flow point is still handled, by what remains."""
    backend = make_backend(PARTIAL_DEVICE)
    getattr(backend, method)(**connection_args())
    assert edited_configs(backend) == expected
    backend._manager.commit.assert_called_once()


@pytest.mark.parametrize("method", ["deactivate", "terminate"])
def test_circuit_not_on_device(method: str) -> None:
    """A circuit that is not on the device is gone: ``deactivate`` and ``terminate`` succeed, so they can be retried."""
    backend = make_backend()
    getattr(backend, method)(**connection_args(src_vlan=2000, dst_vlan=2000))
    backend._manager.edit_config.assert_not_called()
    backend._manager.commit.assert_not_called()


@pytest.mark.parametrize("method", ["deactivate", "terminate"])
def test_foreign_flow_point_without_vlan_does_not_hide_the_circuit(method: str) -> None:
    """A flow point of someone else that uses a classifier without VLAN does not stop the primitives."""
    backend = make_backend(FOREIGN_VLAN_LESS_DEVICE)
    getattr(backend, method)(**connection_args())
    backend._manager.commit.assert_called_once()
    assert all("FD-foreign" not in config and "FP-9" not in config for config in edited_configs(backend))


@pytest.mark.parametrize("method", ["deactivate", "terminate"])
def test_unreadable_device_is_not_a_missing_circuit(method: str) -> None:
    """A device that cannot be read fails the primitive: that is not the same as a circuit that is gone."""
    backend = make_backend()
    session = backend._manager
    session.get.side_effect = OSError("session closed")
    with patch("supa.nrm.backends.ciena8190.manager.connect", side_effect=OSError("unreachable")) as connect:
        with pytest.raises(NsiException, match="Failed to parse"):
            getattr(backend, method)(**connection_args())
    connect.assert_called_once()
    session.edit_config.assert_not_called()


@pytest.mark.parametrize("circuit_id", [None, ""], ids=["none", "empty"])
def test_terminate_never_activated(circuit_id: str | None) -> None:
    """``terminate`` does not contact the device for a connection without a circuit_id."""
    backend = make_backend()
    backend.terminate(**connection_args(circuit_id=circuit_id))
    backend._manager.get.assert_not_called()
    backend._manager.edit_config.assert_not_called()


@pytest.mark.parametrize("method", ["deactivate", "terminate"])
def test_circuit_created_after_first_lookup(method: str) -> None:
    """``deactivate`` and ``terminate`` re-read the device, so they find a circuit created after the first read."""
    no_fds = '<data><fds xmlns="urn:ciena:params:xml:ns:yang:ciena-pn:ciena-mef-fd"/></data>'
    device = {**DEVICE, Ciena8190.GET_FORWARDING_DOMAINS: no_fds}
    backend = make_backend(device)
    assert backend._get_circuit(**CIRCUIT) is None
    device[Ciena8190.GET_FORWARDING_DOMAINS] = FORWARDING_DOMAINS_XML
    getattr(backend, method)(**connection_args())
    backend._manager.commit.assert_called_once()


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        pytest.param("_create_classifier", {"name": "c", "vlan": 2394}, id="create-classifier"),
        pytest.param("_create_forwarding_domain", {"name": "fd"}, id="create-forwarding-domain"),
        pytest.param(
            "_create_flow_point", {"name": "fp", "fd": "fd", "port": "22", "classifier": "c"}, id="create-flow-point"
        ),
        pytest.param("_delete_classifier", {"name": "c"}, id="delete-classifier"),
        pytest.param("_delete_forwarding_domain", {"name": "fd"}, id="delete-forwarding-domain"),
        pytest.param("_delete_flow_point", {"name": "fp"}, id="delete-flow-point"),
        pytest.param("_disable_flow_point", {"name": "fp"}, id="disable-flow-point"),
    ],
)
@pytest.mark.parametrize("candidate", [True, False], ids=["candidate", "running"])
def test_edit_config_failure(method: str, kwargs: Dict[str, Any], candidate: bool) -> None:
    """An ``edit_config`` that the device refuses discards the candidate configuration and raises."""
    backend = make_backend(candidate=candidate)
    backend._manager.edit_config.side_effect = rpc_error("rejected")
    with pytest.raises(NsiException, match="Failed to"):
        getattr(backend, method)(**kwargs)
    assert backend._manager.discard_changes.called is candidate


@pytest.mark.parametrize(
    ("method", "operation"),
    [
        pytest.param("_validate", "validate", id="validate"),
        pytest.param("_commit", "commit", id="commit"),
    ],
)
def test_validate_or_commit_failure(method: str, operation: str) -> None:
    """A validate or commit that the device refuses discards the candidate configuration and raises."""
    backend = make_backend()
    getattr(backend._manager, operation).side_effect = rpc_error("invalid")
    with pytest.raises(NsiException, match=f"Failed to {operation} the configuration"):
        getattr(backend, method)()
    backend._manager.discard_changes.assert_called_once()


def test_discard_failure() -> None:
    """A failed discard raises an ``NsiException``."""
    backend = make_backend()
    backend._manager.discard_changes.side_effect = OSError("locked")
    with pytest.raises(NsiException, match="Failed to discard the configuration"):
        backend._discard()
