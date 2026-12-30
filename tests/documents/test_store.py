"""Tests for the versions of the stored documents and for serving them."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from hashlib import sha256
from typing import Callable
from unittest.mock import patch

import cherrypy
import pytest
from cherrypy.test import helper

from supa import settings
from supa.db.model import Document
from supa.db.session import db_session
from supa.documents.store import TOPOLOGY, choose_version, settings_problems, update_document
from supa.documents.topology import TopologyEndpoint

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)


@pytest.mark.parametrize(
    ("stored_version", "content_changed", "expected"),
    [
        pytest.param(None, False, (NOW, "initial"), id="nothing-stored"),
        pytest.param(NOW - timedelta(hours=1), False, None, id="unchanged-and-recent"),
        pytest.param(NOW - timedelta(hours=1), True, (NOW, "content"), id="changed"),
        pytest.param(NOW - timedelta(days=1), False, (NOW, "reissue"), id="unchanged-and-due-for-reissue"),
        pytest.param(NOW, True, (NOW + SECOND, "content"), id="changed-in-the-same-second"),
        pytest.param(
            NOW + timedelta(minutes=1), True, (NOW + timedelta(minutes=1) + SECOND, "content"), id="clock-back"
        ),
    ],
)
def test_choose_version(
    stored_version: datetime | None, content_changed: bool, expected: tuple[datetime, str] | None
) -> None:
    """The version follows the content, is reissued after a day and strictly increases."""
    assert choose_version(stored_version, content_changed, NOW) == expected


@pytest.mark.parametrize(
    ("changes", "expected_problems"),
    [
        pytest.param({}, 0, id="defaults"),
        pytest.param({"topology_refresh_interval": 0}, 1, id="interval-zero"),
        pytest.param({"document_reissue_interval": 0}, 1, id="reissue-zero"),
        pytest.param({"document_lifetime": 3600, "document_reissue_interval": 3600}, 1, id="expires-before-reissue"),
        pytest.param({"healthcheck_with_topology": True, "topology_refresh_max_age": 60}, 1, id="max-age-too-short"),
        pytest.param({"topology_refresh_max_age": 60}, 0, id="max-age-ignored-without-health-check"),
    ],
)
def test_settings_problems(topology_state: None, changes: dict[str, object], expected_problems: int) -> None:
    """Settings that would break the refresh job or let a document expire are reported."""
    for name, value in changes.items():
        setattr(settings, name, value)

    assert len(settings_problems()) == expected_problems


def build_with(marker: str) -> Callable[[datetime, datetime], bytes]:
    """Return a document builder whose content depends on ``marker`` and, apart from that, on version and expiry."""
    return lambda version, expires: f"{marker} {version.isoformat()} {expires.isoformat()}".encode()


def test_update_document_stores_and_keeps(topology_state: None) -> None:
    """The first call stores a version, an unchanged document keeps it, and expiry follows the version."""
    with db_session() as session:
        first = update_document(session, TOPOLOGY, "id", build_with("a"))
    with db_session() as session:
        second = update_document(session, TOPOLOGY, "id", build_with("a"))

    assert (first.reason, first.content_changed) == ("initial", True)
    assert (second.reason, second.content_changed) == (None, False)
    assert second.version == first.version
    assert first.expires == first.version + timedelta(seconds=settings.document_lifetime)
    with db_session() as session:
        row = session.get(Document, TOPOLOGY)
        assert row is not None
        assert row.content == f"a {first.version.isoformat()} {first.expires.isoformat()}".encode()


def test_update_document_versions_strictly_increase(topology_state: None) -> None:
    """Changes within one second still give strictly increasing versions."""
    versions = []
    for marker in "abc":
        with db_session() as session:
            versions.append(update_document(session, TOPOLOGY, "id", build_with(marker)).version)

    assert versions[0] < versions[1] < versions[2]


def test_update_document_reissues_after_the_interval(topology_state: None) -> None:
    """An unchanged document gets a new version, and a later expiry, once ``document_reissue_interval`` has passed."""
    settings.document_reissue_interval = 3600
    with db_session() as session:
        first = update_document(session, TOPOLOGY, "id", build_with("a"))

    with patch("supa.documents.store.current_timestamp", return_value=first.version + timedelta(seconds=3599)):
        with db_session() as session:
            early = update_document(session, TOPOLOGY, "id", build_with("a"))
    with patch("supa.documents.store.current_timestamp", return_value=first.version + timedelta(seconds=3600)):
        with db_session() as session:
            due = update_document(session, TOPOLOGY, "id", build_with("a"))

    assert early.reason is None
    assert due.reason == "reissue"
    assert due.content_changed is False
    assert due.version == first.version + timedelta(seconds=3600)
    assert due.expires > first.expires


class ServeDocumentTest(helper.CPWebCase):
    """Serve the stored document with ``Last-Modified``, ``ETag``, ``304`` and ``503``."""

    helper.CPWebCase.interactive = False
    version = datetime(2024, 5, 1, 13, 54, 22, tzinfo=timezone.utc)

    @staticmethod
    def setup_server() -> None:
        """Mount endpoint that needs to be tested."""
        cherrypy.tree.mount(TopologyEndpoint(), "/topology", {})

    @pytest.fixture(autouse=True)
    def stored_document(self, topology_state: None) -> None:
        """Store a document with a known version, after ``topology_state`` emptied the table."""
        with db_session() as session:
            session.add(
                Document(
                    type=TOPOLOGY,
                    content_hash="hash",
                    version=self.version,
                    expires=self.version + timedelta(days=7),
                    content=b"<document/>",
                )
            )

    def test_document_has_last_modified(self) -> None:
        """The document is served with its version as ``Last-Modified``."""
        self.getPage("/topology/")

        self.assertStatus("200 OK")
        self.assertBody("<document/>")
        self.assertHeader("Last-Modified", format_datetime(self.version, usegmt=True))

    def test_document_has_etag(self) -> None:
        """The document is served with an ETag derived from its content."""
        self.getPage("/topology/")

        self.assertStatus("200 OK")
        self.assertHeader("ETag", f'"{sha256(b"<document/>").hexdigest()}"')

    def test_matching_if_none_match_gets_304(self) -> None:
        """A matching ETag, weak ETag, or wildcard gets ``304`` and no body."""
        etag = f'"{sha256(b"<document/>").hexdigest()}"'
        for tag in (etag, f"W/{etag}", "*", f'"other", {etag}'):
            with self.subTest(tag=tag):
                self.getPage("/topology/", headers=[("If-None-Match", tag)])

                self.assertStatus(304)
                assert self.body == b""

    def test_non_matching_if_none_match_gets_the_document(self) -> None:
        """A different ETag still receives the document."""
        self.getPage("/topology/", headers=[("If-None-Match", '"other"')])

        self.assertStatus("200 OK")
        self.assertBody("<document/>")

    def test_client_with_a_current_copy_gets_304(self) -> None:
        """A client whose copy is as new as the stored version, or newer, gets ``304`` and no body."""
        for offset in (timedelta(0), timedelta(days=1)):
            with self.subTest(offset=offset):
                since = format_datetime(self.version + offset, usegmt=True)

                self.getPage("/topology/", headers=[("If-Modified-Since", since)])

                self.assertStatus(304)
                assert self.body == b""

    def test_client_with_an_older_copy_gets_the_document(self) -> None:
        """A client whose copy is older gets the document."""
        self.getPage("/topology/", headers=[("If-Modified-Since", format_datetime(self.version - SECOND, usegmt=True))])

        self.assertStatus("200 OK")
        self.assertBody("<document/>")

    def test_unparsable_date_gets_the_document(self) -> None:
        """A date that cannot be read is ignored."""
        self.getPage("/topology/", headers=[("If-Modified-Since", "yesterday-ish")])

        self.assertStatus("200 OK")

    def test_missing_document_gives_503(self) -> None:
        """Before the refresh job has stored the document, the answer is ``503`` with ``Retry-After``."""
        with db_session() as session:
            session.query(Document).delete()

        self.getPage("/topology/")

        self.assertStatus(503)
        self.assertHeader("Retry-After", "5")
        self.assertBody("")
