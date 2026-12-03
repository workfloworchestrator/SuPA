"""Helpers for tests that use DDS subscriptions."""

from datetime import timedelta
from uuid import UUID, uuid4

from supa.db.model import DdsSubscription
from supa.db.session import db_session
from supa.util.timestamp import current_timestamp


def add_subscription(
    requester_id: str = "urn:ogf:network:dds.example:2026:nsa:dds",
    callback: str = "",
    age: timedelta = timedelta(hours=1),
) -> UUID:
    """Store a subscription that was created ``age`` ago, by default long ago, and return its id."""
    created = current_timestamp() - age
    with db_session() as session:
        row = DdsSubscription(
            requester_id=requester_id,
            callback=callback or f"https://dds.example/{uuid4()}",
            accept="application/xml",
            created=created,
            last_modified=created,
        )
        session.add(row)
        session.flush()
        subscription_id: UUID = row.id
    return subscription_id
