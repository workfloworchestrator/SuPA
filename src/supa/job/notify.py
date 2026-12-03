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
"""Tell the DDS subscribers about new versions of the NSI documents, through PolyNSI."""

from __future__ import annotations

from datetime import timedelta
from time import monotonic
from typing import List, Sequence
from uuid import UUID

import grpc
import structlog
from apscheduler.triggers.date import DateTrigger

from supa import NOTIFY_EXECUTOR, settings
from supa.connection import requester
from supa.db.model import DdsSubscription, Document
from supa.documents.message import PROTO_TYPES, to_document_message, to_subscription_message
from supa.documents.store import DocumentUpdate
from supa.grpc_nsi.discovery_pb2 import DOCUMENT_TYPE_UNSPECIFIED, DocumentEvent, DocumentType, NotifyRequest
from supa.grpc_nsi.discovery_pb2 import Document as DocumentMessage
from supa.job.shared import Job
from supa.util.timestamp import current_timestamp

logger = structlog.get_logger(__name__)

INITIAL_NOTIFY_DELAY = 5
"""Seconds between adding a subscription and its first notification. nsi-dds stores a subscription only after it
parsed our answer, and answers a notification that arrives earlier with ``404``, which deletes the subscription."""

RETRY_DELAYS = (5, 30, 120)
"""Seconds before each retry of a notification that PolyNSI could not take, and so the number of retries."""

NOTIFY_TIMEOUT = 90
"""Seconds before the ``Notify`` call is cancelled. Keep it above PolyNSI's HTTP timeout."""

ACCEPTED = 202
"""The only HTTP status with which a DDS acknowledges a notification."""


def _complete(message: DocumentMessage) -> bool:
    """Return whether the fields are set that nsi-dds needs, or else answers ``500`` to the whole notification."""
    return bool(
        message.id
        and message.nsa
        and message.type != DOCUMENT_TYPE_UNSPECIFIED
        and message.HasField("version")
        and message.HasField("expires")
    )


def _describe(message: DocumentMessage) -> str:
    """Return ``type id version`` of a document, for the log."""
    kind = DocumentType.Name(message.type).removeprefix("DOCUMENT_TYPE_").lower()
    return f"{kind} {message.id} {message.version.ToJsonString()}"


def delete_subscription(subscription_id: UUID) -> int:
    """Delete a subscription and return the number of rows deleted."""
    from supa.db.session import db_session

    with db_session() as session:
        deleted: int = session.query(DdsSubscription).filter(DdsSubscription.id == subscription_id).delete()
    return deleted


def schedule_notification(job: NotifyDdsJob) -> None:
    """Hand a notification to the scheduler, so that a slow DDS holds up neither the others nor the caller."""
    from supa import scheduler

    scheduler.add_job(job, trigger=job.trigger(), id=job.job_id, executor=job.executor)


def notify_subscribers(updates: List[DocumentUpdate]) -> None:
    """Notify every subscription of the documents that got a new version. Call it after the commit.

    A subscription younger than :data:`INITIAL_NOTIFY_DELAY` is skipped: its first notification carries the documents.
    A failure is logged and does not reach the caller: the documents are stored, and the next change notifies again.

    Args:
        updates: What :func:`~supa.documents.store.update_document` did; a document that kept its version is skipped.
    """
    from supa.db.session import db_session

    changed = [update.type for update in updates if update.reason is not None]
    if not settings.dds_provider_enabled or not changed:
        return
    try:
        settled = current_timestamp() - timedelta(seconds=INITIAL_NOTIFY_DELAY)
        with db_session() as session:
            subscription_ids = [
                row.id for row in session.query(DdsSubscription.id).filter(DdsSubscription.created <= settled)
            ]
        for subscription_id in subscription_ids:
            schedule_notification(NotifyDdsJob(subscription_id, DocumentEvent.DOCUMENT_EVENT_UPDATED, changed))
    except Exception:
        logger.exception("could not schedule the DDS notifications", documents=changed)


class NotifyDdsJob(Job):
    """Send one notification to one subscription, with the documents as they are stored when the job runs.

    A retry therefore carries the newest version, and an older one that is still waiting adds nothing:
    nsi-dds ignores a version that is not newer than the one it has.
    """

    executor = NOTIFY_EXECUTOR

    def __init__(
        self,
        subscription_id: UUID,
        event: DocumentEvent.ValueType,
        doc_types: Sequence[str],
        attempt: int = 0,
        delay: float = 0,
    ) -> None:
        """Initialize the NotifyDdsJob.

        Args:
            subscription_id: The subscription to notify.
            event: ``DOCUMENT_EVENT_NEW`` for a subscription that has seen nothing yet, otherwise ``UPDATED``.
            doc_types: The types of the documents to send, :data:`~supa.documents.store.TOPOLOGY` and/or
                :data:`~supa.documents.store.NSA`.
            attempt: 0 for the first try, then the number of the retry.
            delay: Seconds to wait before the job runs.
        """
        self.subscription_id = subscription_id
        self.event = event
        self.doc_types = list(doc_types)
        self.attempt = attempt
        self.delay = delay
        self.log = logger.bind(
            job="NotifyDdsJob",
            subscription_id=str(subscription_id),
            kind=DocumentEvent.Name(event).removeprefix("DOCUMENT_EVENT_"),  # not `event`: that is the log message
            attempt=attempt,
        )

    @classmethod
    def initial(cls, subscription_id: UUID) -> NotifyDdsJob:
        """Return the first notification of a subscription: all documents as NEW, after the initial delay."""
        return cls(subscription_id, DocumentEvent.DOCUMENT_EVENT_NEW, list(PROTO_TYPES), delay=INITIAL_NOTIFY_DELAY)

    def __call__(self) -> None:
        """Send the notification. Whatever goes wrong is logged here, as the scheduler's listener would hide it."""
        try:
            self._run()
        except Exception:
            self.log.exception("DDS notification failed")

    def _run(self) -> None:
        from supa.db.session import db_session

        with db_session() as session:
            subscription = session.get(DdsSubscription, self.subscription_id)
            if subscription is None:
                self.log.info("subscription is gone, nothing to notify")
                return
            pb_subscription = to_subscription_message(subscription)
            messages = [
                to_document_message(row)
                for row in session.query(Document).filter(Document.type.in_(self.doc_types)).order_by(Document.type)
            ]
        log = self.log.bind(callback=pb_subscription.callback)
        for message in messages:
            if not _complete(message):
                log.error("document is incomplete, not sent", document=_describe(message))
        documents = [message for message in messages if _complete(message)]
        if not documents:
            log.warning("no document to send, the refresh job has not stored them yet", types=self.doc_types)
            return
        request = NotifyRequest(
            subscription=pb_subscription, provider_id=settings.nsa_id, event=self.event, documents=documents
        )
        self._notify(request, log.bind(documents=[_describe(message) for message in documents]))

    def _notify(self, request: NotifyRequest, log: structlog.stdlib.BoundLogger) -> None:
        """Call PolyNSI, then delete, retry or keep the subscription, depending on the outcome."""
        started = monotonic()
        try:
            response = requester.get_discovery_stub().Notify(request, timeout=NOTIFY_TIMEOUT)
        except grpc.RpcError as rpc_error:
            code = getattr(rpc_error, "code", lambda: None)()  # a RpcError has the status only when it is a grpc.Call
            self._retry(f"gRPC {code.name if code else 'error'}", log, monotonic() - started)
            return
        outcome = {
            "http_status": response.http_status,
            "detail": response.detail,
            "seconds": round(monotonic() - started, 3),
        }
        if response.http_status == ACCEPTED:
            log.info("notified", **outcome)
        else:
            # not 202, and 0 for no answer: the DDS protocol ends the subscription, nsi-dds subscribes again
            log.warning("notification refused, deleting the subscription", **outcome)
            delete_subscription(self.subscription_id)

    def _retry(self, reason: str, log: structlog.stdlib.BoundLogger, seconds: float) -> None:
        """Schedule the next try, or give up and delete the subscription.

        A later notification carries only the documents that changed then, so the subscriber would stay without
        the ones that were lost. A deleted subscription is made again by nsi-dds, and its first notification
        carries all documents.
        """
        if self.attempt >= len(RETRY_DELAYS):
            log.error("notification not delivered, giving up and deleting the subscription", reason=reason)
            delete_subscription(self.subscription_id)
            return
        delay = RETRY_DELAYS[self.attempt]
        schedule_notification(NotifyDdsJob(self.subscription_id, self.event, self.doc_types, self.attempt + 1, delay))
        log.warning(
            "notification not delivered, retry scheduled", reason=reason, seconds=round(seconds, 3), retry_in=delay
        )

    @classmethod
    def recover(cls) -> List[Job]:
        """Send all documents again to the subscriptions whose first notification may have been lost in the restart.

        That is a subscription younger than the first notification plus its retries.

        Returns:
            One job per such subscription, none when the DDS provider function is off.
        """
        from supa.db.session import db_session

        if not settings.dds_provider_enabled:
            return []
        horizon = current_timestamp() - timedelta(seconds=INITIAL_NOTIFY_DELAY + sum(RETRY_DELAYS))
        with db_session() as session:
            ids = [row.id for row in session.query(DdsSubscription.id).filter(DdsSubscription.created >= horizon)]
        return [cls.initial(subscription_id) for subscription_id in ids]

    def trigger(self) -> DateTrigger:
        """Run after the delay."""
        return DateTrigger(run_date=current_timestamp() + timedelta(seconds=self.delay))
