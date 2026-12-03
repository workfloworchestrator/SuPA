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
"""Module with function for communication with the PolyNSI connection requester."""

from functools import cache

import grpc
import structlog

from supa import settings
from supa.grpc_nsi.connection_requester_pb2_grpc import ConnectionRequesterStub
from supa.grpc_nsi.discovery_pb2_grpc import DiscoveryRequesterStub

logger = structlog.get_logger(__name__)


def _channel() -> grpc.Channel:
    """Open a channel to PolyNSI."""
    return grpc.insecure_channel(f"{settings.grpc_client_insecure_host}:{settings.grpc_client_insecure_port}")


def get_stub() -> ConnectionRequesterStub:
    """Get the connection requester stub."""
    stub = ConnectionRequesterStub(_channel())
    return stub


@cache
def get_discovery_stub() -> DiscoveryRequesterStub:
    """Get the discovery requester stub for the DDS notifications; the channel is made once."""
    return DiscoveryRequesterStub(_channel())
