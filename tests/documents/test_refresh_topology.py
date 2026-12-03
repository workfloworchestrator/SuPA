"""Tests for the topology refresh job in :mod:`supa.job.topology` and the STP synchronisation it uses.

The NRM is controlled by patching the ``topology`` method of the ``backend`` singleton in
:mod:`supa.nrm.backend`, which the job imports at run time.  The ``topology_state`` fixture in
``conftest.py`` snapshots and restores the shared ``Topology`` and ``Document`` tables, the settings
and the refresh state, so these tests cannot pollute the session-scoped database used by the rest of the suite.
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from supa import settings
from supa.connection.error import GenericRmError
from supa.db.model import Document, Topology
from supa.db.session import db_session
from supa.documents.healthcheck import _check_topology
from supa.documents.store import NSA, TOPOLOGY
from supa.documents.topology import sync_stps
from supa.job import topology as refresh_module
from supa.job.shared import NsiException
from supa.job.topology import MAX_WAITING_TRIGGERS, TopologyRefreshJob, request_refresh, start_refresh_job
from supa.nrm.backend import STP
from supa.util.timestamp import current_timestamp

BACKEND_TOPOLOGY = "supa.nrm.backend.backend.topology"


def an_stp(stp_id: str = "test-new-stp", **kwargs: object) -> STP:
    """Return an STP of the configured topology."""
    values: dict[str, object] = {"port_id": "new-port", "vlans": "100-200", "bandwidth": 2000}
    return STP(stp_id=stp_id, **{**values, **kwargs})


def last_success() -> datetime | None:
    """Return when a run last succeeded; a function, so that mypy does not narrow it across runs."""
    value: datetime | None = refresh_module.state.last_success
    return value


def run_job(reason: str = "timer") -> None:
    """Run the refresh job on this thread."""
    TopologyRefreshJob(reason)()


def stored(doc_type: str) -> Document:
    """Return the stored document of this type, detached from the session."""
    with db_session() as session:
        row = session.get(Document, doc_type)
        assert row is not None
        session.expunge(row)
        return row


def test_refresh_stores_both_documents(topology_state: None) -> None:
    """A run stores the topology and the discovery document, and records the success."""
    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]) as topology:
        run_job("startup")

    topology.assert_called_once()
    assert b"test-new-stp" in stored(TOPOLOGY).content
    assert b"<nsa:nsa" in stored(NSA).content
    assert refresh_module.state.last_success is not None
    assert not refresh_module.state.busy


def test_refresh_skips_backend_call_when_manual(topology_state: None) -> None:
    """With ``manual_topology`` the job builds the documents from the table and does not query the NRM."""
    settings.manual_topology = True

    with patch(BACKEND_TOPOLOGY) as topology:
        run_job()

    topology.assert_not_called()
    assert b"port1" in stored(TOPOLOGY).content
    assert refresh_module.state.last_success is not None


def test_refresh_ignores_topology_freshness(topology_state: None) -> None:
    """``topology_freshness`` is deprecated: a second run right after the first still reads the NRM."""
    settings.topology_freshness = 3600

    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]) as topology:
        run_job()
        run_job()

    assert topology.call_count == 2


@pytest.mark.parametrize(
    ("failing", "exception"),
    [
        pytest.param(BACKEND_TOPOLOGY, NsiException(GenericRmError, "boom"), id="nrm-failure"),
        pytest.param("supa.job.topology.sync_stps", RuntimeError("database is locked"), id="database-error"),
    ],
)
def test_failed_run_is_logged_and_the_next_run_goes_through(
    topology_state: None, failing: str, exception: Exception
) -> None:
    """A failing run stores nothing and does not count as a success, but leaves the job free to run again."""
    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]), patch(failing, side_effect=exception):
        run_job()

    assert last_success() is None
    assert not refresh_module.state.busy
    with db_session() as session:
        assert session.query(Document).count() == 0

    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]):
        run_job()

    assert last_success() is not None
    assert b"test-new-stp" in stored(TOPOLOGY).content


def test_refresh_is_free_after_baseexception(topology_state: None) -> None:
    """An exception that is not an ``Exception`` still releases the job, and propagates."""
    with patch.object(TopologyRefreshJob, "_refresh", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            run_job()

    assert not refresh_module.state.busy


def test_startup_job_logs_later_runs_as_timer_runs(topology_state: None) -> None:
    """The job instance that starts at startup is the one the scheduler runs on every interval."""
    job = TopologyRefreshJob("startup")

    with patch.object(TopologyRefreshJob, "_refresh") as refresh:
        job()
        job()

    assert [call.args[0] for call in refresh.call_args_list] == ["startup", "timer"]


def test_timer_run_does_nothing_while_another_run_is_active(topology_state: None) -> None:
    """A timer run that finds a run active or queued returns at once and leaves that run's flag alone."""
    refresh_module.state.busy = True

    with patch(BACKEND_TOPOLOGY) as topology:
        run_job("timer")

    topology.assert_not_called()
    assert refresh_module.state.busy


def test_triggers_during_a_run_give_exactly_one_extra_run(topology_state: None, scheduler: MagicMock) -> None:
    """Triggers that arrive while a run reads the NRM coalesce into one more run, and schedule nothing."""
    calls = []

    def topology() -> list[STP]:
        calls.append(1)
        if len(calls) == 1:
            request_refresh({"process_id": str(uuid4())})
            request_refresh({"process_id": str(uuid4())})
        return [an_stp()]

    with patch(BACKEND_TOPOLOGY, side_effect=topology):
        run_job("timer")

    assert len(calls) == 2
    scheduler.add_job.assert_not_called()
    assert not refresh_module.state.busy
    assert refresh_module.state.waiting == []


def test_trigger_when_idle_schedules_one_run_that_takes_every_trigger(
    topology_state: None, scheduler: MagicMock
) -> None:
    """A trigger when no run is active schedules a run at once; further triggers wait for it."""
    request_refresh({"process_id": "first"})
    request_refresh({"process_id": "second"})

    scheduler.add_job.assert_called_once()
    job = scheduler.add_job.call_args.args[0]
    assert job.reason == "trigger"
    assert len(refresh_module.state.waiting) == 2

    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]) as topology:
        job()

    topology.assert_called_once()
    assert not refresh_module.state.busy
    assert refresh_module.state.waiting == []


def test_every_trigger_run_has_its_own_job_id(topology_state: None, scheduler: MagicMock) -> None:
    """A trigger right after a trigger run must not share its id: the executor would skip it as a running instance."""
    request_refresh({"process_id": "first"})
    first = scheduler.add_job.call_args.args[0]
    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]):
        first()

    request_refresh({"process_id": "second"})

    assert scheduler.add_job.call_count == 2
    second = scheduler.add_job.call_args.args[0]
    assert first.job_id != second.job_id
    assert scheduler.add_job.call_args.kwargs["id"] == second.job_id


def test_waiting_triggers_are_capped(topology_state: None, scheduler: MagicMock) -> None:
    """Triggers during a run that never ends do not pile up: they share the one extra run anyway."""
    refresh_module.state.busy = True

    for number in range(MAX_WAITING_TRIGGERS * 3):
        request_refresh({"process_id": str(number)})

    assert len(refresh_module.state.waiting) == MAX_WAITING_TRIGGERS
    scheduler.add_job.assert_not_called()


def test_trigger_that_cannot_be_scheduled_does_not_block_the_next(topology_state: None, scheduler: MagicMock) -> None:
    """When the scheduler refuses the job, the trigger fails and a later one is still accepted."""
    scheduler.add_job.side_effect = RuntimeError("scheduler is shut down")
    try:
        with pytest.raises(RuntimeError):
            request_refresh({"process_id": "first"})
    finally:
        scheduler.add_job.side_effect = None

    assert not refresh_module.state.busy
    request_refresh({"process_id": "second"})
    scheduler.add_job.assert_called()


def test_start_refresh_job_runs_at_once_and_then_on_the_interval(topology_state: None, scheduler: MagicMock) -> None:
    """The timer job starts now and repeats every ``topology_refresh_interval`` seconds."""
    start_refresh_job()

    scheduler.add_job.assert_called_once()
    kwargs = scheduler.add_job.call_args.kwargs
    assert kwargs["id"] == "TopologyRefreshJob-timer"
    assert kwargs["trigger"].interval == timedelta(seconds=settings.topology_refresh_interval)
    assert kwargs["next_run_time"] <= current_timestamp()


def test_unchanged_nrm_keeps_the_versions(topology_state: None) -> None:
    """A run that finds nothing new keeps the version, and the content, of both documents."""
    with patch(BACKEND_TOPOLOGY, return_value=[an_stp()]):
        run_job()
        topology_before, nsa_before = stored(TOPOLOGY), stored(NSA)
        run_job()

    assert stored(TOPOLOGY).version == topology_before.version
    assert stored(TOPOLOGY).content == topology_before.content
    assert stored(NSA).version == nsa_before.version


def test_changed_stp_gives_the_topology_a_newer_version(topology_state: None) -> None:
    """A changed STP raises the version of the topology document, even within the same second, not the discovery's."""
    with patch(BACKEND_TOPOLOGY, return_value=[an_stp(vlans="100-200")]):
        run_job()
    topology_before, nsa_before = stored(TOPOLOGY), stored(NSA)

    with patch(BACKEND_TOPOLOGY, return_value=[an_stp(vlans="100-300")]):
        run_job()

    assert stored(TOPOLOGY).version > topology_before.version
    assert stored(TOPOLOGY).expires > topology_before.expires
    assert b"100-300" in stored(TOPOLOGY).content
    assert stored(NSA).version == nsa_before.version


def test_sync_stps_reports_added_changed_and_disabled(topology_state: None) -> None:
    """The result lists the ids of the STP's that were added, changed and disabled."""
    nrm_stps = [
        an_stp("port1", port_id="2d35f97c-7e90-4f2d-bc52-d22d05d972f4", vlans="1779-1799", bandwidth=1000),
        an_stp("port2", port_id="port.id", vlans="1-10", bandwidth=1000),
        an_stp("brand-new"),
        an_stp("other-topology", topology="some-other-topology"),
    ]

    with db_session() as session:
        changes = sync_stps(session, nrm_stps)

    assert changes.added == ["brand-new"]
    assert changes.changed == ["port2"]
    assert sorted(changes.disabled) == ["enni.port1", "enni.port2"]
    with db_session() as session:
        assert session.query(Topology).filter(Topology.stp_id == "other-topology").one_or_none() is None
        assert session.query(Topology).filter(Topology.stp_id == "enni.port1").one().enabled is False


def test_sync_stps_enables_an_stp_that_returns(topology_state: None) -> None:
    """A disabled STP that the NRM reports as enabled again is enabled and counted as changed."""
    with db_session() as session:
        session.query(Topology).filter(Topology.stp_id == "port1").one().enabled = False

    with db_session() as session:
        changes = sync_stps(
            session,
            [an_stp("port1", port_id="2d35f97c-7e90-4f2d-bc52-d22d05d972f4", vlans="1779-1799", bandwidth=1000)],
        )

    assert changes.changed == ["port1"]
    with db_session() as session:
        assert session.query(Topology).filter(Topology.stp_id == "port1").one().enabled is True


@pytest.mark.parametrize(
    ("last_success_age", "started_age", "healthy"),
    [
        pytest.param(10, 1000, True, id="recent-success"),
        pytest.param(settings.topology_refresh_max_age + 5, 1000, False, id="old-success"),
        pytest.param(None, 10, True, id="no-success-yet-but-just-started"),
        pytest.param(None, settings.topology_refresh_max_age + 5, False, id="no-success-since-startup"),
    ],
)
def test_check_topology_uses_the_age_of_the_last_success(
    topology_state: None, last_success_age: int | None, started_age: int, healthy: bool
) -> None:
    """The health check does not call the NRM, it compares the last success with ``topology_refresh_max_age``."""
    now = current_timestamp()
    refresh_module.state.started = now - timedelta(seconds=started_age)
    refresh_module.state.last_success = None if last_success_age is None else now - timedelta(seconds=last_success_age)

    with patch(BACKEND_TOPOLOGY) as topology:
        assert _check_topology() is healthy

    topology.assert_not_called()
