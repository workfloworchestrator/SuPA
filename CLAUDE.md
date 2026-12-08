# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

SuPA (SURF ultimate Provider Agent) implements the NSI Connection Service v2.1 protocol via gRPC for managing network circuit reservations across federated R&E network providers. It uses a PolyNSI companion project as a SOAP-to-gRPC proxy rather than implementing SOAP directly.

## Common Commands

```bash
# Setup
uv sync --link-mode=copy --dev        # Install dependencies
pre-commit install                      # Enable git hooks

# Linting & formatting
uv run ruff format src/supa tests
uv run ruff check src/supa tests
uv run mypy src/supa
uv run mypy tests                       # Run separately from src

# Testing
uv run pytest tests                     # All tests
uv run pytest tests/path/test_file.py::test_name  # Single test
uv run pytest --cov-report term-missing --cov=src tests  # With coverage
TEST_DATABASE_URI=postgresql://localhost/supa-test uv run pytest tests  # On PostgreSQL; drops and recreates that database

# Run the application
uv run supa serve

# Regenerate protobuf/gRPC Python code from .proto files.
# grpcio-tools is a build-time-only dependency, so run it in an isolated env rather than the project venv,
# at the version pinned in [build-system].requires:
uv run --isolated --no-project --with grpcio-tools==1.84.0 --with mypy-protobuf --with setuptools \
  python src/supa/buildtools/backend.py

# Build documentation
uv sync --link-mode=copy --group dev --group doc
make -C docs html
```

## Architecture

### Core Flow

gRPC requests arrive at `connection/provider/server.py`, which schedules background jobs (`job/`) via APScheduler. Jobs execute state machine transitions (`connection/fsm.py`) and persist state to the database (`db/model.py`). Callbacks to the requesting NSA go through `connection/requester.py`.

### State Machines

Four FSMs in `connection/fsm.py` govern each connection's lifecycle, all inheriting from `SuPAStateMachine`:
- **ReservationStateMachine** — reserve, commit, abort, timeout
- **ProvisionStateMachine** — provision, release
- **LifecycleStateMachine** — create, terminate, endtime, failed
- **DataPlaneStateMachine** — activate, deactivate, auto-start/end, health checks

### Terminate contract

A terminate that fails in the NRM leaves the reservation `Terminating`. A new terminate for it is
accepted and re-runs `TerminateJob`, at most one queued or running per connection, so a requester
can retry. That relies on every backend's `terminate` being idempotent: `ciena8190` treats a circuit
that is no longer on the device as already deleted. Terminate of a `Terminated` reservation stays
`InvalidTransition` (00201) with a `lifecycleState` variable, and of an unknown connection id
`ReservationNonExistent` (00203); an aggregator can read both as "nothing left to terminate", so
keep them, and their tests in `test_server.py`, as they are.

### Repeated requests

A request that repeats an earlier one, with the same correlation ID, request kind and message (compared
field by field, `_find_repeat`, NSI CS 2.1 paragraph 7.1.3), is acknowledged as before, not processed again
and not checked against the schedule again. `ResendResultJob` sends the stored result again once the
original has one. A repeated query runs again and is registered once, because its reply is not stored. The
same correlation ID on a different message stays `MissingParameter` (00101). Work that is to be done again,
such as a second terminate after a failed one, needs a new correlation ID. Identical requests that arrive at
the same moment can both pass `_find_repeat`; the second then fails to register.

### Activate contract

Once the NRM holds the circuit, a backend's `activate` must return its id and not raise.
`ActivateFailed` is final and stores no circuit id, and terminate only deactivates `Activated` or
`AutoEnd`, so a circuit created by a failed activate stays in the NRM until someone removes it by hand.
`wfo` and `ciena8190` follow this; the other backends have not been checked against it.

`wfo` polls the workflow process with a deadline and retries a failed poll; `GIVE_UP_STATUSES` are the
statuses that end a wait. A wait that gives up leaves a live process in the orchestrator: a create can
still produce a circuit SuPA does not know, and a terminate can still complete after SuPA recorded
`DeactivateFailed`. The log line carries the process id. The `modify_note` wait is capped at
`NOTE_TIMEOUT` and its failure swallowed.

A start POST that times out waiting for the answer may also have created a process: the orchestrator
commits it before it answers, with a server-side id and no idempotency key. `_start_process` logs `the
process may exist` with the workflow, reporter (`created_by`) and POST time. Other lost answers, such
as a reset connection or a gateway error, are not logged.

### Network Resource Manager Backends

Pluggable backends in `nrm/backends/` implement `nrm/backend.py:BaseBackend`. Available: `example` (reference), `wfo`, `ciena8190`, `nso`. Selected via `backend` setting in `supa.env`.

The backend is one instance shared by every job thread. Bind per-call log context with
`structlog.contextvars.bound_contextvars`, never with `self.log = self.log.bind(...)`: that rebinding
kept each call's fields on the shared logger, so later lines carried another call's `primitive` and
`subscription_id`.

`wfo` talks to any orchestrator-core Workflow Orchestrator: workflows and domain models over REST, subscription lookups (STP list by product tag, circuit status for the health check) over GraphQL. Do not use `/api/subscriptions/search` for lookups: it reads the `subscriptions_search` materialized view, whose refresh core throttles to once per 120 s, so a subscription that went active within that window stays indexed as `provisioning` until the next write. Everything except the create form (`_create_form`) and the STP mapping (`_stp_from_domain_model`) is product-agnostic; site-specific products subclass those two methods in a module on `PYTHONPATH`. Its settings live in `wfo.env` with a `wfo_` env prefix. Its `modify_note` step is best-effort, per the activate contract. It caches the OIDC access token (not when `expires_in` is missing), without a lock; a 401 for a cached token drops it and retries the request once.

`ciena8190` talks NETCONF through one session and one candidate datastore (the running datastore when the device lacks `:candidate`), shared by every job thread. `activate`, `deactivate` and `terminate` hold `self._lock` for their whole run (`_serialized`): a failed edit of one connection discards the pending edits of another, whose commit then succeeds empty. `_call` runs every operation. An rpc-error leaves the session as it is; any other failure drops it, and `TimeoutExpiredError` is not a `TransportError`. A dropped session is closed in a daemon thread, as ncclient's close can block, and a new one is opened only by the first call of a primitive, never in the middle of its edits, and discards the candidate datastore. The first call of `activate`, `deactivate` and `terminate` is a read, retried once on a new session: it finds a dead session before the first edit, which would otherwise end in the final `ActivateFailed`. `_get_circuit` finds a circuit by the port and VLAN of its two flow points, whatever the names. A flow point at one end is never enough, as it may belong to another circuit that uses the port and VLAN, so a circuit that a failed terminate left in part is found by the name that `activate` gives its forwarding domain and classifiers. A flow point with other than one classifier is someone else's. A circuit that is not on the device counts as gone, so `deactivate` and `terminate` succeed; a device that cannot be read fails them. A forwarding domain that connects the two ends, or has that name, but is no circuit as `activate` creates it (someone added a flow point or a classifier) raises: neither touching it nor calling it gone is safe. The names come from the topology, which is read only for a circuit that is not whole, and a topology that cannot be read means no names, not a failure. Terminate without a circuit id still does not contact the device. `activate` of a circuit that is whole and enabled makes no edit and returns a new uuid4 (`ActivateJob.recover` runs it again, and `connections.circuit_id` is unique, so never an id derived from the route); a circuit that someone changed fails it. A failed `activate` reads the device again with `rpc_timeout`, as a commit that timed out may still be running (`_patient_reads`), and follows the activate contract: a circuit that is there after all, whole and enabled, gives an id and a warning; otherwise it deletes only the objects that the first read did not have, no classifier that another flow point uses, and raises. A device that cannot be read then is logged as "the circuit may exist" and the circuit stays; so does a commit that lands after that read. `health_check` finds the circuit as the other primitives do: it is down when absent, incomplete or with a flow point disabled, and unhealthy only after `health_check_misses` (3) checks in a row, as unhealthy ends the connection for good. A device that cannot be read, a busy lock (waited for 5 s) and a changed circuit raise and count nothing; deactivate and terminate reset the count. One read of the device, kept for 10 s or half of `backend_health_check_interval`, so that two rounds never share one, serves all checks of a round, a failed read too; every primitive drops it. Settings: `rpc_timeout` (60 s) for a request that changes the device, `read_timeout` (12 s) for a read or a discard, `health_check_misses` (3), connecting waits 5 s. The lock has no timeout, as a failed `deactivate` is final: a device that accepts the connection but does not answer holds it for about 30 s per primitive (a read, a new session, a read or discard), and the primitives queued behind it keep their scheduler workers (12) that long; a failed `activate` adds up to `rpc_timeout` for the read that settles it. SuPA assumes it is the only writer of the candidate datastore: a new session discards it, and a commit commits whatever is pending. Not tested on a device: whether it offers `:candidate`, whether its candidate datastore outlives a session, what it does with a commit whose session was dropped, whether a read after a commit that timed out sees the committed state, and whether a disabled flow point carries no traffic (the health check assumes it does not).

### Custom Build Backend

`src/supa/buildtools/backend.py` implements PEP 517/518 hooks that auto-compile `.proto` files (in `protos/`) to Python (in `grpc_nsi/`) using `grpc_tools.protoc` and post-processes imports. `grpcio-tools` lives only in `[build-system].requires` (the isolated build env), not in the runtime/dev dependencies. Keep it at the same version as the runtime `grpcio`: the generated `*_pb2_grpc.py` code raises at import when `grpcio` is older than the `grpcio-tools` that generated it.

### Configuration

Pydantic Settings class in `src/supa/__init__.py` with precedence: CLI args > env vars > `supa.env` > defaults. Key settings: database URI, gRPC host/port, backend selection, NSA identity.

### Database

SQLAlchemy ORM with composite/natural keys. Default SQLite (WAL mode), optional PostgreSQL via `database_uri`, through psycopg 3 (SQLAlchemy 2.1's default driver for `postgresql://`). CI runs the unit tests on both. Core chain: Connection -> Reservation (1:N) -> Request -> Schedule, plus P2PCriteria, Topology, STP tables.

### Web Server

CherryPy serves NSI Discovery and Topology XML documents on a separate HTTP port from the gRPC server.
The endpoints only read the `document` table, they never call the NRM; `/healthcheck` neither.

### Topology refresh

`TopologyRefreshJob` (`job/topology.py`) runs at startup (`start_refresh_job`, called from `serve`, not from
`init_app`, so tests do not start it) and every `topology_refresh_interval`. One run reads
`backend.topology()` (skipped with `manual_topology`), syncs the `topology` table (`sync_stps`) and stores
new versions of both documents (`documents/store.py:update_document`).

- Concurrency: `state.busy` means a run is active or queued; `state.waiting` holds the triggers that arrived
  after it started. A run loops until nothing waits, so triggers during a run give exactly one more run. A timer
  run that finds `busy` returns. Exceptions are logged and swallowed, only a `BaseException` escapes, after
  clearing `busy`. Every trigger job has its own job id: the executor counts instances per id and releases the
  count only after the job returned, so a shared id lets a quick second trigger be skipped silently
  (`max_instances=1`, logged at a level SuPA silences) while `busy` stays set and no run happens again.
- Versions: the hash covers the document built with `EPOCH` as version and expiry. A new version is `now` when
  the hash changed or the stored one is older than `document_reissue_interval`, and at least stored + 1 s.
  nsi-dds replaces a document only for a strictly greater version and deletes it at expiry, so never let a
  version go down or the expiry lapse. The discovery document includes `startTime` and `softwareVersion`, so it
  changes at every restart. `build_topology` sorts STPs by id; unsorted PostgreSQL row order would change the hash.
- `POST /refresh` (`documents/refresh.py`) is a separate cheroot server on its own tree and port, enabled by
  `refresh_server_enabled`. Keep it off the paths that deployments route publicly (`/topology`, `/discovery`).
  It answers 202 and calls `request_refresh`, never the NRM. Its body is optional, capped at 4 KB and used for
  the log only. Created in `serve`, because `supa.documents` reads settings at import, before CLI options apply.

### DDS provider

With `dds_provider_enabled` (default off) SuPA is a provider-only DDS peer: nsi-dds subscribes to it and gets a
notification when a document changes, so it need not poll. PolyNSI is stateless and only carries the HTTP side.
`discovery.proto` has two services and its copy in PolyNSI must stay byte-identical.

- `DiscoveryProvider` (`documents/provider.py`, implemented by SuPA, registered next to `ConnectionProvider`
  only when the setting is on, otherwise gRPC answers `UNIMPLEMENTED` itself): `GetDocument` reads the `document`
  table, never the NRM; the subscription RPCs use `dds_subscription`. `ListSubscriptions` must filter by
  requester: nsi-dds deletes every other id in the list. `documents/message.py` converts rows to proto messages.
- `DiscoveryRequester.Notify` (`job/notify.py`, implemented by PolyNSI): one `NotifyDdsJob` per subscription, so a
  slow DDS holds up neither the others nor the refresh run. `notify_subscribers` is called by the refresh job
  after the commit, for the documents whose version changed (reissues included), event `UPDATED`.
  `AddSubscription` schedules all documents as `NEW` after `INITIAL_NOTIFY_DELAY` (5 s): nsi-dds stores the
  subscription only after it parsed the answer and answers an earlier notification with `404`.
- The job reads the stored documents when it runs, so a retry sends the newest version. A status other than 202
  (0 = no HTTP answer) deletes the subscription; nsi-dds subscribes again within its audit. A gRPC error keeps
  it and retries after `RETRY_DELAYS`; when the last retry fails the subscription is deleted too, because a later
  notification carries only what changed then and the DDS would miss the lost documents until the next reissue.
  The jobs run on their own `notify` executor (`Job.executor`, 4 workers), so a PolyNSI that does not answer
  cannot take the workers of the connection jobs. The job logs its own failures: the
  scheduler's error listener cannot describe a plain exception. A pending job is lost at a restart; `recover`
  sends all documents again to subscriptions of the last `INITIAL_NOTIFY_DELAY` + `RETRY_DELAYS` seconds, older
  ones are notified of the restart by the discovery version that SuPA stores at startup.
- `notify_subscribers` skips a subscription younger than `INITIAL_NOTIFY_DELAY`: nsi-dds may not have stored it
  yet (`404` would delete it), and its first notification reads the stored documents when it runs.
- A document without id, nsa, type, version or expiry is left out: nsi-dds answers `500` to the whole
  notification for it.
- Logs: never bind a field called `event` to a structlog logger, it is the message key and overwrites it.

## Versioning

The version is the git tag; never edit it. `pyproject.toml` is `dynamic = ["version"]` with
setuptools-scm, so a tag builds `0.5.2` and any other commit builds `0.5.3.dev<n>+g<sha>`. The
container build has no `.git`, so `build-push-container.yml` resolves the version on the runner and
passes `--build-arg VERSION`, which the `Dockerfile` exports as
`SETUPTOOLS_SCM_PRETEND_VERSION_FOR_SUPA`. Omitting it fails the build by design. `uv.lock` records
the project as `(dynamic)` and so does not churn per commit.

`CHANGELOG.md` follows Keep a Changelog. Add notable changes under `[Unreleased]`; before tagging, move
them under a new `## [x.y.z] - date` heading and update the compare links at the bottom.

## Dependency cooldown

`exclude-newer = "8 days"` in `pyproject.toml` and `minimumReleaseAge` in `.github/renovate.json`
must stay equal. uv enforces the cooldown on indirect dependencies, which Renovate cannot. An urgent
fix younger than that needs a temporary `exclude-newer-package = { <pkg> = false }`. Lock file
maintenance sets `minimumReleaseAge` to `null`: it has no release timestamp, so Renovate would keep
`renovate/stability-days` pending forever and never automerge it.

## Code Style

- **Line length**: 120 characters
- **Type hints**: Required on all function signatures (mypy strict)
- **Docstrings**: Google style (enforced by ruff D rules)
- **Ruff rules**: A, B, C4, D, E, F, G, I, ISC, S, T20, W
- **Pre-commit mypy** excludes `tests/` and `src/supa/nrm/backends/nso_service_model/`
- Generated code in `grpc_nsi/` has relaxed mypy rules — don't manually edit these files
