#  Copyright 2020 SURF.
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
"""Generate a NSI topology document.

Example topology document::

    <?xml version='1.0' encoding='iso-8859-1'?>
    <ns3:Topology xmlns:ns3="http://schemas.ogf.org/nml/2013/05/base#"
                  xmlns:ns5="http://schemas.ogf.org/nsi/2013/12/services/definition"
                  id="urn:ogf:network:example.domain:2001:topology"
                  version="2022-06-06T13:25:37+00:00">

      <ns3:name>example.domain topology</ns3:name>
      <ns3:Lifetime>
        <ns3:start>2022-06-06T13:25:37+00:00</ns3:start>
        <ns3:end>2022-06-13T13:25:37+00:00</ns3:end>
      </ns3:Lifetime>

      <ns3:BidirectionalPort id="urn:ogf:network:example.domain:2001:topology:port1">
        <ns3:name>port description</ns3:name>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:in"/>
        <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:out"/>
      </ns3:BidirectionalPort>

      <ns5:serviceDefinition id="urn:ogf:network:example.domain:2001:topology:sd:EVTS.A-GOLE">
        <name>GLIF Automated GOLE Ethernet VLAN Transfer Service</name>
        <serviceType>http://services.ogf.org/nsi/2013/12/descriptions/EVTS.A-GOLE</serviceType>
      </ns5:serviceDefinition>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasService">
        <ns3:SwitchingService encoding="http://schemas.ogf.org/nml/2012/10/ethernet"
                              id="urn:ogf:network:example.domain:2001:topology:switch:EVTS.A-GOLE"
                              labelSwapping="true"
                              labelType="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">
          <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasInboundPort">
            <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:in"/>
          </ns3:Relation>
          <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasOutboundPort">
            <ns3:PortGroup id="urn:ogf:network:example.domain:2001:topology:port1:out"/>
          </ns3:Relation>
          <ns5:serviceDefinition id="urn:ogf:network:example.domain:2001:topology:sd:EVTS.A-GOLE"/>
        </ns3:SwitchingService>
      </ns3:Relation>

      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasInboundPort">
        <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet"
                       id="urn:ogf:network:example.domain:2001:topology:port1:in">
          <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1779-1799</ns3:LabelGroup>
        </ns3:PortGroup>
      </ns3:Relation>
      <ns3:Relation type="http://schemas.ogf.org/nml/2013/05/base#hasOutboundPort">
        <ns3:PortGroup encoding="http://schemas.ogf.org/nml/2012/10/ethernet"
                       id="urn:ogf:network:example.domain:2001:topology:port1:out">
          <ns3:LabelGroup labeltype="http://schemas.ogf.org/nml/2012/10/ethernet#vlan">1779-1799</ns3:LabelGroup>
        </ns3:PortGroup>
      </ns3:Relation>

    </ns3:Topology>
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Sequence, cast

import cherrypy
import structlog
from lxml.etree import Element, QName, SubElement, tostring  # noqa: S410
from sqlalchemy.orm import scoped_session

from supa import settings
from supa.db.model import Topology
from supa.documents.store import TOPOLOGY, serve_document

if TYPE_CHECKING:  # supa.nrm.backend reads settings at import, which must happen after the command line options
    from supa.nrm.backend import STP

log = structlog.get_logger(__name__)


@dataclass
class StpChanges:
    """The ids of the STP's that :func:`sync_stps` added, changed and disabled."""

    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)


def sync_stps(session: scoped_session, nrm_stps: list[STP]) -> StpChanges:
    """Bring the list of STP's in the database in line with the topology from the NRM.

    STP's that the NRM no longer reports are disabled, not deleted.
    The caller commits.

    Args:
        session: Database session.
        nrm_stps: The STP's as the NRM reports them.

    Returns:
        The ids of the STP's that were added, changed and disabled.
    """
    changes = StpChanges()
    stps = {stp.stp_id: stp for stp in session.query(Topology)}
    for nrm_stp in nrm_stps:
        _sync_stp(session, stps, nrm_stp, changes)
    nrm_stp_ids = {nrm_stp.stp_id for nrm_stp in nrm_stps}
    for stp in (stp for stp in stps.values() if stp.enabled and stp.stp_id not in nrm_stp_ids):
        log.info("disable vanished STP", stp_id=stp.stp_id, port_id=stp.port_id, vlans=stp.vlans)
        stp.enabled = False
        changes.disabled.append(stp.stp_id)
    return changes


STP_FIELDS = ("port_id", "vlans", "description", "is_alias_in", "is_alias_out", "bandwidth", "enabled")
"""The fields of an STP from the NRM that are stored in the ``topology`` table, next to its id."""


def _sync_stp(session: scoped_session, stps: dict[str, Topology], nrm_stp: STP, changes: StpChanges) -> None:
    """Add the STP to the database or update it, and record that in `changes`.

    `stps` holds the rows of the table by STP id, and gets the new row.
    """
    if nrm_stp.topology != settings.topology:
        log.debug("skip STP with unknown topology", stp=nrm_stp.stp_id, topology=nrm_stp.topology)
        return
    new_values = {name: getattr(nrm_stp, name) for name in STP_FIELDS}
    if (stp := stps.get(nrm_stp.stp_id)) is None:
        log.info("add new STP", stp_id=nrm_stp.stp_id, port_id=nrm_stp.port_id, vlans=nrm_stp.vlans)
        stps[nrm_stp.stp_id] = Topology(stp_id=nrm_stp.stp_id, **new_values)
        session.add(stps[nrm_stp.stp_id])
        changes.added.append(nrm_stp.stp_id)
        return
    modified = [name for name, value in new_values.items() if getattr(stp, name) != value]
    if modified:
        log.info("update existing STP", stp_id=nrm_stp.stp_id, modified=modified, vlans=nrm_stp.vlans)
        for name in modified:
            setattr(stp, name, new_values[name])
        changes.changed.append(nrm_stp.stp_id)


"""Namespace map for topology document."""
nsmap = {
    "ns3": "http://schemas.ogf.org/nml/2013/05/base#",
    "ns4": "http://schemas.ogf.org/nml/2012/10/ethernet",
    "ns5": "http://schemas.ogf.org/nsi/2013/12/services/definition",
}


def build_topology(stps: Sequence[Topology], version: datetime, expires: datetime) -> bytes:
    """Build the NSI topology document.

    The STP's are sorted by id, so that the same STP's always give the same document.

    Args:
        stps: The enabled STP's.
        version: Version of the document, also the start of its lifetime.
        expires: End of the lifetime of the document.

    Returns:
        The document as ISO-8859-1 encoded XML.
    """
    network_id = settings.topology_id
    stps = sorted(stps, key=lambda stp: stp.stp_id)

    # topology
    topology = Element(QName(nsmap["ns3"], "Topology"), nsmap=nsmap)
    topology.set("id", network_id)
    topology.set("version", version.isoformat(timespec="seconds"))
    # name + lifetime
    name = SubElement(topology, QName(nsmap["ns3"], "name"))
    name.text = settings.topology_name
    lifetime = SubElement(topology, QName(nsmap["ns3"], "Lifetime"))
    lifetime_start = SubElement(lifetime, QName(nsmap["ns3"], "start"))
    lifetime_start.text = version.isoformat(timespec="seconds")
    lifetime_end = SubElement(lifetime, QName(nsmap["ns3"], "end"))
    lifetime_end.text = expires.isoformat(timespec="seconds")
    # BidirectionalPort's
    for stp in stps:
        bidirectional_port = SubElement(topology, QName(nsmap["ns3"], "BidirectionalPort"))
        bidirectional_port.set("id", f"{network_id}:{stp.stp_id}")
        bidirectional_port_name = SubElement(bidirectional_port, QName(nsmap["ns3"], "name"))
        bidirectional_port_name.text = stp.description
        bidirectional_port_group = SubElement(bidirectional_port, QName(nsmap["ns3"], "PortGroup"))
        bidirectional_port_group.set("id", f"{network_id}:{stp.stp_id}:in")
        bidirectional_port_group = SubElement(bidirectional_port, QName(nsmap["ns3"], "PortGroup"))
        bidirectional_port_group.set("id", f"{network_id}:{stp.stp_id}:out")
    # serviceDefinition
    service_definition = SubElement(topology, QName(nsmap["ns5"], "serviceDefinition"))
    service_definition.set("id", f"{network_id}:sd:EVTS.A-GOLE")
    service_definition_name = SubElement(service_definition, "name")
    service_definition_name.text = "GLIF Automated GOLE Ethernet VLAN Transfer Service"
    service_definition_service_type = SubElement(service_definition, "serviceType")
    service_definition_service_type.text = "http://services.ogf.org/nsi/2013/12/descriptions/EVTS.A-GOLE"
    relation = SubElement(topology, QName(nsmap["ns3"], "Relation"))
    relation.set("type", "http://schemas.ogf.org/nml/2013/05/base#hasService")
    relation_sw = SubElement(relation, QName(nsmap["ns3"], "SwitchingService"))
    relation_sw.set("encoding", "http://schemas.ogf.org/nml/2012/10/ethernet")
    relation_sw.set("id", f"{network_id}:switch:EVTS.A-GOLE")
    relation_sw.set("labelSwapping", "true" if settings.label_swapping else "false")
    relation_sw.set("labelType", "http://schemas.ogf.org/nml/2012/10/ethernet#vlan")
    for relation_type, suffix in DIRECTIONS:
        _add_port_group_ids(relation_sw, stps, relation_type, suffix)
    relation_switching_sd = SubElement(relation_sw, QName(nsmap["ns5"], "serviceDefinition"))
    relation_switching_sd.set("id", f"{network_id}:sd:EVTS.A-GOLE")
    # inbound and outbound PortGroup's
    for relation_type, suffix in DIRECTIONS:
        _add_port_groups(topology, stps, relation_type, suffix)

    return cast(bytes, tostring(topology, encoding="iso-8859-1", pretty_print=True))


DIRECTIONS = (
    ("http://schemas.ogf.org/nml/2013/05/base#hasInboundPort", "in"),
    ("http://schemas.ogf.org/nml/2013/05/base#hasOutboundPort", "out"),
)
"""The relation type and the PortGroup id suffix of both directions of an STP."""


def _add_port_group_ids(switching_service: Any, stps: Sequence[Topology], relation_type: str, suffix: str) -> None:
    """Add to the SwitchingService the relation that lists the PortGroup ids of one direction."""
    relation = SubElement(switching_service, QName(nsmap["ns3"], "Relation"))
    relation.set("type", relation_type)
    for stp in stps:
        port_group = SubElement(relation, QName(nsmap["ns3"], "PortGroup"))
        port_group.set("id", f"{settings.topology_id}:{stp.stp_id}:{suffix}")


def _add_port_groups(topology: Any, stps: Sequence[Topology], relation_type: str, suffix: str) -> None:
    """Add to the topology the relation with the PortGroup's of one direction."""
    relation = SubElement(topology, QName(nsmap["ns3"], "Relation"))
    relation.set("type", relation_type)
    for stp in stps:
        _add_port_group(relation, stp, suffix)


def _add_port_group(relation: Any, stp: Topology, suffix: str) -> None:
    """Add the PortGroup of one direction of an STP, with its VLANs, alias and capacity."""
    port_group = SubElement(relation, QName(nsmap["ns3"], "PortGroup"))
    port_group.set("encoding", "http://schemas.ogf.org/nml/2012/10/ethernet")
    port_group.set("id", f"{settings.topology_id}:{stp.stp_id}:{suffix}")
    # LabelGroup
    label_group = SubElement(port_group, QName(nsmap["ns3"], "LabelGroup"))
    label_group.set("labeltype", "http://schemas.ogf.org/nml/2012/10/ethernet#vlan")
    label_group.text = stp.vlans
    # isAlias
    if stp.is_alias_in and stp.is_alias_out:
        alias_relation = SubElement(port_group, QName(nsmap["ns3"], "Relation"))
        alias_relation.set("type", "http://schemas.ogf.org/nml/2013/05/base#isAlias")
        alias_port_group = SubElement(alias_relation, QName(nsmap["ns3"], "PortGroup"))
        alias_port_group.set("id", stp.is_alias_in if suffix == "in" else stp.is_alias_out)
    # capacity extension
    capacity = SubElement(port_group, QName(nsmap["ns4"], "capacity"))
    capacity.text = str(stp.bandwidth * 1000000)
    granularity = SubElement(port_group, QName(nsmap["ns4"], "granularity"))
    granularity.text = str(1000000)
    minimum_reservable_capacity = SubElement(port_group, QName(nsmap["ns4"], "minimumReservableCapacity"))
    minimum_reservable_capacity.text = str(1000000)
    maximum_reservable_capacity = SubElement(port_group, QName(nsmap["ns4"], "maximumReservableCapacity"))
    maximum_reservable_capacity.text = str(stp.bandwidth * 1000000)


class TopologyEndpoint(object):
    """A cherryPy application that serves the NSI topology document stored by the refresh job."""

    @cherrypy.expose  # type: ignore[untyped-decorator]
    def index(self) -> bytes:
        """Index returns the stored NSI topology document."""
        return serve_document(TOPOLOGY)
