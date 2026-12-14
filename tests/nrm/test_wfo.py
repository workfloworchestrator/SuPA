"""Unit tests for the WFO NRM backend topology/auth path.

These tests cover the outbound HTTP helpers that the topology refresh depends on
(``_retrieve_access_token``, ``_get_json``, ``_get_stp_subscriptions``, ``_is_healthy`` and
``_get_topology``).  All network access is mocked at the module-level ``requests``
``post``/``get`` functions so no real HTTP traffic is made.
"""

import re
from datetime import datetime
from itertools import chain, repeat
from typing import Any, Callable, Dict, Generator, List, Optional, Sequence, Set, Type
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
import structlog
from pydantic import ValidationError
from requests.exceptions import ConnectTimeout, HTTPError, JSONDecodeError, ReadTimeout

from supa import settings as supa_settings
from supa.job.shared import NsiException
from supa.nrm.backend import STP
from supa.nrm.backends.wfo import NOTE_TIMEOUT, TOKEN_EXPIRY_MARGIN, Backend, BackendSettings
from supa.util.timestamp import current_timestamp


class ExampleBackend(Backend):
    """The subclass from the ``supa.nrm.backends.wfo`` module docstring.

    Kept here verbatim so the published example is exercised by CI and cannot rot.  It maps onto
    an orchestrator whose product uses ``source_stp``/``service_speed`` on the create form and
    ``stpName``/``capacity``/``labelGroup`` on the STP block.
    """

    # The product part of the topology query: SuPA asks for it on every STP subscription.
    STP_FIELDS = "... on ServiceTerminationPointSubscription { stp { stpId stpName capacity labelGroup } }"

    def _create_form(
        self, src_port_id: str, src_vlan: int, dst_port_id: str, dst_vlan: int, bandwidth: int
    ) -> List[Dict[str, Any]]:
        # One dict per form page the create workflow yields.
        return [
            {"product": self.backend_settings.product_id},
            {
                "circuit_description": "SuPA connection",
                "source_stp": src_port_id,
                "source_vlan": src_vlan,
                "destination_stp": dst_port_id,
                "destination_vlan": dst_vlan,
                "service_speed": bandwidth,
            },
            {},  # summary form
        ]

    def _stp_from_subscription(self, subscription: Dict[str, Any]) -> STP:
        # One entry of the query result: ``subscriptionId`` and the fields of ``STP_FIELDS``.
        stp = subscription["stp"]
        return STP(
            stp_id=stp["stpId"],
            port_id=subscription["subscriptionId"],
            vlans=stp["labelGroup"],
            description=stp["stpName"],
            bandwidth=stp["capacity"],
        )


def make_backend(backend_class: Type[Backend] = Backend, **overrides: Any) -> Backend:
    """Build a ``Backend`` without depending on ``wfo.env`` discovery."""
    settings = {
        "base_url": "http://nrm.test",
        "oauth2_active": True,
        "oidc_url": "http://oidc.test/token",
        "oidc_user": "user",
        "oidc_password": "password",  # noqa: S106
        **overrides,
    }
    backend = object.__new__(backend_class)
    backend.log = structlog.get_logger()
    backend.backend_settings = BackendSettings(**settings)
    return backend


def make_response(status_code: int = 200, json_data: Optional[Any] = None) -> MagicMock:
    """Build a mock ``requests.Response`` whose ``raise_for_status`` raises on 4xx/5xx, like the real one."""
    response = MagicMock(name=f"Response[{status_code}]")
    response.status_code = status_code
    response.json.return_value = {} if json_data is None else json_data
    if status_code >= 400:
        response.raise_for_status.side_effect = HTTPError(f"{status_code} Error", response=response)
    else:
        response.raise_for_status.return_value = None
    return response


def make_non_json_response(status_code: int) -> MagicMock:
    """Build a mock response whose body is not JSON, such as an HTML page from a proxy."""
    response = make_response(status_code)
    response.json.side_effect = JSONDecodeError("not JSON", "<html>", 0)
    return response


TOKEN_LIFETIME = 3600


def make_token_response(token: str, **extra: Any) -> MagicMock:
    """Build the response of the token endpoint; ``extra`` adds to or overrides ``expires_in``."""
    return make_response(200, {"access_token": token, "expires_in": TOKEN_LIFETIME, **extra})


class FakeClock:
    """Clock whose ``sleep`` advances ``monotonic``, so a wait that runs into its deadline takes no real time."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def monotonic(self) -> float:
        """Return the fake time."""
        return self.now

    time = monotonic  # ``_request_json`` times its requests with ``time.time()``

    def sleep(self, seconds: float) -> None:
        """Advance the fake time."""
        self.now += seconds


@pytest.fixture(autouse=True)
def clock() -> Generator[FakeClock, None, None]:
    """Replace the ``time`` module of the wfo module with a ``FakeClock``, so no test waits for real."""
    fake = FakeClock()
    with patch("supa.nrm.backends.wfo.time", fake):
        yield fake


@pytest.mark.parametrize(
    ("oauth2_active", "expected_token"),
    [
        pytest.param(False, "", id="oauth2-inactive-returns-empty"),
        pytest.param(True, "the-token", id="success-returns-token"),
    ],
)
def test_retrieve_access_token_returns_token(oauth2_active: bool, expected_token: str) -> None:
    """``_retrieve_access_token`` returns the bearer token, or an empty string when OAuth2 is off."""
    backend = make_backend(oauth2_active=oauth2_active)
    with patch(
        "supa.nrm.backends.wfo.post", return_value=make_response(200, {"access_token": "the-token"})
    ) as mock_post:
        assert backend._retrieve_access_token() == expected_token
        if oauth2_active:
            mock_post.assert_called_once()
        else:
            mock_post.assert_not_called()


@pytest.mark.parametrize(
    "post_mock",
    [
        # A raw ReadTimeout would escape and be rendered as a CherryPy traceback.
        pytest.param({"side_effect": ReadTimeout("read timed out")}, id="timeout"),
        # An empty token would only surface later as a 401 from the orchestrator.
        pytest.param({"return_value": make_response(401)}, id="unauthorized"),
        # A KeyError here would escape the poll retry of a running workflow.
        pytest.param({"return_value": make_response(200, {"error": "invalid_client"})}, id="no-access-token"),
        pytest.param({"return_value": make_response(200, {"access_token": None})}, id="null-access-token"),
        pytest.param({"return_value": make_response(200, {"access_token": ""})}, id="empty-access-token"),
    ],
)
def test_retrieve_access_token_failure_raises_nsi_exception(post_mock: Dict[str, Any]) -> None:
    """A token-endpoint failure raises ``NsiException``."""
    backend = make_backend()
    with patch("supa.nrm.backends.wfo.post", **post_mock):
        with pytest.raises(NsiException):
            backend._retrieve_access_token()


@pytest.mark.parametrize(
    ("token_response", "elapsed", "token_requests"),
    [
        pytest.param(make_token_response("t"), TOKEN_LIFETIME - TOKEN_EXPIRY_MARGIN - 1, 1, id="reused-to-the-margin"),
        pytest.param(make_token_response("t"), TOKEN_LIFETIME - TOKEN_EXPIRY_MARGIN, 2, id="replaced-at-the-margin"),
        pytest.param(make_token_response("t", expires_in=TOKEN_EXPIRY_MARGIN), 0, 2, id="lifetime-within-margin"),
        pytest.param(make_token_response("t", expires_in=str(TOKEN_LIFETIME)), 0, 2, id="string-lifetime-not-cached"),
        pytest.param(make_response(200, {"access_token": "t"}), 0, 2, id="no-lifetime-not-cached"),
    ],
)
def test_retrieve_access_token_is_cached_until_the_margin(
    token_response: MagicMock, elapsed: float, token_requests: int, clock: FakeClock
) -> None:
    """A token is requested again once ``TOKEN_EXPIRY_MARGIN`` seconds before its expiry, or at once if it has none."""
    backend = make_backend()
    with patch("supa.nrm.backends.wfo.post", return_value=token_response) as mock_post:
        backend._retrieve_access_token()
        clock.now += elapsed
        assert backend._retrieve_access_token() == "t"
    assert mock_post.call_count == token_requests


def test_failed_token_request_is_not_cached() -> None:
    """A failure leaves no token behind, so the next call asks the token endpoint again."""
    backend = make_backend()
    with patch("supa.nrm.backends.wfo.post", side_effect=[ReadTimeout("read timed out"), make_token_response("t")]):
        with pytest.raises(NsiException):
            backend._retrieve_access_token()
        assert backend._retrieve_access_token() == "t"


def test_send_authorised_replaces_a_rejected_cached_token_and_retries() -> None:
    """A 401 for the cached token drops it; the request is sent again with a new one, which is then kept."""
    backend = make_backend()
    method = MagicMock(side_effect=[make_response(401), make_response(200, {"ok": True})])
    with patch(
        "supa.nrm.backends.wfo.post", side_effect=[make_token_response("old"), make_token_response("new")]
    ) as mock_post:
        backend._retrieve_access_token()
        response = backend._send_authorised(method, url="http://nrm.test/api/thing")
        assert backend._retrieve_access_token() == "new"
    assert response.status_code == 200
    assert [call.kwargs["headers"] for call in method.call_args_list] == [
        {"Authorization": "bearer old"},
        {"Authorization": "bearer new"},
    ]
    assert mock_post.call_count == 2


@pytest.mark.parametrize(
    ("oauth2_active", "warm_cache", "attempts"),
    [
        pytest.param(True, True, 2, id="cached-token-retried-once"),
        pytest.param(True, False, 1, id="fresh-token-not-retried"),
        pytest.param(False, False, 1, id="no-token-no-retry"),
    ],
)
def test_authorised_request_retries_a_401_at_most_once(oauth2_active: bool, warm_cache: bool, attempts: int) -> None:
    """A 401 comes back as an ``NsiException``, after one retry if the token was cached and so may be stale."""
    backend = make_backend(oauth2_active=oauth2_active)
    with (
        patch("supa.nrm.backends.wfo.post", return_value=make_token_response("t")),
        patch("supa.nrm.backends.wfo.get", return_value=make_response(401)) as mock_get,
    ):
        if warm_cache:
            backend._retrieve_access_token()
        with pytest.raises(NsiException):
            backend._get_json("http://nrm.test/api/thing")
    assert mock_get.call_count == attempts


def test_send_authorised_failed_token_renewal_raises() -> None:
    """If the new token cannot be fetched, the failure is raised and the request is not sent again."""
    backend = make_backend()
    method = MagicMock(return_value=make_response(401))
    with patch("supa.nrm.backends.wfo.post", side_effect=[make_token_response("old"), ReadTimeout("read timed out")]):
        backend._retrieve_access_token()
        with pytest.raises(NsiException):
            backend._send_authorised(method, url="http://nrm.test/api/thing")
    method.assert_called_once()


def test_send_authorised_uses_the_token_another_thread_already_renewed(clock: FakeClock) -> None:
    """If another thread replaced the rejected token meanwhile, the retry uses that one and fetches none."""
    backend = make_backend()
    sent: List[Dict[str, str]] = []

    def reject_while_another_thread_renews(headers: Dict[str, str], **kwargs: Any) -> MagicMock:
        sent.append(headers)
        if len(sent) == 1:
            backend._access_token = ("sibling", clock.now + TOKEN_LIFETIME)
            return make_response(401)
        return make_response(200)

    with patch("supa.nrm.backends.wfo.post", return_value=make_token_response("old")) as mock_post:
        backend._retrieve_access_token()
        backend._send_authorised(reject_while_another_thread_renews, "http://nrm.test/api/thing")
    assert sent == [{"Authorization": "bearer old"}, {"Authorization": "bearer sibling"}]
    mock_post.assert_called_once()


def test_post_json_resends_the_body_with_a_new_token() -> None:
    """A 401 for the cached token also resends a POST, body included."""
    backend = make_backend()
    answers = [
        make_token_response("old"),
        make_response(401),
        make_token_response("new"),
        make_response(200, {"id": 1}),
    ]
    with patch("supa.nrm.backends.wfo.post", side_effect=answers) as mock_post:
        backend._retrieve_access_token()
        assert backend._post_json("http://nrm.test/api/thing", {"a": 1}) == {"id": 1}
    # The calls are: token, request, token, request.
    assert [(call.kwargs["headers"], call.kwargs["json"]) for call in mock_post.call_args_list[1::2]] == [
        ({"Authorization": "bearer old"}, {"a": 1}),
        ({"Authorization": "bearer new"}, {"a": 1}),
    ]


def test_wait_for_completion_requests_one_token_for_all_polls() -> None:
    """The polls of one wait share a token, instead of asking for one on every poll."""
    backend = make_backend()
    polls = [process_info("running"), process_info("running"), process_info("completed")]
    with (
        patch("supa.nrm.backends.wfo.post", return_value=make_token_response("t")) as mock_post,
        patch("supa.nrm.backends.wfo.get", side_effect=polls),
    ):
        backend._wait_for_completion("process-1")
    mock_post.assert_called_once()


def test_get_json_success_returns_body() -> None:
    """``_get_json`` returns the JSON body of an authorised GET."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.get", return_value=make_response(200, {"ok": True})) as mock_get:
        assert backend._get_json("http://nrm.test/api/thing") == {"ok": True}
        mock_get.assert_called_once()


def test_get_json_request_exception_raises_nsi_exception() -> None:
    """``_get_json`` converts a ``requests`` transport error into an ``NsiException``."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.get", side_effect=ReadTimeout("boom")):
        with pytest.raises(NsiException):
            backend._get_json("http://nrm.test/api/thing")


@pytest.mark.parametrize(
    ("post_mock", "reason"),
    [
        pytest.param(
            {"return_value": make_response(400, {"detail": "Vlan(s) 2389 not valid nsi vlan range"})},
            "Vlan(s) 2389 not valid nsi vlan range",
            id="orchestrator-detail",
        ),
        pytest.param({"return_value": make_response(500, ["no detail"])}, "500 Error", id="body-without-detail"),
        pytest.param({"return_value": make_non_json_response(502)}, "502 Error", id="non-json-error-body"),
        pytest.param(
            {"return_value": make_non_json_response(200)}, "not JSON: line 1 column 1 (char 0)", id="non-json-2xx-body"
        ),
        pytest.param({"side_effect": ReadTimeout("read timed out")}, "read timed out", id="transport-error"),
    ],
)
def test_post_json_failure_raises_nsi_exception_with_reason(post_mock: Dict[str, Any], reason: str) -> None:
    """``_post_json`` raises ``NsiException``, with the orchestrator's ``detail`` as reason when it has one."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", **post_mock):
        with pytest.raises(NsiException) as exc_info:
            backend._post_json("http://nrm.test/api/processes/create", [])
    assert exc_info.value.extra_info == reason


def subscriptions_page(subscriptions: List[Dict[str, Any]], has_next_page: bool = False) -> MagicMock:
    """Build a GraphQL ``subscriptions`` response holding one page of subscriptions."""
    return make_response(
        200, {"data": {"subscriptions": {"page": subscriptions, "pageInfo": {"hasNextPage": has_next_page}}}}
    )


def graphql_status(status: Optional[str]) -> MagicMock:
    """Build the GraphQL answer for the status of a subscription; ``None`` is a subscription that is not known."""
    return make_response(200, {"data": {"subscription": None if status is None else {"status": status}}})


def test_get_stp_subscriptions_filters_on_configured_tags() -> None:
    """``_get_stp_subscriptions`` queries GraphQL for active subscriptions with ``stp_tags``."""
    backend = make_backend(oauth2_active=False, stp_tags="MYSTP|MYSTPNL")
    with patch(
        "supa.nrm.backends.wfo.post", return_value=subscriptions_page([{"subscriptionId": "sub-1"}])
    ) as mock_post:
        assert backend._get_stp_subscriptions() == [{"subscriptionId": "sub-1"}]
    assert mock_post.call_args.kwargs["url"] == "http://nrm.test/api/graphql"
    assert mock_post.call_args.kwargs["json"]["variables"]["filterBy"] == [
        {"field": "tag", "value": "MYSTP|MYSTPNL"},
        {"field": "status", "value": "active"},
    ]


def test_get_stp_subscriptions_follows_pages() -> None:
    """``_get_stp_subscriptions`` keeps fetching while ``hasNextPage``, offset by what it has."""
    backend = make_backend(oauth2_active=False)
    sub_1, sub_2, sub_3 = ({"subscriptionId": f"sub-{n}"} for n in (1, 2, 3))
    pages = [subscriptions_page([sub_1, sub_2], has_next_page=True), subscriptions_page([sub_3])]
    with patch("supa.nrm.backends.wfo.post", side_effect=pages) as mock_post:
        assert backend._get_stp_subscriptions() == [sub_1, sub_2, sub_3]
    assert [call.kwargs["json"]["variables"]["after"] for call in mock_post.call_args_list] == [0, 2]


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda backend: backend._graphql("query { version }", {}), id="graphql"),
        pytest.param(lambda backend: backend._get_topology(), id="topology"),
    ],
)
@pytest.mark.parametrize(
    "post_mock",
    [
        pytest.param({"side_effect": ReadTimeout("boom")}, id="transport-error"),
        pytest.param({"return_value": make_response(500)}, id="http-error"),
        pytest.param(
            {"return_value": make_response(200, {"data": None, "errors": [{"message": "Invalid filter arguments"}]})},
            id="graphql-error",
        ),
    ],
)
def test_graphql_failure_raises_nsi_exception(call: Callable[[Backend], Any], post_mock: Dict[str, Any]) -> None:
    """A query raises ``NsiException`` on a transport error, an HTTP error or a GraphQL ``errors`` entry."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", **post_mock):
        with pytest.raises(NsiException):
            call(backend)


@pytest.mark.parametrize(
    ("send", "wait"),
    [
        pytest.param(
            lambda backend: backend._graphql("query { version }", {}), 5.0, id="graphql-query-waits-read-timeout"
        ),
        pytest.param(
            lambda backend: backend._post_json("http://nrm.test/api/thing", []),
            50.0,
            id="other-post-waits-write-timeout",
        ),
    ],
)
def test_post_waits_for_the_timeout_that_fits_it(send: Callable[[Backend], Any], wait: float) -> None:
    """A query is a read: raising ``write_timeout`` for the start of a workflow must not slow it down."""
    backend = make_backend(oauth2_active=False, connect_timeout=2.0, read_timeout=5.0, write_timeout=50.0)
    with patch("supa.nrm.backends.wfo.post", return_value=make_response(200, {"data": {}})) as mock_post:
        send(backend)
    assert mock_post.call_args.kwargs["timeout"] == (2.0, wait)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        pytest.param("ACTIVE", True, id="active"),
        pytest.param("PROVISIONING", True, id="provisioning"),
        pytest.param("TERMINATED", False, id="terminated"),
    ],
)
def test_is_healthy_reflects_subscription_status(status: str, expected: bool) -> None:
    """``_is_healthy`` is ``False`` only for a terminated subscription."""
    backend = make_backend(oauth2_active=False)
    response = graphql_status(status)
    with patch("supa.nrm.backends.wfo.post", return_value=response) as mock_post:
        assert backend._is_healthy("sub-1") is expected
    assert mock_post.call_args.kwargs["json"]["variables"] == {"id": "sub-1"}


def test_is_healthy_unknown_subscription_raises_nsi_exception() -> None:
    """``_is_healthy`` raises ``NsiException`` when the orchestrator does not know the subscription."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", return_value=graphql_status(None)):
        with pytest.raises(NsiException):
            backend._is_healthy("sub-1")


def stp_subscription(
    stp_id: str = "stp-1", vlanrange: Optional[Sequence[Sequence[int]]] = ((100, 200),)
) -> Dict[str, Any]:
    """Build an STP subscription as the default ``STP_FIELDS`` return it; GraphQL gives the VLANs as ranges."""
    return {
        "subscriptionId": f"sub-{stp_id}",
        "settings": {
            "topology": "topology",
            "stpId": stp_id,
            "sap": {"port": {"ownerSubscriptionId": "port-1"}, "vlanrange": vlanrange},
            "stpDescription": "Test STP",
            "isAliasIn": None,
            "isAliasOut": None,
            "bandwidth": 1000,
            "exposeInTopology": True,
        },
    }


EXAMPLE_STP_SUBSCRIPTION = {
    "subscriptionId": "port-1",
    "stp": {"stpId": "stp-1", "stpName": "Test STP", "labelGroup": "100-200", "capacity": 1000},
}


STP_BACKENDS = [
    pytest.param(Backend, stp_subscription(), id="default-nsistp-product"),
    pytest.param(ExampleBackend, EXAMPLE_STP_SUBSCRIPTION, id="subclass-overriding-the-query-and-mapping"),
]
"""Each backend class with a subscription as its ``STP_FIELDS`` return it."""


def keys_of(value: Any) -> Set[str]:
    """Return every key of the dicts in ``value``, however deeply nested."""
    match value:
        case dict():
            return set(value).union(*map(keys_of, value.values()))
        case list() | tuple():
            return set().union(*map(keys_of, value))
    return set()


@pytest.mark.parametrize(("backend_class", "subscription"), STP_BACKENDS)
def test_stp_query_selects_every_field_the_subscription_has(
    backend_class: Type[Backend], subscription: Dict[str, Any]
) -> None:
    """The query selects every key of the subscription that the mapping reads, and its braces balance."""
    backend = make_backend(backend_class, oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", return_value=subscriptions_page([])) as mock_post:
        backend._get_stp_subscriptions()
    query = mock_post.call_args.kwargs["json"]["query"]
    assert "%" not in query
    assert query.count("{") == query.count("}")
    assert keys_of(subscription) - set(re.findall(r"\w+", query)) == set()


@pytest.mark.parametrize(("backend_class", "subscription"), STP_BACKENDS)
def test_get_topology_builds_stp_list(backend_class: Type[Backend], subscription: Dict[str, Any]) -> None:
    """``_get_topology`` asks for the fields of the class and maps the answer onto an ``STP``.

    Both the built-in product shape and a subclass that overrides ``STP_FIELDS`` and
    ``_stp_from_subscription`` must produce the same ``STP``.
    """
    backend = make_backend(backend_class, oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", return_value=subscriptions_page([subscription])) as mock_post:
        stps = backend._get_topology()
    assert backend_class.STP_FIELDS in mock_post.call_args.kwargs["json"]["query"]
    assert len(stps) == 1
    stp = stps[0]
    assert stp.stp_id == "stp-1"
    assert stp.port_id == "port-1"
    assert stp.vlans == "100-200"
    assert stp.description == "Test STP"
    assert stp.bandwidth == 1000
    assert stp.enabled is True


@pytest.mark.parametrize(
    ("vlanrange", "vlans"),
    [
        pytest.param([[100, 200]], "100-200", id="range"),
        pytest.param([[123, 123]], "123", id="single-vlan"),
        pytest.param([[4, 4], [10, 14]], "4,10-14", id="several-ranges"),
    ],
)
def test_get_topology_formats_the_vlan_ranges_as_a_string(vlanrange: List[List[int]], vlans: str) -> None:
    """GraphQL returns ``[[start, end], ...]``; an ``STP`` holds the string form that the REST API gave."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", return_value=subscriptions_page([stp_subscription(vlanrange=vlanrange)])):
        (stp,) = backend._get_topology()
    assert stp.vlans == vlans


@pytest.mark.parametrize(
    ("vlanrange", "reason"),
    [
        pytest.param([[1, 5000]], "out of range", id="out-of-range"),
        pytest.param([], "no VLANs", id="empty"),
        pytest.param(None, "no VLANs", id="null"),
    ],
)
def test_get_topology_leaves_out_an_stp_without_valid_vlans(vlanrange: Optional[List[List[int]]], reason: str) -> None:
    """One subscription with bad VLANs is logged and left out; it must not fail the refresh of the others."""
    backend = make_backend(oauth2_active=False)
    subscriptions = [stp_subscription("stp-1"), stp_subscription("stp-2", vlanrange), stp_subscription("stp-3")]
    with (
        structlog.testing.capture_logs() as logs,
        patch("supa.nrm.backends.wfo.post", return_value=subscriptions_page(subscriptions)),
    ):
        stps = backend._get_topology()
    assert [stp.stp_id for stp in stps] == ["stp-1", "stp-3"]
    (warning,) = [log for log in logs if log["log_level"] == "warning"]
    assert warning["subscription_id"] == "sub-stp-2"
    assert reason in warning["reason"]


def test_get_topology_costs_one_request_for_all_stps() -> None:
    """The STPs come from one GraphQL POST, not one more GET per STP."""
    backend = make_backend(oauth2_active=False)
    subscriptions = [stp_subscription(stp_id=f"stp-{n}") for n in range(5)]
    with (
        patch("supa.nrm.backends.wfo.post", return_value=subscriptions_page(subscriptions)) as mock_post,
        patch("supa.nrm.backends.wfo.get") as mock_get,
    ):
        stps = backend._get_topology()
    assert [stp.stp_id for stp in stps] == [f"stp-{n}" for n in range(5)]
    assert mock_post.call_count == 1
    mock_get.assert_not_called()


NO_ANSWER_TO_START = "no answer to the start of a workflow, the process may exist"


@pytest.mark.parametrize(
    ("warm_cache", "post_calls", "warnings"),
    [
        pytest.param(False, [make_token_response("t"), ReadTimeout("read timed out")], 1, id="no-answer"),
        pytest.param(False, [make_token_response("t"), ConnectTimeout("connect timed out")], 0, id="never-sent"),
        pytest.param(False, [make_token_response("t"), make_response(500)], 0, id="answered-with-an-error"),
        pytest.param(False, [ReadTimeout("read timed out")], 0, id="token-timed-out"),
        pytest.param(
            True,
            [make_token_response("t"), make_response(401), ReadTimeout("read timed out")],
            0,
            id="token-timed-out-after-a-401",
        ),
        pytest.param(
            True,
            [make_token_response("t"), make_response(401), make_token_response("u"), ReadTimeout("read timed out")],
            1,
            id="resent-start-timed-out",
        ),
    ],
)
def test_start_process_warns_only_when_a_sent_start_gets_no_answer(
    warm_cache: bool, post_calls: List[Any], warnings: int
) -> None:
    """Only a start POST that was sent and timed out may have created a process; a token timeout never says so."""
    backend = make_backend()
    with (
        structlog.testing.capture_logs() as logs,
        patch("supa.nrm.backends.wfo.post", side_effect=post_calls),
    ):
        if warm_cache:
            backend._retrieve_access_token()
        with pytest.raises(NsiException):
            backend._start_process("create_thing", [{"product": "p"}])
    assert len([log for log in logs if log["event"] == NO_ANSWER_TO_START]) == warnings


def test_start_process_warning_names_what_to_look_for() -> None:
    """The warning carries the workflow, the reporter that becomes ``created_by``, and when the POST went out."""
    backend = make_backend()
    before = current_timestamp()
    with (
        structlog.testing.capture_logs() as logs,
        patch("supa.nrm.backends.wfo.post", side_effect=[make_token_response("t"), ReadTimeout("read timed out")]),
        pytest.raises(NsiException),
    ):
        backend._start_process("create_thing", [])
    after = current_timestamp()
    (warning,) = [log for log in logs if log["event"] == NO_ANSWER_TO_START]
    assert (warning["workflow"], warning["reporter"]) == ("create_thing", supa_settings.nsa_host)
    assert before <= datetime.fromisoformat(warning["posted_at"]) <= after


def test_add_note_ends_with_global_reservation_id(connection_id: UUID) -> None:
    """The note posted to the orchestrator ends with the global reservation id of the connection.

    ``global_reservation_id`` lives on ``Reservation``, not on ``Connection``, so it is not among
    the arguments the backend is called with and has to be looked up in the database.
    """
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.post", return_value=make_response(200, {"id": "process-1"})) as mock_post:
        backend._add_note(connection_id, "sub-1")
    assert mock_post.call_args.kwargs["json"][1]["note"].endswith(
        f" - connection ID {connection_id} - global reservation ID global reservation id"
    )


def test_create_form_override_is_used_by_workflow_create() -> None:
    """``_workflow_create`` posts whatever ``_create_form`` returns, so a subclass can reshape it."""
    backend = make_backend(ExampleBackend, oauth2_active=False, create_workflow_name="create_thing")
    with patch("supa.nrm.backends.wfo.post", return_value=make_response(200, {"id": "process-1"})) as mock_post:
        backend._workflow_create("port-1", 100, "port-2", 200, 1000)
    assert mock_post.call_args.kwargs["url"].startswith("http://nrm.test/api/processes/create_thing?reporter=")
    assert mock_post.call_args.kwargs["json"][1] == {
        "circuit_description": "SuPA connection",
        "source_stp": "port-1",
        "source_vlan": 100,
        "destination_stp": "port-2",
        "destination_vlan": 200,
        "service_speed": 1000,
    }


def test_topology_delegates_to_get_topology() -> None:
    """The public ``topology()`` returns the list produced by ``_get_topology``."""
    backend = make_backend(oauth2_active=False)
    sentinel = [STP(stp_id="stp-1", port_id="port-1", vlans="100-200")]
    with patch.object(backend, "_get_topology", return_value=sentinel):
        assert backend.topology() == sentinel


def test_topology_token_timeout_raises_nsi_exception() -> None:
    """End-to-end: a token timeout during ``topology()`` surfaces as ``NsiException``.

    This is the realistic failure that reaches the healthcheck endpoint; surfacing it as an
    ``NsiException`` (rather than a raw ``ReadTimeout``) is what lets ``_check_topology()``
    return an HTTP 503 instead of leaking a CherryPy stack trace.  Red before the ``wfo.py``
    fix, green after.
    """
    backend = make_backend(oauth2_active=True)
    with patch("supa.nrm.backends.wfo.post", side_effect=ReadTimeout("read timed out")):
        with pytest.raises(NsiException):
            backend.topology()


def test_primitive_context_does_not_leak_into_later_calls() -> None:
    """Each primitive logs with its own context only, and leaves none behind on the shared backend."""
    backend = make_backend(oauth2_active=False)
    with (
        structlog.testing.capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs,
        patch.object(backend, "_get_topology", side_effect=lambda: backend.log.info("in topology") or []),
        patch.object(backend, "_is_healthy", side_effect=lambda circuit_id: backend.log.info("in health") or True),
    ):
        backend.health_check(UUID(int=1), 1000, "src", 1, "dst", 2, "sub-1")
        backend.topology()
        backend.log.info("after")

    assert [{k: v for k, v in log.items() if k != "log_level"} for log in logs] == [
        {
            "event": "in health",
            "primitive": "health_check",
            "subscription_id": "sub-1",
            "connection_id": str(UUID(int=1)),
        },
        {"event": "in topology", "primitive": "topology"},
        {"event": "after"},
    ]


def process_info(status: str, **extra: Any) -> MagicMock:
    """Build the response of a process poll."""
    return make_response(200, {"last_status": status, **extra})


@pytest.mark.parametrize("status", ["created", "running", "resumed", "awaiting_callback", "some_future_status"])
def test_wait_for_completion_keeps_polling_while_in_flight(status: str) -> None:
    """A status that is not final, known or not, is polled on instead of failing the wait."""
    backend = make_backend(oauth2_active=False)
    polls = [process_info(status), process_info(status), process_info("completed")]
    with patch("supa.nrm.backends.wfo.get", side_effect=polls) as mock_get:
        assert backend._wait_for_completion("process-1")["last_status"] == "completed"
    assert mock_get.call_count == 3


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        pytest.param({"last_status": "failed", "failed_reason": "vlan in use"}, "vlan in use", id="failed-with-reason"),
        pytest.param(
            {"last_status": "failed", "failed_reason": None}, "workflow process failed", id="failed-without-reason"
        ),
        *(
            pytest.param({"last_status": status}, f"workflow process {status}", id=status)
            for status in ("aborted", "api_unavailable", "inconsistent_data", "suspended", "waiting")
        ),
    ],
)
def test_wait_for_completion_raises_once_process_ended(body: Dict[str, Any], reason: str) -> None:
    """A process that failed, or waits for an operator, ends the wait at the first poll."""
    backend = make_backend(oauth2_active=False)
    with patch("supa.nrm.backends.wfo.get", return_value=make_response(200, body)) as mock_get:
        with pytest.raises(NsiException) as exc_info:
            backend._wait_for_completion("process-1")
    assert exc_info.value.extra_info == reason
    assert mock_get.call_count == 1


@pytest.mark.parametrize("status", ["running", "awaiting_callback", "some_future_status"])
def test_wait_for_completion_times_out_and_names_the_status(status: str, clock: FakeClock) -> None:
    """A process still in flight at the deadline raises, with the status as reason, on the deadline itself."""
    backend = make_backend(oauth2_active=False, process_timeout=60)
    with patch("supa.nrm.backends.wfo.get", return_value=process_info(status)):
        with pytest.raises(NsiException) as exc_info:
            backend._wait_for_completion("process-1")
    assert exc_info.value.extra_info == f"workflow process still {status} after 60 s"
    assert clock.now == 60


@pytest.mark.parametrize(
    "failed_poll",
    [
        pytest.param(make_response(401, {"detail": "Unauthorized"}), id="unauthorized"),
        pytest.param(make_response(502), id="bad-gateway"),
        pytest.param(ReadTimeout("timed out"), id="read-timeout"),
        pytest.param(make_response(200, {}), id="body-without-last-status"),
    ],
)
def test_wait_for_completion_retries_a_failed_poll(failed_poll: MagicMock | Exception) -> None:
    """The process runs on in the orchestrator, so a failed poll is retried, not fatal."""
    backend = make_backend(oauth2_active=False)
    polls = [failed_poll, failed_poll, process_info("completed")]
    with patch("supa.nrm.backends.wfo.get", side_effect=polls):
        assert backend._wait_for_completion("process-1")["last_status"] == "completed"


@pytest.mark.parametrize(
    ("process_timeout", "polls"),
    [
        pytest.param(2, 2, id="deadline-before-first-retry"),
        pytest.param(5, 3, id="deadline-in-the-second-delay"),
        pytest.param(20, 4, id="deadline-in-the-third-delay"),
    ],
)
def test_wait_for_completion_gives_up_at_the_deadline(process_timeout: float, polls: int, clock: FakeClock) -> None:
    """A poll that keeps failing is retried with the last poll on the deadline, then the wait raises."""
    backend = make_backend(oauth2_active=False, process_timeout=process_timeout)
    with patch("supa.nrm.backends.wfo.get", return_value=make_response(401)) as mock_get:
        with pytest.raises(NsiException) as exc_info:
            backend._wait_for_completion("process-1")
    assert exc_info.value.extra_info == f"workflow process unreachable after {process_timeout:g} s"
    assert mock_get.call_count == polls
    assert clock.now == process_timeout


def test_wait_for_completion_backs_off_up_to_the_cap(clock: FakeClock) -> None:
    """The delay after a failed poll doubles from 3 s up to a cap of 30 s, after the 1 s before the first poll."""
    backend = make_backend(oauth2_active=False)
    polls = [make_response(502)] * 7 + [process_info("completed")]
    with patch("supa.nrm.backends.wfo.get", side_effect=polls):
        backend._wait_for_completion("process-1")
    assert clock.now == 1 + 3 + 6 + 12 + 24 + 30 + 30 + 30


def test_wait_for_completion_resets_the_backoff_after_a_poll_succeeds(clock: FakeClock) -> None:
    """A poll that gets through resets the delay, so the next failure starts again at 3 s instead of 6 s."""
    backend = make_backend(oauth2_active=False)
    polls = [make_response(502), process_info("running"), make_response(502), process_info("completed")]
    with patch("supa.nrm.backends.wfo.get", side_effect=polls):
        backend._wait_for_completion("process-1")
    assert clock.now == 1 + 3 + 3 + 3


@pytest.mark.parametrize("process_timeout", [0, -1])
def test_process_timeout_must_be_positive(process_timeout: float) -> None:
    """A zero timeout would fail every activation while its workflow keeps running."""
    with pytest.raises(ValidationError):
        BackendSettings(process_timeout=process_timeout)


NOTE_STARTED = make_response(200, {"id": "note"})


@pytest.mark.parametrize(
    ("note_post", "note_response"),
    [
        pytest.param(NOTE_STARTED, process_info("completed"), id="note-completed"),
        pytest.param(ReadTimeout("timed out"), None, id="note-post-times-out"),
        pytest.param(make_response(401), None, id="note-post-unauthorized"),
        pytest.param(make_response(200, {}), None, id="note-response-without-id"),
        pytest.param(NOTE_STARTED, make_response(401), id="note-poll-unauthorized"),
        pytest.param(NOTE_STARTED, process_info("failed", failed_reason="boom"), id="note-workflow-failed"),
        pytest.param(NOTE_STARTED, process_info("running"), id="note-stays-running"),
    ],
)
def test_activate_returns_circuit_once_create_completed(
    note_post: MagicMock | Exception, note_response: Optional[MagicMock], clock: FakeClock
) -> None:
    """Once the create workflow completed, no later request may fail activation and orphan the circuit.

    The create process is polled once. Every poll of the note process gets ``note_response``, so a failing note
    poll keeps retrying until its deadline instead of ending on an exhausted mock, and the note holds back the
    circuit for ``NOTE_TIMEOUT`` at most, requests taking no time on the fake clock.
    """
    backend = make_backend(oauth2_active=False)
    completed_create = process_info("completed", current_state={"subscription": {"subscription_id": "sub-1"}})
    with (
        patch("supa.nrm.backends.wfo.get", side_effect=chain([completed_create], repeat(note_response))),
        patch("supa.nrm.backends.wfo.post", side_effect=[note_post]),
        patch.object(backend, "_workflow_create", return_value={"id": "create"}),
        patch.object(backend, "_get_global_reservation_id", return_value="global reservation id"),
    ):
        assert backend.activate(UUID(int=1), 1000, "port-1", 100, "port-2", 100, "") == "sub-1"
    assert clock.now <= NOTE_TIMEOUT + 1  # the 1 s pause before the create poll comes first


def test_activate_create_workflow_failure_raises_nsi_exception() -> None:
    """A failed create workflow still fails activation: there is no circuit to keep."""
    backend = make_backend(oauth2_active=False)
    failed = process_info("failed", failed_reason="vlan in use")
    with (
        patch("supa.nrm.backends.wfo.get", return_value=failed),
        patch.object(backend, "_workflow_create", return_value={"id": "create"}),
        patch.object(backend, "_add_note") as mock_add_note,
    ):
        with pytest.raises(NsiException):
            backend.activate(UUID(int=1), 1000, "port-1", 100, "port-2", 100, "")
    mock_add_note.assert_not_called()


def test_activate_survives_failed_poll_while_create_is_in_flight() -> None:
    """A failed poll while the create runs must not fail activation and orphan the circuit."""
    backend = make_backend(oauth2_active=False)
    polls = [
        make_response(401),
        process_info("running"),
        process_info("completed", current_state={"subscription": {"subscription_id": "sub-1"}}),
        process_info("completed"),  # the modify_note process
    ]
    with (
        patch("supa.nrm.backends.wfo.get", side_effect=polls),
        patch("supa.nrm.backends.wfo.post", side_effect=[NOTE_STARTED]),
        patch.object(backend, "_workflow_create", return_value={"id": "create"}),
        patch.object(backend, "_get_global_reservation_id", return_value="global reservation id"),
    ):
        assert backend.activate(UUID(int=1), 1000, "port-1", 100, "port-2", 100, "") == "sub-1"


@pytest.mark.parametrize(
    ("info", "subscription_id"),
    [
        pytest.param({"current_state": {"subscription": {"subscription_id": "sub-1"}}}, "sub-1", id="nested"),
        pytest.param({"current_state": {"subscription_id": "sub-1"}}, "sub-1", id="bare"),
        pytest.param(
            {"current_state": {"subscription": {"subscription_id": "nested"}, "subscription_id": "bare"}},
            "nested",
            id="nested-before-bare",
        ),
        pytest.param(
            {"current_state": {"subscription": {}, "subscription_id": "sub-1"}}, "sub-1", id="nested-without-id-is-bare"
        ),
        pytest.param(
            {"current_state": None, "subscriptions": [{"subscription_id": "sub-1"}]}, "sub-1", id="one-related-no-state"
        ),
        pytest.param(
            {"current_state": {"workflow": "create"}, "subscriptions": [{"subscription_id": "sub-1"}]},
            "sub-1",
            id="one-related-state-without-subscription",
        ),
        pytest.param(
            {"current_state": None, "subscriptions": [{"subscription_id": "a"}, {"subscription_id": "b"}]},
            None,
            id="two-related-is-ambiguous",
        ),
        pytest.param({"current_state": None, "subscriptions": []}, None, id="none-related"),
        pytest.param({"current_state": None}, None, id="no-state-no-relations"),
        pytest.param({}, None, id="empty-info"),
        pytest.param({"current_state": {"subscription": "sub-1"}}, None, id="subscription-is-not-a-dict"),
        pytest.param({"current_state": {"subscription": {"subscription_id": ""}}}, None, id="empty-id"),
        pytest.param({"current_state": {"subscription": {"subscription_id": None}}}, None, id="null-id"),
    ],
)
def test_subscription_id_from_a_completed_create(info: Dict[str, Any], subscription_id: Optional[str]) -> None:
    """The subscription comes from the state, nested or bare, or from the one subscription the process relates to."""
    assert Backend._subscription_id_from(info) == subscription_id


def test_activate_logs_a_completed_create_that_names_no_subscription() -> None:
    """The circuit exists but SuPA cannot name it: fail, and log the process so that it can be found."""
    backend = make_backend(oauth2_active=False)
    with (
        structlog.testing.capture_logs() as logs,
        patch("supa.nrm.backends.wfo.get", return_value=process_info("completed", current_state=None)),
        patch.object(backend, "_workflow_create", return_value={"id": "create"}),
        patch.object(backend, "_add_note") as mock_add_note,
    ):
        with pytest.raises(NsiException) as exc_info:
            backend.activate(UUID(int=1), 1000, "port-1", 100, "port-2", 100, "")
    assert exc_info.value.extra_info == "workflow completed without a subscription id"
    mock_add_note.assert_not_called()
    assert [log["process_id"] for log in logs if log["log_level"] == "warning"] == ["create"]


TERMINATE_STARTED = make_response(200, {"id": "terminate"})


def deactivate() -> Optional[str]:
    """Run ``deactivate`` of connection 1 on circuit ``sub-1``, on a backend that has a terminate workflow."""
    backend = make_backend(oauth2_active=False, terminate_workflow_name="terminate")
    circuit_id: Optional[str] = backend.deactivate(UUID(int=1), 1000, "port-1", 100, "port-2", 100, "sub-1")
    return circuit_id


def test_deactivate_of_a_terminated_subscription_succeeds_without_a_workflow() -> None:
    """The orchestrator refuses to terminate a terminated subscription, so a repeated deactivate must not try."""
    with (
        patch("supa.nrm.backends.wfo.post", return_value=graphql_status("TERMINATED")) as mock_post,
        patch("supa.nrm.backends.wfo.get") as mock_get,
    ):
        assert deactivate() is None
    assert [call.kwargs["url"] for call in mock_post.call_args_list] == ["http://nrm.test/api/graphql"]
    assert mock_post.call_args.kwargs["json"]["variables"] == {"id": "sub-1"}
    mock_get.assert_not_called()


@pytest.mark.parametrize(
    "status_answer",
    [
        pytest.param(graphql_status("ACTIVE"), id="active"),
        pytest.param(graphql_status("PROVISIONING"), id="provisioning"),
        pytest.param(graphql_status(None), id="unknown-subscription"),
        pytest.param(make_response(200, {"data": {"subscription": {"status": None}}}), id="status-is-null"),
        pytest.param(make_response(200, {"data": None}), id="no-data"),
        pytest.param(make_response(200, {"data": None, "errors": [{"message": "boom"}]}), id="graphql-error"),
        pytest.param(make_response(500), id="http-error"),
        pytest.param(ReadTimeout("read timed out"), id="timeout"),
    ],
)
def test_deactivate_terminates_unless_the_subscription_is_known_to_be_terminated(
    status_answer: MagicMock | Exception,
) -> None:
    """A status that is not ``terminated``, or cannot be read, does not stop the terminate workflow."""
    with (
        patch("supa.nrm.backends.wfo.post", side_effect=[status_answer, TERMINATE_STARTED]) as mock_post,
        patch("supa.nrm.backends.wfo.get", return_value=process_info("completed")) as mock_get,
    ):
        assert deactivate() is None
    urls = [call.kwargs["url"] for call in mock_post.call_args_list]
    assert urls[0] == "http://nrm.test/api/graphql"
    assert urls[1].startswith("http://nrm.test/api/processes/terminate?")
    mock_get.assert_called_once()


@pytest.mark.parametrize(
    ("status_answer", "traceback"),
    [
        pytest.param(ReadTimeout("read timed out"), False, id="failed-request-is-logged-by-its-helper"),
        pytest.param(make_response(200, {"data": None}), True, id="unexpected-error-keeps-its-traceback"),
    ],
)
def test_deactivate_logs_a_status_it_cannot_read(status_answer: MagicMock | Exception, traceback: bool) -> None:
    """A request that failed is logged once with its reason; any other failure of the read keeps its traceback."""
    with (
        structlog.testing.capture_logs() as logs,
        patch("supa.nrm.backends.wfo.post", side_effect=[status_answer, TERMINATE_STARTED]),
        patch("supa.nrm.backends.wfo.get", return_value=process_info("completed")),
    ):
        deactivate()
    unreadable = [log for log in logs if log["event"] == "cannot read the subscription status, terminating anyway"]
    assert [log["exc_info"] for log in unreadable] == [traceback]


@pytest.mark.parametrize(
    ("start_answer", "poll_answer", "reason"),
    [
        pytest.param(
            make_response(400, {"detail": "workflow not valid for this subscription"}),
            None,
            "workflow not valid for this subscription",
            id="start-refused",
        ),
        pytest.param(
            TERMINATE_STARTED, process_info("failed", failed_reason="port in use"), "port in use", id="workflow-failed"
        ),
    ],
)
def test_deactivate_still_fails_when_the_terminate_workflow_does(
    start_answer: MagicMock, poll_answer: Optional[MagicMock], reason: str
) -> None:
    """Skipping a terminated subscription must not hide a terminate that is refused or fails."""
    with (
        patch("supa.nrm.backends.wfo.post", side_effect=[graphql_status("ACTIVE"), start_answer]),
        patch("supa.nrm.backends.wfo.get", return_value=poll_answer),
    ):
        with pytest.raises(NsiException) as exc_info:
            deactivate()
    assert exc_info.value.extra_info == reason
