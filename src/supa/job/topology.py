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
"""Refresh the STP's and the NSI documents from the NRM, on a timer and on request."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from threading import Lock
from time import monotonic
from typing import Dict, List, Type
from uuid import uuid4

import structlog
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from supa import settings
from supa.db.model import Topology
from supa.documents.discovery import build_discovery
from supa.documents.store import NSA, TOPOLOGY, DocumentUpdate, update_document
from supa.documents.topology import StpChanges, build_topology, sync_stps
from supa.job.notify import notify_subscribers
from supa.job.shared import Job, NsiException
from supa.util.timestamp import current_timestamp

logger = structlog.get_logger(__name__)


@dataclass
class RefreshState:
    """Which refresh run is active or queued, which triggers wait for it, and when a run last succeeded."""

    lock: Lock = field(default_factory=Lock)
    busy: bool = False
    """A run is active or queued, and takes every waiting trigger."""
    waiting: List[Dict[str, str]] = field(default_factory=list)
    """Triggers that arrived after the active run started to read the NRM."""
    started: datetime = field(default_factory=current_timestamp)
    last_success: datetime | None = None


state = RefreshState()

MAX_WAITING_TRIGGERS = 20
"""Triggers that are kept while a run is active. More add nothing: they share the one extra run."""


def refresh_age() -> timedelta:
    """Return the time since the last successful run, or since startup when none has succeeded yet."""
    return current_timestamp() - (state.last_success or state.started)


def request_refresh(trigger: Dict[str, str]) -> None:
    """Ask for a refresh run as soon as possible and return at once, so a caller never waits for the NRM.

    Triggers that arrive while a run is active or queued share one extra run after it.

    Args:
        trigger: What the caller told about itself, for the log. A run that follows one trigger logs it.
    """
    from supa import scheduler

    with state.lock:
        if len(state.waiting) < MAX_WAITING_TRIGGERS:
            state.waiting.append(trigger)
        if state.busy:
            return
        state.busy = True
    try:
        job = TopologyRefreshJob("trigger")
        scheduler.add_job(job, trigger=job.trigger(), id=job.job_id)
    except Exception:
        with state.lock:
            state.busy = False
        raise


def start_refresh_job() -> None:
    """Schedule the refresh job: a first run at once, then one every ``topology_refresh_interval`` seconds."""
    from supa import scheduler

    job = TopologyRefreshJob("startup")
    scheduler.add_job(
        job,
        trigger=IntervalTrigger(seconds=settings.topology_refresh_interval),
        id=job.job_id,
        next_run_time=current_timestamp(),
        coalesce=True,
    )


class TopologyRefreshJob(Job):
    """Read the STP's from the NRM, update the database and store new versions of the NSI documents."""

    def __init__(self, reason: str = "timer") -> None:
        """Initialize the TopologyRefreshJob.

        Args:
            reason: Why this job runs, for the log: ``startup``, ``timer`` or ``trigger``.
        """
        self.reason = reason
        # The executor counts running instances per job id, and releases the count only after the job returned.
        # A trigger right after a trigger run would share the id, be skipped as `max_instances` and leave `busy` set.
        self._job_id = f"{self.__class__.__name__}-{'trigger-' + uuid4().hex if reason == 'trigger' else 'timer'}"

    def __call__(self) -> None:
        """Run a refresh, then once more as long as triggers arrived during the run.

        A timer run that finds another run active or queued does nothing, the other run does the work.
        """
        with state.lock:
            if self.reason != "trigger":
                if state.busy:
                    logger.debug("skip topology refresh, another run is active", reason=self.reason)
                    return
                state.busy = True
        reason = self.reason
        if self.reason == "startup":
            self.reason = "timer"  # the scheduler runs this instance again on every interval
        try:
            while True:
                with state.lock:
                    triggers, state.waiting = state.waiting, []
                self._refresh(reason, triggers)
                with state.lock:
                    if not state.waiting:
                        state.busy = False
                        return
                reason = "trigger"
        except BaseException:
            with state.lock:
                state.busy = False
            raise

    @staticmethod
    def _refresh(reason: str, triggers: List[Dict[str, str]]) -> None:
        """Perform one refresh and log its outcome. A failure is logged, the next run tries again."""
        log = logger.bind(job="TopologyRefreshJob", reason=reason, triggers=triggers)
        try:
            result = _refresh_once()
        except NsiException as nsi_exception:
            log.warning("topology refresh failed", error=str(nsi_exception))
            return
        except Exception as exception:
            log.exception("topology refresh failed", error=str(exception))
            return
        state.last_success = current_timestamp()
        notify_subscribers(result.updates)  # after the commit: the notification jobs read the stored documents
        log.info(
            "topology refresh",
            stps=result.stp_count,
            nrm_fetch_seconds=result.nrm_fetch_seconds,
            stps_added=result.changes.added,
            stps_changed=result.changes.changed,
            stps_disabled=result.changes.disabled,
            documents_changed=[update.type for update in result.updates if update.content_changed],
        )

    @classmethod
    def recover(cls: Type[TopologyRefreshJob]) -> List[Job]:
        """Recover TopologyRefreshJob's.

        The job is scheduled once at startup, see :func:`start_refresh_job`, so there is nothing to recover.

        Returns:
            Always an empty list.
        """
        return []

    def trigger(self) -> DateTrigger:
        """Run at once, for a trigger."""
        return DateTrigger(run_date=None)

    @property
    def job_id(self) -> str:
        """Uniq name for job instances: one for the timer and a new one for every trigger run."""
        return self._job_id


@dataclass
class RefreshResult:
    """What one refresh run did."""

    stp_count: int
    nrm_fetch_seconds: float
    changes: StpChanges
    updates: List[DocumentUpdate]


def _refresh_once() -> RefreshResult:
    """Read the NRM, update the STP's and store new document versions."""
    from supa.db.session import db_session
    from supa.nrm.backend import backend

    changes = StpChanges()
    nrm_fetch_seconds = 0.0
    if settings.manual_topology:
        nrm_stps = None
    else:
        started = monotonic()
        nrm_stps = backend.topology()
        nrm_fetch_seconds = round(monotonic() - started, 3)
    with db_session() as session:
        if nrm_stps is not None:
            changes = sync_stps(session, nrm_stps)
            session.flush()  # the session does not autoflush, and the documents are built from the table
        stps = session.query(Topology).filter(Topology.enabled).all()
        updates = [
            update_document(session, TOPOLOGY, settings.topology_id, lambda v, e: build_topology(stps, v, e)),
            update_document(session, NSA, settings.nsa_id, build_discovery),
        ]
    return RefreshResult(len(stps), nrm_fetch_seconds, changes, updates)
