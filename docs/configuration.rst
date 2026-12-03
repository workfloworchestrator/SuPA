.. vim:noswapfile:nobackup:nowritebackup:
.. highlight:: console

Configuration
=============

Overview
--------

The SuPA NSI gRPC interface is not (yet) standardised,
and there are not many NSI NSA out there that implement that interface,
that is why SuPA is usually deployed with the transparent NSI SOAP to gRPC proxy PolyNSI,
like is shown in the image below.

.. image:: images/SuPA\ and\ PolyNSI\ setup.png

In this setup it is PolyNSI that faces the NSI uRA,
that is why parts of configuration of the uPA are applied to PolyNSI instead of SuPA itself.
Please refer to the `PolyNSI configuration documentation <https://github.com/workfloworchestrator/PolyNSI/tree/documentation#configuration>`_
for more details.
Note that the discovery and topology documents are directly served by SuPA bypassing PolyNSI.
Only the DDS subscriptions and notifications pass through PolyNSI, see `DDS provider`_.

SuPA currently does not have TLS support,
but PolyNSI does.
If you want to run SuPA on it own and do require TLS,
then you have to put it behind a proxy that supports that,
or deploy SuPA as part of the `nsi-node <https://github.com/BandwidthOnDemand/nsi-node>`_ super chart that uses an Envoy proxy for that reason.

Running
-------

Running SuPA is done by means of the ``supa`` command line utility.
When run without any options it displays help info.
Exactly as it would when run with the ``-h`` or ``--help`` options.
To do anything useful ``supa`` has subcommands.
An example of a subcommand is ``serve`` to start SuPA in server mode::

    % supa serve

The subcommands of ``supa`` also accept options that modify their behaviour.
To get more information about those,
run the subcommands with either ``-h`` or ``--help`` options.
For instance::

    % supa serve --help

Configuration File
------------------

In addition to subcommand options,
``supa`` can be configured by means of a configurations file ``supa.env``.
Where this configuration file should live is dependent on how ``supa`` was installed
(regular or editable pip install).

When you start ``supa`` without any options it will display logging info
stating from what location it read or attempted to read ``supa.env``::

   % supa
   2020-09-10 09:14:19 [info     ] Using env file in source tree. path=/usr/home/guido/devel/surfnet/supa/supa.env

Generally speaking,
anything configurable in ``supa.env`` can be specified on the command with options supplied to the subcommands.

Environment Variables
---------------------

In addition to ``supa.env`` and command line options,
``supa`` will also honor settings by means of environment variables.
Regarding precedence:
command line options take precedence over environment variables,
that in turn,
take precedence over settings in ``supa.env``.
The following examples all achieve the same thing,
namely running the ``serve`` subcommand with 8 workers.

Using a command line option
(mind the dashes in option names instead of underscores)::

    % supa serve --max-workers=8

Using an environment variable
(mind the underscores in environment variable names instead of dashes)::

    % grpc_max_workers=8 supa serve

Using a setting in ``supa.env``
(set ``grpc_max_workers`` from ``6`` to ``8``)::

    % sed -i '' 's/^#\(grpc_max_workers=\)6$/\18/' supa.env
    % supa serve

.. note::

    The ``sed`` command is not how one would normally change the number of workers in ``supa.env``.
    However, for documentation purposes
    it helps to have something that can be executed by copy and pasting.

options
-------

Global
......

The following global options are available:

  --log-level TEXT                Log level (DEBUG, INFO, WARNING, ERROR,
                                  CRITICAL)  [default: INFO]
  --database-file PATH            Location of the SQLlite database file (deprecated)
  --database-uri URI              database URI, support for `postgresql` and `sqlite` scheme

Subcommand serve
................

The ``serve`` subcommand is used to start SuPA in server mode.
The following configuration options,
through command line options,
`supa.env` configuration file,
or environment variables,
are available:

  --grpc-server-max-workers INTEGER
                                  Maximum number of workers to serve gRPC
                                  requests.  [default: 8]
  --grpc-server-insecure-host TEXT
                                  GRPC server host to listen on.  [default:
                                  localhost]
  --grpc-server-insecure-port TEXT
                                  GRPC server port to listen on.  [default:
                                  50051]
  --grpc-client-insecure-host TEXT
                                  Host that PolyNSI listens on.  [default:
                                  localhost]
  --grpc-client-insecure-port TEXT
                                  Port that PolyNSI listens on.  [default:
                                  9090]
  --document-server-host TEXT     Host that the document server listens on.
                                  [default: localhost]
  --document-server-port INTEGER  Port that the document server listens on.
                                  [default: 4321]
  --dds-provider-enabled          Serve the discovery gRPC calls of PolyNSI
                                  and notify DDS subscribers of changed
                                  documents.
  --refresh-server-enabled        Start the server that accepts POST /refresh,
                                  to refresh the topology on request.
  --refresh-server-host TEXT      Host that the refresh server listens on.
                                  [default: localhost]
  --refresh-server-port INTEGER   Port that the refresh server listens on.
                                  [default: 4322]
  --scheduler-max-workers INTEGER
                                  Maximum number of workers to execute
                                  scheduler jobs.  [default: 12]
  --org-id TEXT                   The Organization ID of SuPA.  [default:
                                  example.domain:2001]
  --topology TEXT                 Name of the topology SuPA is responsible
                                  for.  [default: topology]
  --nsa-designator TEXT           The NSA designator.  [default: nsa:supa]
  --manual-topology               Use SuPA CLI to manually administrate
                                  topology.
  --reserve-timeout INTEGER       Reserve timeout in seconds.  [default: 120]
  --backend TEXT                  Name of backend module.
  --nsa-host TEXT                 Name of the host where SuPA is exposed on.
                                  [default: localhost]
  --nsa-port TEXT                 Port where SuPA is exposed on.  [default:
                                  8080]
  --nsa-name TEXT                 Descriptive name for this uPA.  [default:
                                  example.domain uPA]
  --nsa-scheme TEXT               URL scheme of the exposed service.
                                  [default: http]
  --nsa-provider-path TEXT        Path of the NSI provider endpoint.
                                  [default: /provider]
  --nsa-topology-path TEXT        Path of the NSI topology endpoint.
                                  [default: /topology]
  --nsa-discovery-path TEXT       Path of the NSI discovery endpoint.
                                  [default: /discovery]
  --nsa-owner-timestamp TEXT      Timestamp when the owner information was
                                  last change.  [default: 19700101T000000Z]
  --nsa-owner-firstname TEXT      Firstname of the owner of this uPA.
                                  [default: Firstname]
  --nsa-owner-lastname TEXT       Lastname of the owner of this uPA.
                                  [default: Lastname]
  --nsa-latitude TEXT             Latitude of this uPA.  [default: -0.374350]
  --nsa-longitude TEXT            Longitude of this uPA.  [default:
                                  -159.996719]
  --topology-name TEXT            Descriptive name for the exposed topology.
                                  [default: example.domain topology]
  --topology-freshness INTEGER    Deprecated and ignored, see
                                  --topology-refresh-interval.  [default: 60]
  --topology-refresh-interval INTEGER
                                  Number of seconds between two runs of the
                                  job that reads the topology from the
                                  backend.  [default: 60]
  --topology-refresh-max-age INTEGER
                                  Number of seconds without a successful
                                  topology refresh after which the health
                                  check fails.  [default: 180]
  --document-reissue-interval INTEGER
                                  Number of seconds after which an unchanged
                                  topology or discovery document gets a new
                                  version.  [default: 86400]
  --document-lifetime INTEGER     Number of seconds from the version of a
                                  topology or discovery document to its
                                  expiry.  [default: 604800]
  --healthcheck-with-topology     Fail the SuPA health check when no topology
                                  refresh has succeeded within
                                  --topology-refresh-max-age.
  --backend-health-check-interval INTEGER
                                  The interval between health checks of all
                                  active connections in the NRM.  [default:
                                  60]

The ``refresh_token`` setting has no command line option, so that it does not show up in the process list.

Topology refresh
................

A job reads the STPs from the backend at startup and then every ``topology_refresh_interval`` seconds,
updates the STP administration
and stores the topology and discovery documents in the database.
The ``/topology`` and ``/discovery`` endpoints serve these stored documents and never call the backend.
Until the first run has stored them they answer ``503``.
With ``--manual-topology`` the job does not call the backend and builds the documents from the STP administration,
so an STP changed with the ``stp`` subcommand shows up within one interval.

The ``version`` of a document is the time of its last change, with a resolution of one second.
It changes only when the content changes,
or once per ``document_reissue_interval`` to move the expiry of an unchanged document,
and it never decreases.
The expiry is ``document_lifetime`` after the version.
Keep ``document_lifetime`` well above ``document_reissue_interval``,
as an expired document makes the domain disappear from path finding;
``supa serve`` refuses to start when it is not above it.
The endpoints send ``Last-Modified`` and answer ``304`` when ``If-Modified-Since`` is not older than the version.

With ``--healthcheck-with-topology`` the ``/healthcheck`` endpoint fails
when no run has succeeded within ``topology_refresh_max_age`` seconds.

To make a change in the NRM visible without waiting for the interval,
the NRM can send ``POST /refresh`` to the refresh server,
which is off by default (``refresh_server_enabled``) and has its own host and port.
It is a separate server so that it can stay out of reach of the routes that expose the document server.
The optional JSON body ``{"process_id": "<uuid>", "subscription_id": "<uuid>", "topology": "<name>"}``
is only used for the log.
SuPA answers ``202`` at once and refreshes in the background.
Requests that arrive during a refresh share one more run after it.
When ``refresh_token`` is set, the request needs the header ``Authorization: Bearer <refresh_token>``.

DDS provider
............

A DDS that lists SuPA as a peer of type ``application/vnd.ogf.nsi.dds.v1+xml`` learns about a changed document
from a notification, instead of polling for it.
PolyNSI offers the DDS REST API for that and keeps no state;
SuPA stores the subscriptions and decides when to notify.
The function is off by default (``dds_provider_enabled``); while it is off,
the discovery RPCs that PolyNSI calls answer ``UNIMPLEMENTED`` and nothing is sent.

- ``GetDocument`` returns the stored topology or discovery document, as the refresh job wrote it.
- ``AddSubscription``, ``ListSubscriptions``, ``GetSubscription`` and ``DeleteSubscription`` manage
  the subscriptions in the ``dds_subscription`` table.
  A list holds only the subscriptions of the requester that asks, as nsi-dds deletes every other id in it.
- Five seconds after a subscription was added, SuPA sends it all documents (event ``NEW``).
  nsi-dds stores a subscription only after it has read the answer, and refuses a notification that arrives earlier.
- Every time the refresh job stores a new version of a document, SuPA sends each subscription the changed
  documents (event ``UPDATED``). That includes the daily reissue.
- PolyNSI delivers the notification and reports the HTTP status.
  Any status except ``202``, ``0`` for no answer included, deletes the subscription;
  nsi-dds subscribes again within its subscription audit and then receives everything.
  When PolyNSI itself cannot be reached, the subscription stays and the notification is retried after
  5 s, 30 s and 2 min, with the document versions that are stored by then.
  When the last retry fails the subscription is deleted too, so that nsi-dds subscribes again and receives all
  documents: a later notification carries only the documents that changed then.
- A delivered notification is logged at ``INFO``, a refused or retried one at ``WARNING``, with the subscription,
  the callback, and the type, id and version of every document,
  so that a version can be followed from the refresh job to the DDS.
- A notification that is lost in a restart is made up for at startup, for subscriptions of the last few minutes.

Subcommand stp
..............

Normally the topology interface of the backend is used to automatically keep the STP administration up to date,
see the section on backends for more information.
This can be disabled by starting supa as follows: ``supa serve --manual-topology``,
then the ``stp`` subcommand is used to administrate the STPs this uPA is responsible for.
When an STP is disabled it remains in the administration
but is not exposed in the topology document anymore.

.. note::

    Once an STP was part of a reservation it cannot be removed from the administration,
    it can only be disabled to prevent it to be exposed in the topology document.

add
```

The ``stp add`` subcommand accepts the following options:

  --stp-id TEXT           Uniq ID of the STP.  [required]
  --port-id TEXT          ID of the corresponding port.  [required]
  --vlans TEXT            VLANs part of this STP.  [required]
  --description TEXT      STP description.
  --is-alias-in TEXT      Inbound STP ID from connected topology.
  --is-alias-out TEXT     Outbound STP ID to connected topology.
  --bandwidth INTEGER     Available bandwidth for this STP in Mbps.
                          [required]
  --enabled / --disabled  [default: enabled]

modify
``````

The ``stp modify`` subcommand accepts the following options:

  --stp-id TEXT         Uniq ID of the STP.  [required]
  --port-id TEXT        ID of the corresponding port.
  --vlans TEXT          VLANs part of this STP.
  --description TEXT    STP description.
  --is-alias-in TEXT    Inbound STP ID from connected topology.
  --is-alias-out TEXT   Outbound STP ID to connected topology.
  --bandwidth INTEGER   Available bandwidth for this STP in Mbps.

delete
``````

The ``stp delete`` subcommand accepts the following options:

  --stp-id TEXT
                          STP id to be deleted from topology.  [required]

enable
``````

The ``stp enable`` subcommand accepts the following options:

  --stp-id TEXT
                          STP id to be enabled.  [required]

disable
```````

The ``stp disable`` subcommand accepts the following options:

  --stp-id TEXT
                          STP id to be disabled.  [required]

list
````

The ``stp list`` subcommand accepts the following options:

  --only [enabled|disabled]
                           Limit list of ports [default: list all]

Subcommand reservation
......................

list
````

The ``reservation list`` subcommand accepts the following options:

  --only [current|past]
                                  Limit list of reservations [default: list
                                  all]
  --order-by [start_time|end_time]
                                  Order reservations  [default: start_time]

Subcommand connection
.....................

list
````

The ``connection list`` subcommand accepts the following options:

  --only [current|past]
                                  Limit list of connections [default: list
                                  all]
  --order-by [start_time|end_time]
                                  Order connections  [default: start_time]
