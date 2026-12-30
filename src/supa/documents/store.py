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
"""Store the generated NSI documents and serve them, with a version that follows the content.

nsi-dds replaces a stored document only for a strictly greater version
and deletes it once its expiry has passed.
The version therefore changes only when the content changes,
or when the document is reissued to move its expiry,
and it never goes down.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from hashlib import sha256
from typing import Callable, Optional

import cherrypy
import structlog
from sqlalchemy.orm import defer, scoped_session

from supa import settings
from supa.db.model import Document
from supa.util.timestamp import EPOCH, current_timestamp

log = structlog.get_logger(__name__)

TOPOLOGY = "topology"
"""Type of the topology document."""

NSA = "nsa"
"""Type of the discovery document."""

DocumentBuilder = Callable[[datetime, datetime], bytes]
"""Build a document from its version and its expiry."""


@dataclass
class DocumentUpdate:
    """What :func:`update_document` did with one document."""

    type: str
    version: datetime
    expires: datetime
    content_changed: bool
    reason: Optional[str]
    """``initial``, ``content`` or ``reissue``; ``None`` when the version was kept."""


def settings_problems() -> list[str]:
    """Return what is wrong with the refresh and document settings; each problem breaks the job or a document."""
    expires_first = "document_lifetime must be greater than document_reissue_interval, or a document expires first"
    always_failing = (
        "topology_refresh_max_age must be greater than topology_refresh_interval, or the health check fails"
    )
    checks = [
        (settings.topology_refresh_interval < 1, "topology_refresh_interval must be at least 1 second"),
        (settings.document_reissue_interval < 1, "document_reissue_interval must be at least 1 second"),
        (settings.document_lifetime <= settings.document_reissue_interval, expires_first),
        (
            settings.healthcheck_with_topology
            and settings.topology_refresh_max_age <= settings.topology_refresh_interval,
            always_failing,
        ),
    ]
    return [message for failed, message in checks if failed]


def choose_version(
    stored_version: Optional[datetime], content_changed: bool, now: datetime
) -> Optional[tuple[datetime, str]]:
    """Decide on the version of a document.

    Args:
        stored_version: Version of the stored document, ``None`` when there is none.
        content_changed: Whether the content differs from the stored document.
        now: The current time, in whole seconds.

    Returns:
        The new version and the reason for it, or ``None`` to keep the stored version.
    """
    if stored_version is None:
        return now, "initial"
    if content_changed:
        reason = "content"
    elif now >= stored_version + timedelta(seconds=settings.document_reissue_interval):
        reason = "reissue"
    else:
        return None
    # versions have a resolution of one second, so two changes within one second need +1 s
    return max(now, stored_version + timedelta(seconds=1)), reason


def update_document(session: scoped_session, doc_type: str, document_id: str, build: DocumentBuilder) -> DocumentUpdate:
    """Store a new version of a document when its content changed or it is due for reissue.

    The content hash covers the document without its version, expiry and lifetime.

    Args:
        session: Database session; the caller commits.
        doc_type: :data:`TOPOLOGY` or :data:`NSA`.
        document_id: The id of the document, for the log.
        build: Builds the document from its version and expiry.

    Returns:
        What was decided, with the version and expiry that are now stored.
    """
    now = current_timestamp().replace(microsecond=0)
    content_hash = sha256(build(EPOCH, EPOCH)).hexdigest()
    row = session.get(Document, doc_type, options=[defer(Document.content)])  # the old content is never read
    content_changed = row is None or row.content_hash != content_hash
    chosen = choose_version(row.version if row else None, content_changed, now)
    if chosen is None:
        assert row is not None  # noqa: S101
        return DocumentUpdate(doc_type, row.version, row.expires, False, None)
    version, reason = chosen
    expires = version + timedelta(seconds=settings.document_lifetime)
    content = build(version, expires)
    if row is None:
        session.add(
            Document(type=doc_type, content_hash=content_hash, version=version, expires=expires, content=content)
        )
    else:
        row.content_hash, row.version, row.expires, row.content = content_hash, version, expires, content
    log.info(
        "new document version",
        type=doc_type,
        id=document_id,
        version=version.isoformat(),
        expires=expires.isoformat(),
        reason=reason,
    )
    return DocumentUpdate(doc_type, version, expires, content_changed, reason)


def serve_document(doc_type: str) -> bytes:
    """Return a stored document for a cherrypy handler, with ``Last-Modified``, ``ETag`` and ``304``.

    ``If-None-Match`` is checked first, then ``If-Modified-Since``. The answer is ``503`` with
    ``Retry-After`` when the refresh job has not stored the document yet.
    """
    from supa.db.session import db_session

    with db_session() as session:
        row = session.get(Document, doc_type)
        stored = None if row is None else (row.version, bytes(row.content))
    if stored is None:
        cherrypy.response.status = 503
        cherrypy.response.headers["Retry-After"] = "5"
        return b""  # no body: the global response header tool would label any text as XML
    version, content = stored

    cherrypy.response.headers["Last-Modified"] = format_datetime(version, usegmt=True)
    etag = f'"{sha256(content).hexdigest()}"'
    cherrypy.response.headers["ETag"] = etag
    if none_match := cherrypy.request.headers.get("If-None-Match"):
        tags = [tag.strip() for tag in none_match.split(",")]
        normalized = {tag.removeprefix("W/") for tag in tags}
        if "*" in tags or etag in normalized:
            cherrypy.response.status = 304
            return b""
    elif since := cherrypy.request.headers.get("If-Modified-Since"):
        try:
            if parsedate_to_datetime(since) >= version:
                cherrypy.response.status = 304
                return b""
        except (TypeError, ValueError):
            pass  # not a date we understand: answer with the document
    return content
