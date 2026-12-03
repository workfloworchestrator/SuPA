"""Fixtures for the document tests, which share the database and the refresh state with the rest of the suite."""

from typing import Any, Generator

import pytest

from supa import settings
from supa.db.model import Document, Topology
from supa.db.session import db_session
from supa.job import topology as refresh_module
from supa.job.topology import RefreshState, TopologyRefreshJob


def _snapshot(model: Any) -> list[dict[str, Any]]:
    """Return the rows of a table as dicts."""
    with db_session() as session:
        return [
            {column.name: getattr(row, column.name) for column in model.__table__.columns}
            for row in session.query(model).all()
        ]


def _restore(model: Any, rows: list[dict[str, Any]]) -> None:
    """Replace the rows of a table."""
    with db_session() as session:
        session.query(model).delete()
        session.bulk_insert_mappings(model, rows)


@pytest.fixture
def topology_state(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Snapshot and restore the shared tables and the settings around a test, and give it a fresh refresh state.

    A test starts without stored documents and with no refresh run active or queued.
    """
    saved_settings = settings.model_dump()
    topology_rows, document_rows = _snapshot(Topology), _snapshot(Document)
    monkeypatch.setattr(refresh_module, "state", RefreshState())
    _restore(Document, [])

    yield

    for name, value in saved_settings.items():
        setattr(settings, name, value)
    _restore(Topology, topology_rows)
    _restore(Document, document_rows)


@pytest.fixture
def stored_documents(topology_state: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the refresh job store the documents for the STP's in the database, without calling the NRM."""
    monkeypatch.setattr(settings, "manual_topology", True)
    TopologyRefreshJob()()
