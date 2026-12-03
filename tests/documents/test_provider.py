"""Tests for the gRPC side of the DDS provider function: documents and subscriptions."""

from concurrent.futures import ThreadPoolExecutor
from typing import cast
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import grpc
import pytest

from supa import NOTIFY_EXECUTOR, settings
from supa.db.model import DdsSubscription, Document
from supa.db.session import db_session
from supa.documents.provider import DiscoveryProviderService, register_discovery_provider
from supa.grpc_nsi.discovery_pb2 import (
    DOCUMENT_EVENT_NEW,
    DOCUMENT_TYPE_NSA,
    DOCUMENT_TYPE_TOPOLOGY,
    DOCUMENT_TYPE_UNSPECIFIED,
    AddSubscriptionRequest,
    GetDocumentRequest,
    ListSubscriptionsRequest,
    SubscriptionIdRequest,
)
from supa.grpc_nsi.discovery_pb2_grpc import DiscoveryProviderStub
from supa.job.notify import INITIAL_NOTIFY_DELAY, NotifyDdsJob
from supa.util.timestamp import as_utc_timestamp, current_timestamp
from tests.shared.dds import add_subscription


class Aborted(Exception):
    """What the fake context raises, like the real one: ``abort`` ends the call."""

    def __init__(self, code: grpc.StatusCode) -> None:
        """Keep the status code that the call ended with."""
        self.code = code


def abort(code: grpc.StatusCode, details: str) -> None:
    """End the call like the real context does."""
    raise Aborted(code)


@pytest.fixture
def context() -> MagicMock:
    """Return a gRPC context whose ``abort`` raises :class:`Aborted`."""
    mock = MagicMock()
    mock.abort.side_effect = abort
    return mock


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        pytest.param(True, grpc.StatusCode.OK, id="enabled"),
        pytest.param(False, grpc.StatusCode.UNIMPLEMENTED, id="disabled"),
    ],
)
def test_service_is_served_only_when_enabled(enabled: bool, expected: grpc.StatusCode, dds_provider: None) -> None:
    """With ``dds_provider_enabled`` off the service is not registered, and gRPC answers ``UNIMPLEMENTED`` itself."""
    settings.dds_provider_enabled = enabled
    server = grpc.server(ThreadPoolExecutor(max_workers=1))
    port = server.add_insecure_port("127.0.0.1:0")
    register_discovery_provider(server)
    server.start()
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            try:
                DiscoveryProviderStub(channel).GetDocument(GetDocumentRequest(type=DOCUMENT_TYPE_NSA))
                actual = grpc.StatusCode.OK
            except grpc.RpcError as rpc_error:
                actual = cast(grpc.Call, rpc_error).code()
    finally:
        server.stop(None)

    assert actual == expected


@pytest.mark.parametrize(
    ("doc_type", "stored_type", "expected_id"),
    [
        pytest.param(DOCUMENT_TYPE_NSA, "nsa", settings.nsa_id, id="discovery"),
        pytest.param(DOCUMENT_TYPE_TOPOLOGY, "topology", settings.topology_id, id="topology"),
    ],
)
def test_get_document_returns_the_stored_document(
    doc_type: int, stored_type: str, expected_id: str, dds_provider: None, context: MagicMock
) -> None:
    """The document is what the refresh job stored, with the ids and times nsi-dds needs."""
    with db_session() as session:
        row = session.get(Document, stored_type)
        version, expires, content = row.version, row.expires, bytes(row.content)

    document = DiscoveryProviderService().GetDocument(GetDocumentRequest(type=doc_type), context)

    assert document.type == doc_type
    assert document.id == expected_id
    assert document.nsa == settings.nsa_id
    assert as_utc_timestamp(document.version) == version
    assert as_utc_timestamp(document.expires) == expires
    assert document.content == content


def test_get_document_before_the_refresh_job_stored_it_is_not_found(dds_provider: None, context: MagicMock) -> None:
    """No document is made up, and the NRM is not asked."""
    with db_session() as session:
        session.query(Document).delete()

    with pytest.raises(Aborted) as aborted:
        DiscoveryProviderService().GetDocument(GetDocumentRequest(type=DOCUMENT_TYPE_NSA), context)

    assert aborted.value.code == grpc.StatusCode.NOT_FOUND


def test_get_document_of_an_unspecified_type_is_invalid(dds_provider: None, context: MagicMock) -> None:
    """A type that is not NSA or TOPOLOGY names no document."""
    with pytest.raises(Aborted) as aborted:
        DiscoveryProviderService().GetDocument(GetDocumentRequest(type=DOCUMENT_TYPE_UNSPECIFIED), context)

    assert aborted.value.code == grpc.StatusCode.INVALID_ARGUMENT


def test_add_subscription_stores_it_and_schedules_a_delayed_first_notification(
    dds_provider: None, context: MagicMock, scheduler: MagicMock
) -> None:
    """All documents go out, as NEW, after the delay: nsi-dds stores the subscription only after our answer."""
    request = AddSubscriptionRequest(requester_id="urn:dds", callback="https://dds.example/cb", accept="text/xml")

    answer = DiscoveryProviderService().AddSubscription(request, context)

    with db_session() as session:
        row = session.get(DdsSubscription, UUID(answer.id))
        assert (row.requester_id, row.callback, row.accept) == ("urn:dds", "https://dds.example/cb", "text/xml")
    assert (answer.requester_id, answer.callback, answer.accept) == ("urn:dds", "https://dds.example/cb", "text/xml")
    assert answer.created.seconds > 0
    scheduler.add_job.assert_called_once()
    job = scheduler.add_job.call_args.args[0]
    assert isinstance(job, NotifyDdsJob)
    assert (job.subscription_id, job.event, job.delay) == (UUID(answer.id), DOCUMENT_EVENT_NEW, INITIAL_NOTIFY_DELAY)
    assert sorted(job.doc_types) == ["nsa", "topology"]
    trigger = scheduler.add_job.call_args.kwargs["trigger"]
    assert (trigger.run_date - current_timestamp()).total_seconds() > INITIAL_NOTIFY_DELAY - 2
    assert scheduler.add_job.call_args.kwargs["executor"] == NOTIFY_EXECUTOR


def test_add_subscription_is_rolled_back_when_the_scheduler_refuses_the_job(
    dds_provider: None, context: MagicMock, scheduler: MagicMock
) -> None:
    """A subscription without a first notification would never get the documents, so it is not kept."""
    scheduler.add_job.side_effect = RuntimeError("scheduler is shutting down")

    with pytest.raises(RuntimeError):
        DiscoveryProviderService().AddSubscription(
            AddSubscriptionRequest(requester_id="urn:dds", callback="https://dds.example/cb"), context
        )

    with db_session() as session:
        assert session.query(DdsSubscription).count() == 0


@pytest.mark.parametrize(
    "request_fields",
    [
        pytest.param({"callback": "https://dds.example/cb"}, id="no-requester"),
        pytest.param({"requester_id": "urn:dds"}, id="no-callback"),
    ],
)
def test_add_subscription_needs_requester_and_callback(
    request_fields: dict[str, str], dds_provider: None, context: MagicMock, scheduler: MagicMock
) -> None:
    """A subscription without a requester or without a callback is not stored."""
    with pytest.raises(Aborted) as aborted:
        DiscoveryProviderService().AddSubscription(AddSubscriptionRequest(**request_fields), context)

    assert aborted.value.code == grpc.StatusCode.INVALID_ARGUMENT
    with db_session() as session:
        assert session.query(DdsSubscription).count() == 0
    scheduler.add_job.assert_not_called()


def test_list_subscriptions_returns_only_those_of_the_requester(dds_provider: None, context: MagicMock) -> None:
    """nsi-dds deletes every other id in the list, so one DDS must not see the subscriptions of another."""
    mine = [add_subscription("urn:dds:mine"), add_subscription("urn:dds:mine")]
    add_subscription("urn:dds:other")

    answer = DiscoveryProviderService().ListSubscriptions(
        ListSubscriptionsRequest(requester_id="urn:dds:mine"), context
    )

    assert sorted(s.id for s in answer.subscriptions) == sorted(str(i) for i in mine)


def test_get_subscription_returns_it(dds_provider: None, context: MagicMock) -> None:
    """A subscription is found by its id."""
    subscription_id = add_subscription(callback="https://dds.example/known")

    answer = DiscoveryProviderService().GetSubscription(SubscriptionIdRequest(id=str(subscription_id)), context)

    assert (answer.id, answer.callback) == (str(subscription_id), "https://dds.example/known")


@pytest.mark.parametrize("rpc", ["GetSubscription", "DeleteSubscription"])
@pytest.mark.parametrize("unknown_id", [pytest.param(str(uuid4()), id="unknown"), pytest.param("x", id="no-uuid")])
def test_unknown_subscription_is_not_found(rpc: str, unknown_id: str, dds_provider: None, context: MagicMock) -> None:
    """An id that names no subscription, or is no UUID at all, is ``NOT_FOUND``."""
    with pytest.raises(Aborted) as aborted:
        getattr(DiscoveryProviderService(), rpc)(SubscriptionIdRequest(id=unknown_id), context)

    assert aborted.value.code == grpc.StatusCode.NOT_FOUND


def test_delete_subscription_removes_only_that_one(dds_provider: None, context: MagicMock) -> None:
    """A delete removes the named subscription and leaves the others."""
    gone, kept = add_subscription(), add_subscription()

    DiscoveryProviderService().DeleteSubscription(SubscriptionIdRequest(id=str(gone)), context)

    with db_session() as session:
        assert [row.id for row in session.query(DdsSubscription).all()] == [kept]
