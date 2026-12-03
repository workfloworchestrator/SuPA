from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import cherrypy
import pytest
from cherrypy.test import helper
from lxml.etree import XMLParser, fromstring, tostring  # noqa: S410

from supa import settings
from supa.documents.topology import TopologyEndpoint, build_topology

PARSER = XMLParser(remove_blank_text=True)
"""Drop the indentation, which moves with the elements when they are sorted."""


def canonical(element: Any) -> None:
    """Sort the children of an element, recursively, so that documents compare without regard to element order."""
    for child in element:
        canonical(child)
    element[:] = sorted(element, key=tostring)


topology = b"""<?xml version="1.0"?>
<ns3:Topology xmlns:ns3="http://schemas.ogf.org/nml/2013/05/base#" xmlns:ns4="http://schemas.ogf.org/nml/2012/10/ethernet" xmlns:ns5="http://schemas.ogf.org/nsi/2013/12/services/definition" id="urn:ogf:network:example.domain:2001:topology" version="2024-05-01T13:54:22+00:00">
  <ns3:name>example.domain topology</ns3:name>
  <ns3:Lifetime>
    <ns3:start>2024-05-01T13:54:22+00:00</ns3:start>
    <ns3:end>2024-05-08T13:54:22+00:00</ns3:end>
  </ns3:Lifetime>
  <ns3:BidirectionalPort id="urn:ogf:network:example.domain:2001:topology:port1">
    <ns3:name/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:in"/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:out"/>
  </ns3:BidirectionalPort>
  <ns3:BidirectionalPort id="urn:ogf:network:example.domain:2001:topology:port2">
    <ns3:name/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port2:in"/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port2:out"/>
  </ns3:BidirectionalPort>
  <ns3:BidirectionalPort id="urn:ogf:network:example.domain:2001:topology:enni.port1">
    <ns3:name>To external network</ns3:name>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port1:in"/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port1:out"/>
  </ns3:BidirectionalPort>
  <ns3:BidirectionalPort id="urn:ogf:network:example.domain:2001:topology:enni.port2">
    <ns3:name/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port2:in"/>
    <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port2:out"/>
  </ns3:BidirectionalPort>
  <ns5:serviceDefinition id="urn:ogf:network:example.domain:2001:topology:sd:EVTS.A-GOLE">
    <name>GLIF Automated GOLE Ethernet VLAN Transfer Service</name>
    <serviceType>http://services.ogf.org/nsi/2013/12/descriptions/EVTS.A-GOLE</serviceType>
  </ns5:serviceDefinition>
  <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasService">
    <ns3:SwitchingService encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:switch:EVTS.A-GOLE" labelSwapping="true" labelType="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasInboundPort">
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:in"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port2:in"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port1:in"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port2:in"/>
      </ns3:Relation>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasOutboundPort">
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:out"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port2:out"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port1:out"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:enni.port2:out"/>
      </ns3:Relation>
      <ns5:serviceDefinition id="urn:ogf:network:example.domain:2001:topology:sd:EVTS.A-GOLE"/>
    </ns3:SwitchingService>
  </ns3:Relation>
  <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasInboundPort">
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:port1:in">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1779-1799</ns3:LabelGroup>
      <ns4:capacity>1000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>1000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:port2:in">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1779-1799</ns3:LabelGroup>
      <ns4:capacity>1000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>1000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:enni.port1:in">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">2-4094</ns3:LabelGroup>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#isAlias">
        <ns3:PortGroup id="urn:ogf:network:domain:1999:topology:neighbour-1-out"/>
      </ns3:Relation>
      <ns4:capacity>10000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>10000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:enni.port2:in">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1000-1009</ns3:LabelGroup>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#isAlias">
        <ns3:PortGroup id="urn:ogf:network:domain:2024::3-out"/>
      </ns3:Relation>
      <ns4:capacity>10000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>10000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
  </ns3:Relation>
  <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasOutboundPort">
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:port1:out">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1779-1799</ns3:LabelGroup>
      <ns4:capacity>1000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>1000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:port2:out">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1779-1799</ns3:LabelGroup>
      <ns4:capacity>1000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>1000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:enni.port1:out">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">2-4094</ns3:LabelGroup>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#isAlias">
        <ns3:PortGroup id="urn:ogf:network:domain:1999:topology:neighbour-1-in"/>
      </ns3:Relation>
      <ns4:capacity>10000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>10000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
    <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet" id="urn:ogf:network:example.domain:2001:topology:enni.port2:out">
      <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1000-1009</ns3:LabelGroup>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#isAlias">
        <ns3:PortGroup id="urn:ogf:network:domain:2024::3-in"/>
      </ns3:Relation>
      <ns4:capacity>10000000000</ns4:capacity>
      <ns4:granularity>1000000</ns4:granularity>
      <ns4:minimumReservableCapacity>1000000</ns4:minimumReservableCapacity>
      <ns4:maximumReservableCapacity>10000000000</ns4:maximumReservableCapacity>
    </ns3:PortGroup>
  </ns3:Relation>
</ns3:Topology>
"""  # noqa: E501, B950


@pytest.mark.usefixtures("stored_documents")
class SimpleCPTest(helper.CPWebCase):
    """Simple Cherry Pie test server."""

    helper.CPWebCase.interactive = False

    @staticmethod
    def setup_server() -> None:
        """Mount endpoint that needs to be tested."""
        cherrypy.tree.mount(TopologyEndpoint(), "/topology", {})

    def test_topology_document_generation(self) -> None:
        """Test the correct generation of the topology document."""
        page = self.getPage("/topology/")
        self.assertStatus("200 OK")
        actual_topology = fromstring(page[2], PARSER)  # noqa: S320
        expected_topology = fromstring(topology, PARSER)  # noqa: S320
        # remove version attribute from Topology and complete Lifetime element because the timestamps will never match
        actual_topology.attrib["version"] = ""
        lifetime = actual_topology.find("{http://schemas.ogf.org/nml/2013/05/base#}Lifetime")
        actual_topology.remove(lifetime)  # type: ignore[arg-type]
        expected_topology.attrib["version"] = ""
        lifetime = expected_topology.find("{http://schemas.ogf.org/nml/2013/05/base#}Lifetime")
        expected_topology.remove(lifetime)  # type: ignore[arg-type]
        canonical(actual_topology)
        canonical(expected_topology)

        assert tostring(actual_topology) == tostring(expected_topology)

    def test_lifetime_runs_from_version_to_expiry(self) -> None:
        """The document starts its lifetime at its version and ends it at ``document_lifetime`` later."""
        page = self.getPage("/topology/")

        topology_root = fromstring(page[2])  # noqa: S320
        ns3 = "{http://schemas.ogf.org/nml/2013/05/base#}"
        start = datetime.fromisoformat(topology_root.find(f"{ns3}Lifetime/{ns3}start").text)  # type: ignore[union-attr, arg-type]
        end = datetime.fromisoformat(topology_root.find(f"{ns3}Lifetime/{ns3}end").text)  # type: ignore[union-attr, arg-type]
        assert topology_root.attrib["version"] == start.isoformat()
        assert (end - start).total_seconds() == settings.document_lifetime


def test_build_topology_does_not_depend_on_the_order_of_the_stps() -> None:
    """The same STP's always give the same document, whatever order the database returns them in."""
    stps = [
        SimpleNamespace(stp_id=name, vlans="1-10", bandwidth=100, description=None, is_alias_in=None, is_alias_out=None)
        for name in ("b", "c", "a")
    ]
    version = datetime(2026, 12, 3, tzinfo=timezone.utc)

    assert build_topology(stps, version, version) == build_topology(stps[::-1], version, version)
