"""Tests for ``POST /refresh`` in :mod:`supa.documents.refresh`."""

import http.client
import json
import threading
from typing import Generator
from unittest.mock import patch
from uuid import uuid4

import cherrypy
import pytest
from cherrypy.test import helper

from supa import settings
from supa.documents.refresh import APP_CONFIG, MAX_BODY_BYTES, RefreshEndpoint, start_refresh_server

JSON = [("Content-Type", "application/json")]


class RefreshEndpointTest(helper.CPWebCase):
    """The endpoint accepts a POST with optional ids, behind an optional bearer token."""

    helper.CPWebCase.interactive = False

    @staticmethod
    def setup_server() -> None:
        """Mount endpoint that needs to be tested."""
        cherrypy.tree.mount(RefreshEndpoint(), "/refresh", APP_CONFIG)

    @pytest.fixture(autouse=True)
    def refresh_request(self, monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
        """Replace the refresh request, and put the token setting back afterwards."""
        monkeypatch.setattr(settings, "refresh_token", settings.refresh_token)  # registers the undo
        with patch("supa.documents.refresh.request_refresh") as self.request_refresh:
            yield

    def post(self, body: bytes | str | None = None, headers: list[tuple[str, str]] | None = None) -> None:
        """POST to the endpoint."""
        # the test client sets Content-Length only when the caller supplies no Content-Type
        length = [("Content-Length", str(len(body or "")))]
        self.getPage("/refresh", method="POST", body=body, headers=[*(headers or []), *length])

    def test_post_with_ids_triggers_a_refresh(self) -> None:
        """A valid body is accepted with ``202`` and its fields, normalized, go to the log."""
        process_id, subscription_id = uuid4(), uuid4()
        body = json.dumps(
            {"process_id": str(process_id).upper(), "subscription_id": str(subscription_id), "topology": "surf"}
        )

        self.post(body, JSON)

        self.assertStatus(202)
        self.assertHeader("Content-Type", "application/json")
        self.request_refresh.assert_called_once_with(
            {"process_id": str(process_id), "subscription_id": str(subscription_id), "topology": "surf"}
        )

    def test_post_without_body_triggers_a_refresh(self) -> None:
        """All fields are optional."""
        self.post()

        self.assertStatus(202)
        self.request_refresh.assert_called_once_with({})

    def test_other_methods_are_refused(self) -> None:
        """Only POST is accepted."""
        for method in ("GET", "PUT", "DELETE"):
            with self.subTest(method=method):
                self.getPage("/refresh", method=method)
                self.assertStatus(405)
                self.assertHeader("Allow", "POST")
        self.request_refresh.assert_not_called()

    def test_bad_requests_are_refused(self) -> None:
        """Not a UUID, not JSON, not an object and an over-long topology all give ``400``, and trigger nothing."""
        for body in (
            json.dumps({"process_id": "not-a-uuid"}),
            json.dumps({"subscription_id": 12}),
            json.dumps({"topology": "x" * 256}),
            json.dumps({"topology": 7}),
            "not json",
            json.dumps(["process_id"]),
        ):
            with self.subTest(body=body[:40]):
                self.post(body, JSON)
                self.assertStatus(400)
        self.request_refresh.assert_not_called()

    def test_large_body_is_refused(self) -> None:
        """A body over the limit gives ``413``."""
        self.post("x" * (MAX_BODY_BYTES + 1), JSON)

        self.assertStatus(413)
        self.request_refresh.assert_not_called()

    def test_token_is_required_when_set(self) -> None:
        """With a ``refresh_token`` the request needs ``Authorization: Bearer <token>``."""
        settings.refresh_token = "s3cret"  # noqa: S105

        for headers in ([], [("Authorization", "Bearer wrong")], [("Authorization", "Basic czNjcmV0")]):
            with self.subTest(headers=headers):
                self.post(None, headers)
                self.assertStatus(401)
                self.assertHeader("WWW-Authenticate", "Bearer")
        self.request_refresh.assert_not_called()

        self.post(None, [("Authorization", "Bearer s3cret")])

        self.assertStatus(202)
        self.request_refresh.assert_called_once()


@pytest.fixture
def refresh_server(monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[str, int], None, None]:
    """Run the server that ``start_refresh_server`` builds, on a free port, and yield its address."""
    monkeypatch.setattr(settings, "refresh_server_host", "127.0.0.1")
    monkeypatch.setattr(settings, "refresh_server_port", 0)
    with patch("supa.documents.refresh.ServerAdapter") as adapter:
        start_refresh_server()
    server = adapter.call_args.args[1]
    server.prepare()
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    yield server.bind_addr
    server.stop()
    thread.join(timeout=5)


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        pytest.param("POST", "/refresh", b"{}", 202, id="empty-object"),
        pytest.param("POST", "/refresh", b"", 202, id="no-body"),
        pytest.param("POST", "/refresh", [b'{"topology": ', b'"surf"}'], 202, id="chunked-body"),
        pytest.param("POST", "/refresh", b"not json", 400, id="not-json"),
        pytest.param("POST", "/refresh", b"x" * (MAX_BODY_BYTES + 1), 413, id="body-too-large"),
        pytest.param("GET", "/refresh", None, 405, id="get-refused"),
        pytest.param("GET", "/topology", None, 404, id="no-topology-here"),
        pytest.param("GET", "/discovery", None, 404, id="no-discovery-here"),
    ],
)
def test_refresh_server_answers(
    refresh_server: tuple[str, int], method: str, path: str, body: bytes | list[bytes] | None, status: int
) -> None:
    """The real refresh server answers ``/refresh`` and nothing of the document server, and limits the body size."""
    host, port = refresh_server
    connection = http.client.HTTPConnection(host, port, timeout=5)

    with patch("supa.documents.refresh.request_refresh") as request_refresh:
        connection.request(
            method,
            path,
            iter(body) if isinstance(body, list) else body,
            headers={"Content-Type": "application/json"},
            encode_chunked=isinstance(body, list),
        )
        assert connection.getresponse().status == status
    connection.close()

    assert request_refresh.call_count == (status == 202)
