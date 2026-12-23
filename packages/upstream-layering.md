# Upstream and extension ownership

This boundary change retains upstream `0814a5599d516862ab6e1bfd5e5c09a31f76c559`
(v0.24.0). The fork immediately before this work was
`4aac56335737bedb6574126b5ea35a206d032737`. Compare against both: the upstream
comparison includes historical fork changes and must not be attributed entirely
to the packaging work.

## Where changes belong

| Layer | Location | Constraint |
| --- | --- | --- |
| Single-tenant execution | Existing upstream `omnigent/` modules | Preserve paths and public behavior; no tenant management or consuming-product policy |
| Public connection client | `packages/host-client/` | Claim, credential persistence, reconnect and diagnostics over a public service contract |
| Distribution ownership | `packages/*/modules.json`, `assets.json`, `component_build.py` | Select an explicit dependency closure; do not move upstream trees to obtain a clean-looking namespace |
| Pure exports | `scripts/export_client_protocol.py`, generated `omnigent/protocol/` helpers | Original definitions remain authoritative; check regenerated exports before accepting an upstream update |
| Hosted service | Separate private service repository | Organizations, access snapshots, delegated identity, tenancy and management storage use existing upstream injection seams |
| Consuming-product integration | That product's repository | Business states, tool policy, identities and deployment values never become upstream switches |

There is one Host/Runner and one native session implementation. The public
connection command launches that Host; it does not maintain another transport or
scheduler. A distribution boundary is not a reason to rename existing modules.

## Current source seams

As of packaging commit `1ee6d929c16b6e84a10b47febc447786fc8d4a7c`, this work
changes 21 pre-existing Python files under `omnigent/`; the additional pure
protocol files are new. This count excludes the historical fork delta.

| Files | Purpose | Compatibility evidence |
| --- | --- | --- |
| `db/__init__.py`, `onboarding/sandboxes/__init__.py`, `runtime/policies/__init__.py` | Lazy exports avoid importing backend implementations while importing pure child modules | Full-product exports remain; installed SDK/Host imports and existing routing tests |
| `db/db_models.py`, `db/workspace_cache.py`, `routing_key.py`, `runner/session_projects.py` | One shared workspace ContextVar; old exports delegate to it | Workspace context identity test and original scope behavior |
| `entities/agent.py`, `entities/conversation.py`, `entities/session_resources.py`, `server/schemas.py` | Type-only dependencies and generated pure validators | Generated-helper parity and schema/routing regressions |
| `host/local_server.py`, `host/paths.py`, `host/daemon_lifecycle.py`, `telemetry/installation_id.py` | Pure local path helpers stay usable without cloud composition | Installed Host initialization and original compatible exports |
| `host/crash_reporting.py`, `session_host.py` | Recovery and safe exit diagnostics use generated pure labels/redaction | Affinity recovery and exit-redaction tests with backend imports blocked |
| `runtime/__init__.py`, `runtime/_globals.py`, `server/routing_backend.py`, `server/routes/_sessions/common.py` | Observe routing capability through an optional callback | Existing routing regression tests; full product registers the original behavior |
| `host/frames.py` | Explicit decoded-object type narrowing | Existing frame validation; null/non-object values remain rejected |

The subsequent runner-token expiry seam touches three additional existing Python
files, without changing the upstream baseline:

| Files | Purpose | Compatibility evidence |
| --- | --- | --- |
| `server/auth.py`, `server/routes/runner_tunnel.py` | Optional provider hook reports the minted token's actual deadline; providers returning `None` retain the requested 1800-second deadline | Native binding-token mint tests cover the legacy default, shorter actual deadline and already-expired tokens |
| `runner/_entry.py` | Refresh margin is at most one fifth of the issued lifetime and remains capped at 300 seconds | Runner cache tests cover 120/300/1800-second tokens and transient refresh failures |

The optional native execution-policy transport is a separate additive seam:

| Files | Purpose | Compatibility evidence |
| --- | --- | --- |
| `entities/conversation.py`, `server/schemas.py` | Optional server-composed policy in the native read response; ordinary create models cannot set it | Explicit policy survives session initialization; caller labels do not populate it |
| `runner/session_init_protocol.py`, `server/routes/_sessions/orchestration.py` | Carry the same pure policy through the existing native snapshot and initialization envelope | Original preparation/fork/readiness tests; cross-session and cross-host policy rejection |

`protocol/execution_policy.py` is a new pure contract owned by the protocol
component. There is no upstream database migration or source relocation. Stores
without a composition-layer policy continue to return `None`. This transport is
not a credential or a live-authority check; consuming it for launch still requires
an authorized, persisted server binding and the native launch fences.

Machine onboarding touches the original Host and Runner lifecycle:

| Files | Purpose | Compatibility evidence |
| --- | --- | --- |
| `host/connect.py` (refused upgrade) | HTTP 410 with code `host_connection_ended` is the service's explicit end of one connection, so a connected Host stops; 401, 403, network errors and 5xx keep their original retry | Host reconnect tests cover both sides; the client CLI prints its own text, never the service body |
| `host/connect.py` (owner root) | With an explicit owner root, `host.stat` and launch refuse a path that enters the root and links outside it; without a root nothing changes | Real symlinks, an aliased root, unrelated paths and a directory replaced after validation |
| `host/connect.py`, `runner/identity.py`, `runner/workspace.py` and its callers (approved directory) | Terminals, harnesses, tools and preparation start after the launch check, so each takes its directory from one function that compares it with the one approved then; without an owner root nothing changes | Every caller with a directory replaced after launch, other workspaces and no root |
| `runner/_entry.py`, `host/connect.py` (shutdown budget) | A Host exit leaves runners enough time to close their own terminals and native servers before the hard exit | Watchdog and runner cleanup tests with a slow teardown |

The table records why a patch exists; it is not permission to grow that patch.
Prefer an existing store factory, provider or callback before editing another
upstream file. If a new seam is necessary, keep it generic, preserve the old
default, and add its rationale and discriminating check here. Do not introduce a
general plugin framework to avoid a small, explicit seam.

## Reviewing a later upstream update

1. Keep upstream changes and extension changes in separate commits. Record the
   proposed upstream baseline; an update is a separate authorized operation.
2. Inspect `git diff 4aac56335737bedb6574126b5ea35a206d032737 -- omnigent`
   for this work and compare the complete fork against the upstream baseline for
   historical patches. Review touched seams explicitly instead of reapplying a
   large patch blindly.
3. Run `python scripts/export_client_protocol.py --check`. If upstream helpers
   gain server dependencies, the exporter must fail rather than copy those
   implementations into the public runtime.
4. Use the existing boundary, routing and lifecycle tests for affected behavior.
   Rebuild self-contained client distributions, inspect ownership overlap, and
   install/run them without a private repository or full product installation.
5. Exercise native Host reconnect and an actual execution before claiming runtime
   compatibility. Import checks alone do not prove a harness can execute.

No upstream version change, remote fetch, publication or production action is
performed by these instructions themselves.


The standalone runtime does not own the product-generated `_build_info.py`.
It is optional update-check metadata with an existing absent-module fallback;
requiring it made a clean public checkout depend on an earlier full-product
build. The complete product retains its original generator and ownership.
The missing-file counterexample and installed client journey check this boundary.

## The Codex that turn receipts rely on

`harnesses/codex_native/executable.py` owns the one Codex version whose turns can be
proven finished, how an executable is recognized, and the copy `omnigent-host`
prepares. The upgrade steps are beside the version. Codex lookup, readiness and
sign-in now all honor `OMNIGENT_CODEX_PATH`, which the Host sets to its choice.
`HostProcess` takes the managed copy as an option, so `omnigent host` and local
sessions keep using any installed Codex. Upgrade checks: `test_executable.py`,
`test_managed_codex.py`, the receipt tests, and a real journey on Linux and macOS.

## Explicit native tool startup and event preservation

`harnesses/native_tool_startup.py` adds a launch/session/relay-bound observation
to the existing native MCP bridge's actual `tools/list` response. Codex launch
passes the epoch through its original MCP configuration; Runner refuses the
first input when required discovery is absent. The relay's existing schema
discovery and execution remain authoritative; there is no second MCP client.
Required tools come from the explicit execution policy, never customer labels.
Existing Cursor behavior retains its compatibility entry point.

The Codex forwarder now mirrors `mcpToolCall` through its original durable item
path. Field authority was checked against the installed Codex 0.174.0 CLI's
`app-server generate-json-schema` (`McpToolCallThreadItem`); malformed shapes
remain ignored. This is event translation, not another execution mechanism.
Upgrade checks: `test_native_tool_startup.py`, forwarder `test_mcp_items.py` and
`test_mcp_startup.py`, then an installed-client real native MCP journey. Unit
success alone does not establish the final journey or support for other harnesses.


Standalone native terminals also build conversation links. That link helper now
handles absence of the optional complete-product `host.local_server` module;
it uses the explicitly supplied service URL. Full-product local-server prefix
handling is unchanged, and missing dependencies inside an installed local-server
module still fail. The missing-module counterexample and original URL tests
cover this small seam without shipping a server launcher in the client.

### Native SDK project selector

The Python client exposes the existing multipart session metadata `project_id`
as an optional `sessions.create` argument. The native session API remains the
contract authority; the SDK forwards this selector without tenant policy or a
new transport. Omitting it preserves upstream request metadata. Keep this small
SDK seam until upstream exposes the same argument; replay the SDK namespace
multipart tests during an upstream update (both omitted and selected cases).

## Retired runner exit facts

`host/runner_exit.py` retains original handles for at most one hour and 1024
entries using the existing TTL cache dependency. `host/connect.py` records handles
at stop, supersession, watcher retirement and cleanup, and invalidates them on a
new launch. Status and worktree release share the original physical-exit check:
Popen poll or zygote captured-process observation, never a new PID lookup. A stop
ACK alone is not proof, and a killed runner is unknown because its harness may have
outlived it. `RunnerLaunchRecords` keeps each launch identity on disk so an evicted
handle or a restarted Host can still prove an exit; a forced stop is recorded there
before the signal is sent and cleared only when the runner ended by itself. A reboot
of the same machine proves the exit either way. Missing records are unknown.
There is no new wire field, persistent execution ledger or upstream baseline.

On upstream updates, rerun `tests/host/test_runner_exit.py`, the stop/status,
launch ordering, supersession and lease scenarios in `test_connect.py`, and
`test_runner_zygote.py`. Preserve the post-await identity check so a concurrent
launch cannot inherit a previous process's exit observation.

The captured zygote process owns its physical alive/dead/unknown observation;
`physical_exit_confirmed` remains the boolean compatibility view. A confirmed exit
is monotonic even when later reads are denied; the forkserver alone supplies the
real exit code. Status and lease callers reuse that primitive without control IPC
or a new PID capture. A same-ID preflight refusal leaves the original handle and
exit facts intact; invalidation starts immediately before the spawn is scheduled.
The connection CLI reuses the existing protocol-owned runtime VERSION constant.

Exit observations are retained at their original observation points, including
stop's captured-identity/PID checks and wait-loop completion, and NoSuchProcess
from a native stop or signal. A successful signal, elapsed wait, access denial or
control failure is never an exit observation. Native poll/wait exit-code behavior
is preserved; later lease/status checks cannot erase an already observed exit.

The older-duplicate refusal in `server/routes/host_tunnel.py` now also covers a
machine token without a sandbox provider: that is a user's own enrolled computer,
which the server never replaces by itself. Server-provisioned sandboxes keep
replacing their predecessor. The older-duplicate route tests cover both sides.

A native Codex home outlives the runner that unpacked its agent bundle, so
`inner/codex_staging.py` moves existing skill links to the current bundle and drops
the ones it recorded for skills that are gone. The seam is the single population
function in `inner/codex_executor.py`; copied homes and real directories are unchanged.
The Windows path (remove, then rename) is covered by a simulated test only and has not
been run on Windows.
