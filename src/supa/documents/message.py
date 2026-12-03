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
"""Convert the stored documents and DDS subscriptions to the messages of ``discovery.proto``."""

from typing import Dict

from supa import settings
from supa.db.model import DdsSubscription, Document
from supa.documents.store import NSA, TOPOLOGY
from supa.grpc_nsi.discovery_pb2 import DOCUMENT_TYPE_NSA, DOCUMENT_TYPE_TOPOLOGY, DocumentType
from supa.grpc_nsi.discovery_pb2 import Document as DocumentMessage
from supa.grpc_nsi.discovery_pb2 import Subscription as SubscriptionMessage

PROTO_TYPES: Dict[str, DocumentType.ValueType] = {TOPOLOGY: DOCUMENT_TYPE_TOPOLOGY, NSA: DOCUMENT_TYPE_NSA}
"""The type of a stored document, as the proto names it."""

STORED_TYPES = {proto_type: doc_type for doc_type, proto_type in PROTO_TYPES.items()}
"""The type in the proto, as the ``document`` table names it."""


def to_document_message(row: Document) -> DocumentMessage:
    """Return a stored document as the proto message."""
    message = DocumentMessage(
        type=PROTO_TYPES[row.type],
        id=settings.topology_id if row.type == TOPOLOGY else settings.nsa_id,
        nsa=settings.nsa_id,
        content=bytes(row.content),
    )
    message.version.FromDatetime(row.version)
    message.expires.FromDatetime(row.expires)
    return message


def to_subscription_message(row: DdsSubscription) -> SubscriptionMessage:
    """Return a subscription as the proto message."""
    message = SubscriptionMessage(
        id=str(row.id), requester_id=row.requester_id, callback=row.callback, accept=row.accept
    )
    message.created.FromDatetime(row.created)
    message.last_modified.FromDatetime(row.last_modified)
    return message
