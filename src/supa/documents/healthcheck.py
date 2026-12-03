#  Copyright 2022 SURF.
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
"""Healthcheck endpoint."""

from typing import Union

import cherrypy
from htmlgen import Document, Heading, Paragraph

from supa import settings


def _check_topology() -> bool:
    """Verify that the topology refresh job has succeeded within ``topology_refresh_max_age`` seconds.

    The check does not call the NRM, the refresh job does.
    """
    from supa.job.topology import refresh_age

    return refresh_age().total_seconds() <= settings.topology_refresh_max_age


class HealthcheckEndpoint(object):
    """A cherryPy application to generate a healthcheck document."""

    @cherrypy.expose  # type: ignore[untyped-decorator]
    def index(self) -> Union[str, bytes]:
        """Index returns the generated healthcheck document."""
        document = Document("SuPA healthcheck")
        document.append_body(Heading(3, "SuPA healthcheck"))
        if not settings.healthcheck_with_topology:
            document.append_body(Paragraph("NRM topology: IGNORE"))
        elif _check_topology():
            document.append_body(Paragraph("NRM topology: OK"))
        else:
            document.append_body(Paragraph("NRM topology: FAIL"))
            cherrypy.response.status = 503
            cherrypy.response.headers["Retry-After"] = 60

        return bytes(str(document), "utf-8")
