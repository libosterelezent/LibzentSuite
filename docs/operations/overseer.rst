The Overseer
============

The Overseer is the suite's monitoring service: it watches the health
of every core component, classifies security-relevant events, keeps a
bounded telemetry trail, and records structured incidents. It observes
— it never remediates, never enforces, and never replaces the
AccessManager, the credential service, or any gate.

It boots with the framework (constructed before any manager, its
evaluation worker starting right after the scheduler), monitors eight
components — ``database``, ``bus``, ``limiter``, ``scheduler``,
``plugin_manager``, ``account_manager``, ``workspace_service``,
``task_runtime`` — and publishes every health change on the event bus
as ``ComponentHealthChanged``. Chain execution stays explicitly out of
scope; the Task Runtime is the eighth component, observed through its
read-only health source (the runner's ``health_source`` snapshot, the
task-runner addendum's section 14).

Health states
-------------

Each component carries one of five states: ``unknown`` (registered,
never assessed — a birth state, never a verdict), ``healthy``,
``degraded`` (working, but failing or under pressure), ``unavailable``,
and ``failed``. Assessments are dependency-aware and worst-wins: a
component is at least as unhealthy as its most severe dependency (an
unassessed dependency never degrades its dependent).

The classification is deliberately simple and documented in one place
per domain: supervisor death fails the account manager (an unmanaged
account); any account failure, scheduler queue pressure at CRITICAL,
dangerous rate-policy configurations, event-bus losses, or database
write failures degrade the owning component. For ``task_runtime``: a
stalled persistence writer (the fail-closed latch) or accepting work
without dispatching fails the component; queue pressure, the
persistence queue approaching its bound, repeated admission refusals,
or blocked schedules degrade it; an intentional stop is
``unavailable``, never a fault.

Counters are delta-assessed against the previous pass's snapshot: the
FIRST bus and database assessment of a process establishes the baseline
and reports healthy, so losses or write failures recorded before that
pass do not degrade health unless a new one occurs afterward — the
baseline is the floor, never a verdict.

Incidents
---------

A failure TRANSITION (not a level — a component that stays degraded
opens one incident) records a structured incident: a stable numeric id
(the AUTOINCREMENT rowid — pruning never reuses a retired id), severity
(``info``/``low``/``medium``/``high``/``critical`` — one ladder shared
by health and security findings), category, affected component and
account, correlation ids, evidence references (row ids, never row
content), and an append-only transition trail (opened → acknowledged →
resolved; each step at most once, duplicates are no-ops).

Retention is keep-newest and configurable: ``Database(...,
incident_keep=5000)`` and ``Database(..., telemetry_keep=20000)`` bound
the two stores (the same constructor-knob pattern as ``audit_keep`` and
``log_keep``).

Boot security audit findings (loose file permissions, a master key that
cannot decrypt stored credentials) persist as incidents too — a
boot-time misconfiguration is queryable, not just scrolled past.

Telemetry
---------

The telemetry pipeline has two lanes with deliberately different
backpressure contracts:

* ordinary records ride a bounded queue (drops above the cap are
  counted AND marked — a loss marker lands in the persisted trail);
* critical security records (severity ``high``/``critical``) ride a
  small lane that NEVER silently drops: at capacity the caller sees
  ``TelemetryOverflow``, and records that cannot be written within the
  shutdown budget are counted and reported, never lost quietly.

Security monitoring
-------------------

The security monitor is observation only. It classifies account auth
failures using the account manager's own status verdict
(``invalid_credential``/``missing_credential``), flags identity drift
(an account's Discord user id changed under it — a token swap), and
persists the boot audit findings. Permission denials are not classified
yet: the command gate refuses invokers inside the Discord adapter and
publishes no bus event.

ControlAPI verbs
----------------

Operational access goes through ControlAPI (never the Overseer's
internals):

- ``overseer_status()`` — the suite health summary: worst effective
  state, per-state counts, worker pulse, incident tallies, telemetry
  loss counters.
- ``overseer_components()`` — every component's status (own + effective
  health, reason, dependencies).
- ``overseer_incidents(...)`` — the newest incidents, filters AND-ed
  (status/severity/component_id/category/account).
- ``overseer_incident_ack(id, surface=...)`` /
  ``overseer_incident_resolve(id, surface=..., note=...)`` — the two
  mutations, audit-attributed to the calling surface
  (``mgmt:overseer-incident-*`` rows).
- ``status()`` — the overview carries one suite-health line
  (``health``/``components``/``incidents_open``, which reads ``None``
  when the tally could not be read; the line itself is ``None`` on
  stacks built without monitoring).

On stacks constructed without an Overseer the Overseer-specific verbs
above raise ``RuntimeError("overseer is not configured on this
api")``; ``status()`` still answers, with ``None`` as its health line.

Shutdown order
--------------

``Framework.shutdown()`` stops the evaluation worker AFTER the bus tail
drain (the worker observes the shutdown's own events) and BEFORE log
persistence — the worker's stop first makes one bounded attempt to
persist the deferred incidents (the retry queue's last writer: what
cannot be written is counted and reported; a shutdown interrupted
mid-drain abandons the re-queued remainder with the same report —
teardown continues and the database still closes); the telemetry
drains stop
in the persistence block, strictly BEFORE the database closes. Every
stop is bounded.
