from typing import Any
from uuid import UUID

from supa.db.model import Reservation


def filter_caplog_records(caplog: Any, msg: str, value: str) -> list[Any]:
    """Return log records where `msg` exactly matches `value`."""
    return [record for record in caplog.records if record.msg[msg] == value]


def set_states(connection_id: UUID, **states: str) -> None:
    """Set state columns of the reservation of a connection, as a terminate or an end time does."""
    from supa.db.session import db_session

    with db_session() as session:
        session.query(Reservation).filter(Reservation.connection_id == connection_id).update(states)
