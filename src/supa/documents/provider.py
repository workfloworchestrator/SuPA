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
"""The gRPC side of the DDS provider function: PolyNSI asks for documents and manages the subscriptions."""

from uuid import UUID

import grpc
import structlog
from grpc import ServicerContext

from supa import settings
from supa.db.model import DdsSubscription, Document
from supa.documents.message import STORED_TYPES, to_document_message, to_subscription_message
from supa.grpc_nsi.discovery_pb2 import (
    AddSubscriptionRequest,
    DeleteSubscriptionResponse,
    GetDocumentRequest,
    ListSubscriptionsRequest,
    ListSubscriptionsResponse,
    SubscriptionIdRequest,
)
from supa.grpc_nsi.discovery_pb2 import Document as DocumentMessage
from supa.grpc_nsi.discovery_pb2 import Subscription as SubscriptionMessage
from supa.grpc_nsi.discovery_pb2_grpc import DiscoveryProviderServicer, add_DiscoveryProviderServicer_to_server
from supa.job.notify import NotifyDdsJob, delete_subscription, schedule_notification

logger = structlog.get_logger(__name__)


def register_discovery_provider(server: grpc.Server) -> None:
    """Serve the discovery provider on the gRPC server, when the DDS provider function is on.

    Without it gRPC answers every discovery call itself with ``UNIMPLEMENTED``.
    """
    if settings.dds_provider_enabled:
        add_DiscoveryProviderServicer_to_server(DiscoveryProviderService(), server)


def _subscription_id(request: SubscriptionIdRequest, context: ServicerContext) -> UUID:
    """Return the id of the request; an id that is no UUID names no subscription, so it is ``NOT_FOUND``."""
    try:
        return UUID(request.id)
    except ValueError:
        context.abort(grpc.StatusCode.NOT_FOUND, f"unknown subscription {request.id}")


class DiscoveryProviderService(DiscoveryProviderServicer):
    """Implementation of the gRPC Discovery Provider Service."""

    def GetDocument(self, request: GetDocumentRequest, context: ServicerContext) -> DocumentMessage:
        """Return the stored document, as the refresh job wrote it; the NRM is not called.

        ``NOT_FOUND`` when the refresh job has not stored it yet.
        """
        from supa.db.session import db_session

        doc_type = STORED_TYPES.get(request.type)
        if doc_type is None:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "type must be NSA or TOPOLOGY")
        with db_session() as session:
            row = session.get(Document, doc_type)
            message = None if row is None else to_document_message(row)
        if message is None:
            context.abort(grpc.StatusCode.NOT_FOUND, f"no {doc_type} document stored yet")
        return message

    def AddSubscription(self, request: AddSubscriptionRequest, context: ServicerContext) -> SubscriptionMessage:
        """Store a subscription and schedule its first notification, :meth:`~supa.job.notify.NotifyDdsJob.initial`."""
        from supa.db.session import db_session

        if not request.requester_id or not request.callback:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "requester_id and callback are required")
        with db_session() as session:
            subscription = DdsSubscription(
                requester_id=request.requester_id, callback=request.callback, accept=request.accept
            )
            session.add(subscription)
            session.flush()
            message = to_subscription_message(subscription)
            # Before the commit: when the scheduler refuses the job the subscription is rolled back, not left without
            # its first notification. The job runs INITIAL_NOTIFY_DELAY later, long after the commit.
            schedule_notification(NotifyDdsJob.initial(subscription.id))
        logger.info(
            "DDS subscription added",
            subscription_id=message.id,
            requester_id=request.requester_id,
            callback=request.callback,
        )
        return message

    def ListSubscriptions(
        self, request: ListSubscriptionsRequest, context: ServicerContext
    ) -> ListSubscriptionsResponse:
        """List the subscriptions of one requester.

        nsi-dds deletes every id that is not in this list, so another requester's subscriptions must stay out of it.
        """
        from supa.db.session import db_session

        with db_session() as session:
            rows = (
                session.query(DdsSubscription)
                .filter(DdsSubscription.requester_id == request.requester_id)
                .order_by(DdsSubscription.created)
                .all()
            )
            messages = [to_subscription_message(row) for row in rows]
        logger.info("DDS subscriptions listed", requester_id=request.requester_id, count=len(messages))
        return ListSubscriptionsResponse(subscriptions=messages)

    def GetSubscription(self, request: SubscriptionIdRequest, context: ServicerContext) -> SubscriptionMessage:
        """Return one subscription, ``NOT_FOUND`` when the id is unknown."""
        from supa.db.session import db_session

        subscription_id = _subscription_id(request, context)
        with db_session() as session:
            row = session.get(DdsSubscription, subscription_id)
            message = None if row is None else to_subscription_message(row)
        if message is None:
            context.abort(grpc.StatusCode.NOT_FOUND, f"unknown subscription {request.id}")
        return message

    def DeleteSubscription(
        self, request: SubscriptionIdRequest, context: ServicerContext
    ) -> DeleteSubscriptionResponse:
        """Delete one subscription, ``NOT_FOUND`` when the id is unknown."""
        subscription_id = _subscription_id(request, context)
        if not delete_subscription(subscription_id):
            context.abort(grpc.StatusCode.NOT_FOUND, f"unknown subscription {request.id}")
        logger.info("DDS subscription deleted", subscription_id=str(subscription_id), reason="requested")
        return DeleteSubscriptionResponse()
