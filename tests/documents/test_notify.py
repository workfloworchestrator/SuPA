"""Tests for the notifications that tell DDS subscribers about new document versions."""

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import grpc
import pytest

from supa import NOTIFY_EXECUTOR, settings
from supa.connection import requester
from supa.db.model import DdsSubscription, Document
from supa.db.session import db_session
from supa.documents.store import NSA, TOPOLOGY, DocumentUpdate
from supa.grpc_nsi.discovery_pb2 import (
    DOCUMENT_EVENT_NEW,
    DOCUMENT_EVENT_UPDATED,
    DOCUMENT_TYPE_NSA,
    DOCUMENT_TYPE_TOPOLOGY,
    NotifyRequest,
    NotifyResponse,
)
from supa.grpc_nsi.discovery_pb2_grpc import DiscoveryRequesterStub
from supa.job.notify import INITIAL_NOTIFY_DELAY, RETRY_DELAYS, NotifyDdsJob, notify_subscribers
from supa.job.topology import TopologyRefreshJob
from supa.util.timestamp import EPOCH, as_utc_timestamp, current_timestamp
from tests.shared.dds import add_subscription

NSA_CHANGED = [DocumentUpdate(NSA, EPOCH, EPOCH, True, "content")]
"""The refresh job stored a new version of the discovery document."""


class FakeRpcError(grpc.RpcError):
    """A failed gRPC call, with the status code that a real one carries."""

    def __init__(self, code: grpc.StatusCode) -> None:
        """Keep the status code."""
        self._code = code

    def code(self) -> grpc.StatusCode:
        """Return the status code."""
        return self._code


@pytest.fixture
def notify(dds_provider: None, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the PolyNSI stub with one on a mock channel; ``Notify`` answers 202 unless a test says otherwise."""
    channel = MagicMock()
    channel.unary_unary.side_effect = lambda *args, **kwargs: MagicMock()
    stub = DiscoveryRequesterStub(channel)
    stub.Notify.return_value = NotifyResponse(http_status=202)
    monkeypatch.setattr(requester, "get_discovery_stub", lambda: stub)
    return stub.Notify  # type: ignore[no-any-return]


def _ids() -> list[UUID]:
    """Return the ids of the stored subscriptions."""
    with db_session() as session:
        return [row.id for row in session.query(DdsSubscription).all()]


def sent(notify: MagicMock) -> NotifyRequest:
    """Return the one request that was sent to PolyNSI."""
    notify.assert_called_once()
    request: NotifyRequest = notify.call_args.args[0]
    return request


def test_notification_carries_the_event_the_subscription_and_the_requested_documents(notify: MagicMock) -> None:
    """The subscriber gets the uPA's NSA id and each requested document."""
    subscription_id = add_subscription(callback="https://dds.example/cb")

    NotifyDdsJob(subscription_id, DOCUMENT_EVENT_UPDATED, [NSA, TOPOLOGY])()

    request = sent(notify)
    assert request.event == DOCUMENT_EVENT_UPDATED
    assert request.provider_id == settings.nsa_id
    assert (request.subscription.id, request.subscription.callback) == (str(subscription_id), "https://dds.example/cb")
    assert {document.type for document in request.documents} == {DOCUMENT_TYPE_NSA, DOCUMENT_TYPE_TOPOLOGY}


def test_only_the_requested_documents_are_sent(notify: MagicMock) -> None:
    """A change of one document does not resend the other."""
    NotifyDdsJob(add_subscription(), DOCUMENT_EVENT_UPDATED, [TOPOLOGY])()

    assert [document.type for document in sent(notify).documents] == [DOCUMENT_TYPE_TOPOLOGY]


@pytest.mark.parametrize(
    ("http_status", "deleted"),
    [
        pytest.param(202, False, id="accepted"),
        pytest.param(0, True, id="no-http-answer"),
        pytest.param(404, True, id="not-found"),
        pytest.param(500, True, id="server-error"),
    ],
)
def test_only_a_202_keeps_the_subscription(
    http_status: int, deleted: bool, notify: MagicMock, scheduler: MagicMock
) -> None:
    """Any status but 202, no HTTP answer (0) included, ends the subscription: the DDS subscribes again by itself."""
    notify.return_value = NotifyResponse(http_status=http_status, detail="refused")
    subscription_id = add_subscription()
    kept = add_subscription()

    NotifyDdsJob(subscription_id, DOCUMENT_EVENT_UPDATED, [NSA])()

    assert sorted(_ids()) == sorted([kept] if deleted else [subscription_id, kept])
    scheduler.add_job.assert_not_called()


@pytest.mark.parametrize(
    "code", [grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.DEADLINE_EXCEEDED]
)
def test_unreachable_polynsi_keeps_the_subscription_and_retries(
    code: grpc.StatusCode, notify: MagicMock, scheduler: MagicMock
) -> None:
    """A gRPC error says nothing about the DDS, so the subscription stays and the call is tried again later."""
    notify.side_effect = FakeRpcError(code)
    subscription_id = add_subscription()

    NotifyDdsJob(subscription_id, DOCUMENT_EVENT_UPDATED, [NSA, TOPOLOGY])()

    assert _ids() == [subscription_id]
    scheduler.add_job.assert_called_once()
    retry = scheduler.add_job.call_args.args[0]
    assert (retry.subscription_id, retry.event, retry.doc_types) == (
        subscription_id,
        DOCUMENT_EVENT_UPDATED,
        [NSA, TOPOLOGY],
    )
    run_date = scheduler.add_job.call_args.kwargs["trigger"].run_date
    assert timedelta(seconds=RETRY_DELAYS[0] - 2) < run_date - current_timestamp() <= timedelta(seconds=RETRY_DELAYS[0])


@pytest.mark.parametrize("attempt", range(len(RETRY_DELAYS) + 1))
def test_retries_back_off_and_then_stop(attempt: int, notify: MagicMock, scheduler: MagicMock) -> None:
    """Each retry waits longer; after the last the subscription is deleted, so that the DDS makes it again.

    A later notification carries only what changed then, so a lost one would leave the DDS without a document.
    """
    notify.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    subscription_id = add_subscription()

    NotifyDdsJob(subscription_id, DOCUMENT_EVENT_UPDATED, [NSA], attempt=attempt)()

    if attempt < len(RETRY_DELAYS):
        assert _ids() == [subscription_id]
        retry = scheduler.add_job.call_args.args[0]
        assert (retry.attempt, retry.delay) == (attempt + 1, RETRY_DELAYS[attempt])
        assert scheduler.add_job.call_args.kwargs["executor"] == NOTIFY_EXECUTOR
    else:
        assert _ids() == []
        scheduler.add_job.assert_not_called()


def test_retry_sends_the_version_that_is_stored_by_then(notify: MagicMock) -> None:
    """A retry does not resend an old document: it reads the store when it runs."""
    subscription_id = add_subscription()
    with db_session() as session:
        before = session.get(Document, NSA).version
        session.get(Document, NSA).version = before + timedelta(hours=1)

    NotifyDdsJob(subscription_id, DOCUMENT_EVENT_UPDATED, [NSA], attempt=1)()

    assert as_utc_timestamp(sent(notify).documents[0].version) == before + timedelta(hours=1)


def test_subscription_deleted_in_the_meantime_is_not_notified(notify: MagicMock) -> None:
    """A job that waited for a retry or for the initial delay finds its subscription gone and does nothing."""
    subscription_id = add_subscription()
    with db_session() as session:
        session.query(DdsSubscription).delete()

    NotifyDdsJob(subscription_id, DOCUMENT_EVENT_NEW, [NSA])()

    notify.assert_not_called()


def test_incomplete_document_is_not_sent(notify: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """nsi-dds answers 500 to a whole notification with a document without id; such a document is left out."""
    monkeypatch.setattr(type(settings), "topology_id", property(lambda self: ""))

    NotifyDdsJob(add_subscription(), DOCUMENT_EVENT_UPDATED, [NSA, TOPOLOGY])()

    assert [document.type for document in sent(notify).documents] == [DOCUMENT_TYPE_NSA]


def test_job_failure_is_logged_not_raised(notify: MagicMock, caplog: Any) -> None:
    """The scheduler's error listener cannot describe a plain exception, so the job logs it itself."""
    notify.side_effect = RuntimeError("boom")

    NotifyDdsJob(add_subscription(), DOCUMENT_EVENT_UPDATED, [NSA])()

    assert "DDS notification failed" in caplog.text


def test_job_without_stored_documents_says_so(notify: MagicMock, caplog: Any) -> None:
    """A subscription added before the first refresh run stored the documents gets them with that run's notification."""
    with db_session() as session:
        session.query(Document).delete()

    NotifyDdsJob(add_subscription(), DOCUMENT_EVENT_NEW, [NSA, TOPOLOGY])()

    notify.assert_not_called()
    assert "no document to send" in caplog.text


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        pytest.param({NSA: "content"}, [NSA], id="one-document"),
        pytest.param({NSA: "content", TOPOLOGY: "reissue"}, [NSA, TOPOLOGY], id="both-documents"),
        pytest.param({NSA: None, TOPOLOGY: "initial"}, [TOPOLOGY], id="kept-version-is-left-out"),
        pytest.param({NSA: None, TOPOLOGY: None}, [], id="nothing-changed"),
    ],
)
def test_notify_subscribers_schedules_a_job_per_subscription(
    reasons: dict[str, str | None], expected: list[str], dds_provider: None, scheduler: MagicMock
) -> None:
    """Every subscription gets one UPDATED notification for the documents that got a new version."""
    ids = [add_subscription(), add_subscription()]
    updates = [
        DocumentUpdate(doc_type, EPOCH, EPOCH, reason is not None, reason) for doc_type, reason in reasons.items()
    ]

    notify_subscribers(updates)

    jobs = [call.args[0] for call in scheduler.add_job.call_args_list]
    assert sorted(job.subscription_id for job in jobs) == sorted(ids if expected else [])
    assert all((job.event, job.doc_types, job.delay) == (DOCUMENT_EVENT_UPDATED, expected, 0) for job in jobs)
    assert all(call.kwargs["executor"] == NOTIFY_EXECUTOR for call in scheduler.add_job.call_args_list)


@pytest.mark.parametrize(
    ("age", "notified"),
    [
        pytest.param(timedelta(0), False, id="just-added"),
        pytest.param(timedelta(seconds=INITIAL_NOTIFY_DELAY - 1), False, id="before-its-first-notification"),
        pytest.param(timedelta(seconds=INITIAL_NOTIFY_DELAY + 1), True, id="after-its-first-notification"),
    ],
)
def test_notify_subscribers_skips_a_subscription_that_nsi_dds_may_not_have_stored_yet(
    age: timedelta, notified: bool, dds_provider: None, scheduler: MagicMock
) -> None:
    """A notification that arrives before nsi-dds stored the subscription is answered with 404, which deletes it.

    Its first notification reads the stored documents when it runs, so it carries the new version anyway.
    """
    add_subscription(age=age)

    notify_subscribers(NSA_CHANGED)

    assert scheduler.add_job.called == notified


def test_notify_subscribers_does_nothing_when_disabled(dds_provider: None, scheduler: MagicMock) -> None:
    """Without ``dds_provider_enabled`` no subscription is read and nothing is scheduled."""
    add_subscription()
    settings.dds_provider_enabled = False

    notify_subscribers(NSA_CHANGED)

    scheduler.add_job.assert_not_called()


def test_notify_subscribers_does_not_raise_when_scheduling_fails(
    dds_provider: None, scheduler: MagicMock, caplog: Any
) -> None:
    """The documents are stored by then: a failure is logged and the refresh run goes on."""
    add_subscription()
    scheduler.add_job.side_effect = RuntimeError("scheduler is down")

    notify_subscribers(NSA_CHANGED)

    assert "could not schedule the DDS notifications" in caplog.text


@pytest.mark.parametrize(
    ("age", "enabled", "recovered"),
    [
        pytest.param(timedelta(seconds=1), True, True, id="first-notification-may-be-lost"),
        pytest.param(timedelta(seconds=INITIAL_NOTIFY_DELAY + sum(RETRY_DELAYS) - 5), True, True, id="still-retrying"),
        pytest.param(timedelta(hours=1), True, False, id="old-enough-to-have-seen-the-documents"),
        pytest.param(timedelta(seconds=1), False, False, id="function-is-off"),
    ],
)
def test_recover_sends_all_documents_to_a_young_subscription(
    age: timedelta, enabled: bool, recovered: bool, dds_provider: None
) -> None:
    """A restart loses the pending first notification, so a subscription that may still wait for it gets it again."""
    settings.dds_provider_enabled = enabled
    subscription_id = add_subscription(age=age)

    jobs = NotifyDdsJob.recover()

    assert [(j.subscription_id, j.event, sorted(j.doc_types), j.delay) for j in jobs] == (
        [(subscription_id, DOCUMENT_EVENT_NEW, [NSA, TOPOLOGY], INITIAL_NOTIFY_DELAY)] if recovered else []
    )


def test_refresh_run_notifies_after_the_documents_changed(dds_provider: None, scheduler: MagicMock) -> None:
    """A refresh that stores a new discovery version notifies the subscriptions about it, a quiet one does not."""
    subscription_id = add_subscription()
    with db_session() as session:
        session.get(Document, NSA).content_hash = "changed"

    TopologyRefreshJob()()

    jobs = [call.args[0] for call in scheduler.add_job.call_args_list]
    assert [(job.subscription_id, job.doc_types) for job in jobs] == [(subscription_id, [NSA])]

    scheduler.add_job.reset_mock()
    TopologyRefreshJob()()
    scheduler.add_job.assert_not_called()


def test_discovery_stub_is_made_once() -> None:
    """Every call would otherwise leave an open channel behind."""
    requester.get_discovery_stub.cache_clear()
    try:
        assert requester.get_discovery_stub() is requester.get_discovery_stub()
    finally:
        requester.get_discovery_stub.cache_clear()
