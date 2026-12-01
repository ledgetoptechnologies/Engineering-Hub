# Infrastructure registry source contract

`engineering_hub.infrastructure` supplies a standalone, dedicated SQLite ledger,
composed optionally at application startup with capability-gated HTTP, MCP and dashboard adapters.
Adding the module does not provision access, import inventory, probe machines or
change existing Cloudflare policies. Production still lacks project-only human
access; adding a collaborator to its global allowlist would not isolate them.

## Facts, observations and maintenance

Device IDs are stable lowercase slugs, independent of IP addresses. A device has
a display name, declared hostname (nullable), IP literals, optional explicit
network/VLAN, role, retirement state and revision. There are at most 256 devices,
including retired records. Unknown addresses stay empty and unknown network facts
stay null; a VLAN is not inferred from an IP octet. Updates use revision CAS.
Retirement does not erase device history.

Probe observations are separate from declared facts. Each stable probe ID has a
source label, authenticated reporting principal, actual observation/expiry times
and the registry's recording time. Future, equal or older observations for that
same probe are rejected. Missing or malformed provenance is unknown; expiry
becomes stale without changing stored timestamps. Independent probes do not
overwrite each other. A successful exporter check is not evidence of PC power,
application health or agent readiness.

Retain the newest 16 observations per probe and at most 16 probe IDs per device.
Insertion and removal of only that probe's excess older rows share a transaction.
This rolling telemetry history does not delete maintenance or idempotency records.

Maintenance records use the authenticated actor, reason, recording time and an
optional expected end. One record may be open per device. The same actor/request
key and exact payload returns its original result; changed payload conflicts.
Resolution is explicit with revision CAS, actor, time and explanation. Neither
elapsed expected time nor a successful probe resolves it automatically. Reasons
and explanations are bounded plain text with newlines; rendering must be inert.

Maintenance and audit caps fail closed rather than silently dropping evidence.
The event budget reserves space to resolve an already-open maintenance entry.
History reads are bounded to 50 and report truncation. Long-term evidence
compaction/export requires a separately specified retention contract.

## Authority and integration boundary

Trusted adapters construct a typed human/agent principal from real authentication;
request bodies cannot establish identity. Every operation requires an explicit
read capability. Device editing additionally requires a human device-write grant;
maintenance and observation reporting have separate grants. Unknown principal
kinds and unlisted identities are denied. No actual grants are created here.

The constructor takes ownership of an idle, dedicated SQLite connection. It
rejects foreign/incomplete schemas, temporary objects and attached databases
before initialization. Do not pass a HubRepository connection: future shared
ledger integration must use its writer-fenced transactions instead of bypassing
them. Any connection factory used across threads must select SQLite's appropriate
threading configuration; the registry lock alone does not change that setting.

The adapters enforce the same default-deny capability on every
HTTP and MCP list/read/write route, require human CSRF for mutations, and expose
caller-specific UI capabilities. Client/project-only collaborators must not
inherit global infrastructure access. UI hiding is not authorization. Default
configuration may use the application's explicitly configured owner defaults
when no operator file exists. Explicit operator settings and disables retain
precedence. See [discovered machine metrics](discovered-machine-metrics.md) for
the separate owner/internal-agent metrics policy and installation classification.

The UI shows declared facts, each probe's age/source and the maintenance journal,
with manual refresh and existing event invalidation. It ages observations locally
and never manufactures a new last-seen timestamp from a cached read. Invalidation
uses only a generic refresh event; device details and reasons do not enter the
global Hub event payload.

## Optional startup settings and storage

The existing state mount is sufficient. Place `infrastructure.json` beside the Hub
database; no Compose changes, new token or Cloudflare setting is needed. The file
is bounded to 16 KiB and uses this closed schema (identities below are examples):

```json
{"schema_version":1,"enabled":true,"principals":[
  {"kind":"human","identity":"human:42","capabilities":["read","device_write","maintenance_write"]},
  {"kind":"agent","identity":"hermes","capabilities":["read","maintenance_write","probe_write"]}
]}
```

Use the actual authenticated human identity, never a guessed email or display name.
Every writer also needs `read`. Agents cannot receive `device_write`. Unlisted
callers have no access; being signed into another project grants nothing here.
Settings are read on startup, with no automatic credential or grant provisioning.
On Linux the regular, single-link configuration file must be root/current-user
owned and not group/other writable. Keep the mounted state paths stable while live.

Missing or disabled settings create no inventory directory/database. Valid enabled
settings create a private `infrastructure/` directory and dedicated `inventory.sqlite3`
under that state root (0700/0600 on Linux). A lifetime owner lock prevents a second
module writer. Foreign schemas, symlinks, changed live storage identity and existing
SQLite journal/WAL/SHM files fail closed. Existing journals require reviewed recovery;
the module does not delete them or silently adopt another writer's database.
Invalid optional settings leave the rest of Hub running with infrastructure unavailable.

Five MCP tools expose list/get, maintenance open/resolve and probe record under the
authenticated agent's capabilities. Probe recording accepts actual observation and
expiry times and performs no network probe. There is no arbitrary target URL,
power control or automatic shutdown. Reconcile Hermes's historical device facts before
import; old manual status labels are not current observations.

The [opt-in production observer](../deployment/k3s/README.md#production-observation)
reuses `hub_infrastructure_probe_record` for configured application readiness
and Longhorn volume robustness. It pairs the actual metric with a fresh scrape
at the same timestamp and checks instantaneous scrape presence without renewing
the original timestamp. Ordinary exporter reachability below is not application
health. Each invocation reads `hub_infrastructure_get` before recording;
equal or newer observations and uncertain reads do not trigger replay. It is an
external one-shot client, disabled by default, with no new Hub scheduler,
grants, or production inventory imported from staging.

An optional `prometheus` object in the same settings file adds an on-demand
`hub_infrastructure_refresh` tool for agents with `probe_write` and `read`:

```json
{"address":"192.0.2.80","port":30104,"mappings":[
  {"job":"example-node","instance":"192.0.2.1:9100","device_id":"example-pc","probe_id":"prometheus-node"}
]}
```

These are documentation addresses; supply reviewed real facts privately. The PC must
already exist with the mapped literal address. Exact job/instance mappings keep probes
separate. Configuration starts no fetch or background task; an authorized agent invokes
the refresh tool when it needs fresh observations. The browser reads the resulting
shared registry, and labels old observations stale normally. There is no automatic
continuous-monitoring claim.

The collector reads only `/api/v1/targets?state=active` at that fixed origin, ignores
proxy environment variables, rejects redirects/compression and limits response bytes
and target count. It never follows returned scrape URLs. The asynchronous fetch has a
10-second deadline; subsequent synchronous SQLite work uses cooperative deadline checks,
not a hard filesystem/DB wall-clock guarantee. Source `lastScrape` determines observation
time and expiry (three scrape intervals, at most one hour). Missing, invalid, duplicate
or older/replayed observations cannot refresh health. Authorization and current device
addresses are checked before network I/O and again before writes.

### Legacy mapped machine metrics adapter

The following describes the retained schema 1 `MetricsReader` adapter and its
standalone route binding. The Hub application now composes schema 2 discovery
with owner/internal-agent admission; use [discovered machine metrics](discovered-machine-metrics.md)
for its defaults, routes and installation classification. Schema 1 remains a
compatibility input while the UI transition is integrated.

Give a mapping an `exporter` of `node`, `windows` or `nvidia` to include it in the
Infrastructure page's **Machine health** panel. Mappings without one stay up/down only.
Reading it needs the `metrics_read` capability, which only `kind: "human"` principals may
hold; settings that grant it to an agent are invalid.

```json
{"kind":"human","identity":"human:1","capabilities":["read","metrics_read"]}
{"job":"windows","instance":"192.0.2.51:9182","device_id":"example-pc","probe_id":"windows","exporter":"windows"}
```

`GET /api/hub/v1/infrastructure/metrics` takes no parameters. It reads the same fixed
origin: the targets list plus a fixed set of instant queries for the mapped exporter
kinds (`src/engineering_hub/infrastructure_metrics.py` `QUERIES`). Queries contain no
interpolated labels; results are filtered in process to the exact mapped job/instance
pairs, so unmapped targets never appear. One read has a 10-second aggregate deadline, a
2 MiB aggregate response budget (1 MiB per response) and per-result series limits; it
stores, schedules and caches nothing. At most 2 MiB of response bodies is retained. Each
yielded chunk is checked against the aggregate budget before the per-response limit;
even chunks rejected for their response size count when they fit the aggregate budget.
The first chunk exceeding the aggregate budget aborts the request group. That rejected
chunk has already arrived, and transport buffering may hold more: this is not a strict
network-byte or process-memory limit. Freshness describes each target's last scrape, not the age
of individual values. Inconsistent or out-of-range values (more memory available than
installed, sizes of 2^53 bytes or more) are dropped, never shown as zero. A source outage returns `source.status:
"unreachable"` with `up: null` and `state: "unknown"`, never down; a failed query gives
`partial` and its values `null`, never zero. `last_scrape` comes only from the targets
list. Windows targets also report the 10 programs using the most memory (name, copy
count, working set), with no process IDs or command lines. Without metrics settings the
route is 404 and the panel is hidden. The shape is pinned by
`hub-ui/src/fixtures/infrastructure-metrics-v1.json`, generated by
`tests/test_infrastructure_metrics.py`. Use the operator's Prometheus target labels
`host`, `role` and `env` to group a machine's CPU and GPU exporters on one card.
