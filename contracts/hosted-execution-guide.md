# Run one source-bound native task

This is a boundary-migration candidate, not a published release. Install the
four public packages using the [client guide](hosted-client-guide.md). The local
client does not install the private Hosted implementation or a consuming product.
A compatible operator-run Hosted service must enable its registered source integration.

## Authority and inputs

A consuming application's backend uses its registered confidential integration
credential to reserve an immutable plan with
`PUT /org/v2/orgs/{org}/executions/{execution}/attempts/{generation}`.
The [public contract](hosted-integration-v2.openapi.json) defines this operation.
The plan selects the connection/revision, opaque actor/context, existing absolute
workspace, native executor/provider reference, exact bundle SHA256 and tool policy.

The backend's source authority must bind its original execution authorization to
the returned digest, execution/generation and actor. Its backend exchanges that
proof at `POST /org/v2/oauth/token` using the registered integration credential.
Only the resulting short-lived execution access token goes to the authorized
SDK caller. Do not put the integration secret, source proof, or machine tunnel
credential in the SDK example's environment. A human session cannot substitute
for this execution authorization.

The current slice starts a single root task in an existing workspace, without
repository preparation. For `codex-native`, a nonempty required-tool policy
requires `inherit: false`, no overlap between allowed and conflicting local
servers, and both Host and Runner advertising `native_mcp_startup_v1`. Other
harness/policy combinations and older clients fail closed. For example:

```json
{"inherit": false, "allow": [], "required": ["catalog__lookup"],
 "disable_conflicting_local_servers": ["catalog"]}
```

Use the exact fields in the [public plan contract](hosted-integration-v2.openapi.json).
The native bridge must actually discover the declared tools for the current
launch epoch before task input is admitted; a previous launch's discovery file
is not readiness evidence. Declare the task-owned `catalog` MCP in the exact bundle. Strict inheritance
excludes machine-global servers outside the explicit allowlist without editing
the user's global configuration. This does not
add an MCP executor to Hosted or the SDK: the native harness still calls tools.
The empty declaration `{"inherit": false, "allow": []}` remains supported.
Existing native and
compatibility operations retain their separate entrypoints; this slice does not
migrate consuming-product workflows, existing sessions, or repository preparation.

For a locally configured model provider, the executor uses its public reference,
for example `{"type":"omnigent","auth":{"type":"provider","name":"my-provider"},
"model":"my-model","config":{"harness":"codex-native","yolo":false}}`.
Use the native provider configuration and permissions appropriate for your task;
credentials are operator/Host configuration, never part of the plan. The service's
native inference configuration must resolve the same provider reference.

## Installed SDK example

The backend supplies `HOSTED_URL`, `ORG_ID`, the execution token, and the frozen
plan's Host, workspace and exact native bundle. The CLI prompts without echoing
for the token, or reads `OMNIGENT_EXECUTION_TOKEN`.

```sh
python -m omnigent_client.examples.hosted_execution \
  --server "$HOSTED_URL" --org "$ORG_ID" create \
  --bundle ./agent.tar.gz --host "$HOST_ID" --workspace "$WORKSPACE"

python -m omnigent_client.examples.hosted_execution \
  --server "$HOSTED_URL" --org "$ORG_ID" input \
  --session "$SESSION_ID" --text 'Perform the authorized task'

python -m omnigent_client.examples.hosted_execution \
  --server "$HOSTED_URL" --org "$ORG_ID" snapshot --session "$SESSION_ID"
```

The example calls existing `OmnigentClient.sessions.create`, `post_event` and
`get`; there is no second execution API or client transport. `create` now accepts
an optional `host_id` for an existing external Host. The server, not a label or
header convention, binds the native session and its Runner to the approved plan.

Repeat the exact create or first-input request after a lost reply. A completed
retry returns the original session/input receipt. A changed request conflicts;
an unresolved outcome remains reserved and cannot silently execute again. The
input example delivers one originating user message per execution attempt; it
is not a general multi-turn chat interface.

Before the first delivery of a source-bound input, the service asks the computer
whether the session's directory is still the one it started in. Two refusals carry
`{"error": "<code>"}`; in both, the input was neither recorded nor sent:

| Status | `error` | Meaning and action |
| --- | --- | --- |
| 409 | `native_workspace_changed` | The computer answered that the path is missing or is now a different directory. Repeating the request does not help until the owner restores it. |
| 503 | `native_workspace_check_unavailable` | The computer is disconnected, did not answer in time or could not read its disk. Nothing is known to have changed; repeat the exact request with backoff. |

An older service does not send the 503: it may report the same condition as 409.

## Consecutive executions in one context

A consuming backend may reserve a fresh source execution for the next user turn,
using the same opaque context and compatible connection, workspace, executor and
configuration. The previous execution must have a real terminal cancellation
receipt first. Its generation is scoped to that execution, not a global context
counter. Call the original SDK `sessions.create` with the new exact bundle and
optional `project_id` from the plan. A compatible service reuses the original
session and native recovery reference; it does not grant clients a general bundle
replacement or restart permission. A missing thread, changed configuration or
unproven termination fails closed instead of starting a replacement thread.
Old execution, Runner and cancellation credentials cannot operate the new turn.

For source-bound inputs, a compatible service adds
`input_window: {"after_item_id": string | null}` to the dictionary returned by
`sessions.post_event`. It is captured in the original input ledger before
submission, and exact retries return the same window. Reconcile snapshots after
that item; null means a new session with no earlier items. If a non-null boundary
is absent, wait or report the unresolved result rather than replaying history.
Native startup queues can return an opaque `pending_id` and later replace the
input's transcript ID, so do not infer a boundary from input text or parse that
pending ID. These fields require no private package or additional SDK transport.

Cancellation uses the same native event route:

An execution exchange may additionally return `cancellation_token` when its
source matches the exact immutable plan. It is a separate cleanup capability,
bound to that organization, execution/generation and binding digest. Its expiry
never exceeds the original source authorization. Human and read-only exchanges
do not receive it. Keep it secret and separate from ordinary access credentials.

Ordinary execution access stops working as soon as its source is revoked,
including for a stop event. Use the cleanup credential for cancellation after
revocation; it cannot create/restart a session, send input, read results or move
to another tenant/generation. The existing SDK accepts it as the Bearer for the
exact stop operation, without any private server package:

```sh
OMNIGENT_EXECUTION_TOKEN="$OMNIGENT_CANCELLATION_TOKEN" \
python -m omnigent_client.examples.hosted_execution \
  --server "$HOSTED_URL" --org "$ORG_ID" cancel --session "$SESSION_ID"
```

A response with `terminal: false` acknowledges a durable cancellation request;
`cancel_requested` means the original cleanup worker still owns the exact stop.
It does not prove termination. Repeat the same cancel operation to observe the
existing cancellation worker's terminal receipt. Cancellation fences the original
generation against input and restart. Runner callbacks use a separate short-lived
session-bound credential, revalidated against the original source; it cannot
create another session or replace source revocation with a user login.
Stopping the local harness or receiving a cancellation receipt does not prove
that a remote MCP server stopped its running operation or reversed side effects.
Source revocation rejects subsequent authorized operations; it is not a promise
to kill work already running inside a remote tool service.

## Evidence scope

The opt-in maintainer journey runs a real installed Host, Runner, Codex CLI and
model against isolated Hosted/PostgreSQL. A controlled standard HTTP introspection
fixture supplies the external identity authority. No consuming-product backend or
issue workflow is implied by that fixture. Clients run with private repositories
and server configuration hidden; the public DNS resolver remains available.
Actual results, including pending checks, belong in the service's dated delivery
record. Installation/import success alone does not prove execution or termination.

### Long-running execution access

An unexpired execution bearer can `POST /org/v2/execution-access-renewals` with
an empty body. The service revalidates its original source and immutable binding;
the result names the same delegation, scopes and target, expires within 300
seconds, and never outlives the original source. Expired, revoked, cancellation-only
and non-execution credentials cannot renew. A lost renewal response may be retried
while the original bearer remains valid; this does not create or restart execution.

The optional `omnigent_client.hosted_auth.HostedAccessAuth` implements this through
HTTPX's existing auth extension. Pass the initial bearer and its absolute expiry
to `OmnigentClient(auth=...)`; keep the original run deadline and cancellation
capability separate. It does not receive an integration secret or original identity
proof, follow renewal redirects, retry a rejected operation, or restore revoked
rights. It only renews before expiry; a suspended client whose bearer has expired
must return to its authorized consuming adapter rather than extending it locally.
