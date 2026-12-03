#  Copyright 2026 SURF.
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
"""Let the NRM tell SuPA that its STP's changed: ``POST /refresh``, on a server of its own.

The path prefixes of the document server, ``/topology`` and ``/discovery``, are routed from outside in a deployment.
The refresh endpoint therefore has its own port, that only the NRM needs to reach.
"""

import hmac
from typing import Dict, Optional
from uuid import UUID

import cherrypy
import structlog
from cheroot.wsgi import Server
from cherrypy.process.servers import ServerAdapter
from pydantic import BaseModel, Field, ValidationError

from supa import settings
from supa.job.topology import request_refresh

log = structlog.get_logger(__name__)

MAX_BODY_BYTES = 4096
"""Largest request body that the refresh server accepts."""

MAX_TOPOLOGY_LENGTH = 255

APP_CONFIG = {
    "/": {
        "tools.response_headers.on": True,
        "tools.response_headers.headers": [("Content-Type", "application/json")],
        "tools.trailing_slash.on": False,
    }
}
"""Configuration of the refresh application, so that ``POST /refresh`` works whatever the global configuration is."""


def _check_token() -> None:
    """Require the ``refresh_token`` as a bearer token, when one is configured."""
    if not (token := settings.refresh_token):
        return
    scheme, _, supplied = cherrypy.request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.encode(), token.encode()):
        cherrypy.response.headers["WWW-Authenticate"] = "Bearer"
        raise cherrypy.HTTPError(401, "A valid bearer token is required.")


class RefreshRequest(BaseModel):
    """The optional body of ``POST /refresh``. The fields are used for logging only."""

    process_id: Optional[UUID] = None
    subscription_id: Optional[UUID] = None
    topology: Optional[str] = Field(default=None, max_length=MAX_TOPOLOGY_LENGTH)


def _read_trigger() -> Dict[str, str]:
    """Read and validate the body, an empty one is fine, and return the fields that the caller supplied.

    The read is bounded here, whatever the server limit is.
    """
    raw = cherrypy.request.rfile.read(MAX_BODY_BYTES + 1)
    if len(raw) > MAX_BODY_BYTES:
        raise cherrypy.HTTPError(413, f"The body is larger than {MAX_BODY_BYTES} bytes.")
    try:
        request = RefreshRequest.model_validate_json(raw) if raw else RefreshRequest()
    except ValidationError:
        raise cherrypy.HTTPError(
            400, "The body must be a JSON object with optional process_id, subscription_id (UUIDs) and topology."
        ) from None
    return {name: str(value) for name, value in request.model_dump().items() if value is not None}


class RefreshEndpoint(object):
    """A cherryPy application that accepts a request to refresh the topology."""

    _cp_config = {"request.process_request_body": False}

    @cherrypy.expose  # type: ignore[untyped-decorator]
    @cherrypy.tools.allow(methods=["POST"])  # type: ignore[untyped-decorator]
    def index(self) -> bytes:
        """Trigger a refresh run and answer ``202`` at once, without reading from the NRM.

        The optional JSON body ``{"process_id": ..., "subscription_id": ..., "topology": ...}`` is for the log.
        """
        _check_token()
        trigger = _read_trigger()
        log.info("refresh trigger received", client=cherrypy.request.remote.ip, **trigger)
        request_refresh(trigger)
        cherrypy.response.status = 202
        return b'{"status": "accepted"}'


def start_refresh_server() -> None:
    """Serve ``POST /refresh`` on ``refresh_server_host`` and ``refresh_server_port``, when the web engine starts."""
    if not settings.refresh_token:
        log.warning("the refresh server has no refresh_token, any client that reaches the port can trigger a refresh")
    tree = type(cherrypy.tree)()
    tree.mount(RefreshEndpoint(), "/refresh", APP_CONFIG)
    server = Server((settings.refresh_server_host, settings.refresh_server_port), tree, numthreads=8)
    server.max_request_body_size = MAX_BODY_BYTES
    ServerAdapter(cherrypy.engine, server).subscribe()
    log.info(
        "refresh server configured",
        refresh_server_host=settings.refresh_server_host,
        refresh_server_port=settings.refresh_server_port,
    )
