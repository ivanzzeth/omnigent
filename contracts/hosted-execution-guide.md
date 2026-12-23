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
The plan selects the connection/revision, opaque actor/context, source, native
executor/provider reference, exact bundle SHA256 and tool policy. A source is an
existing absolute workspace, a Host-owned directory without a repository, or a
managed repository at one frozen commit.

The backend's source authority must bind its original execution authorization to
the returned digest, execution/generation and actor. Its backend exchanges that
proof at `POST /org/v2/oauth/token` using the registered integration credential.
Only the resulting short-lived execution access token goes to the authorized
SDK caller. Do not put the integration secret, source proof, or machine tunnel
credential in the SDK example's environment. A human session cannot substitute
for this execution authorization.

The current slice starts a single root task. For `codex-native`, a nonempty required-tool policy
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
migrate consuming-product workflows or existing sessions.

## Prepare a Host-owned directory

An `existing_workspace` plan needs no preparation. For `no_source` and
`managed_repository`, first call the attempt's `preparation` operation with its
execution access token, an empty body and no query:

```sh
curl -fsS -X POST -H "Authorization: Bearer $OMNIGENT_EXECUTION_TOKEN" \
  "$HOSTED_URL/org/v2/orgs/$ORG_ID/executions/$EXECUTION_ID/attempts/$GENERATION/preparation"
```

The Host chooses the directory. Pass the returned `host_id`, `workspace`,
`project_id` and `git` unchanged to `sessions.create`; any other value is refused.
Repeat the call after a lost reply: one generation has one receipt. A 503 means
the outcome is not confirmed yet and the same generation may retry. Until a
receipt exists, a create returns `execution_source_not_prepared`.

- Executions naming the same `no_source.workspace_key` share one directory on
  that Host; different keys are isolated. Without a key, the directory belongs to
  the execution context. `adopt_workspace_id` explicitly takes over a directory
  from before the integration owned the organization. It needs separate legacy
  authority and proof that every earlier execution ended.
- A managed repository is accepted only when the real worktree `HEAD` equals
  `expected_commit`. A later generation reopening the same worktree and frozen
  commit reports `restored: true` with its actual `head`, which can include
  commits made by the earlier generation.
  When that worktree was reclaimed, the Host rebuilds it from its original branch.
  Another Host never reports `restored: true` for it.
- `managed_repository.adopt_worktree` explicitly takes over the worktree that
  `worktree_id` names from before the integration, with its commits. It needs the
  same legacy authority. The Host refuses one it has no record of, or one a Runner
  still occupies.
- The reservation and the preparation return `harness` and `model`, resolved from
  the frozen plan that will start. Compare them with what you asked for. A null
  `model` means undetermined: the Host or the harness decides it, so do not assume
  one. `binding_digest` covers both; a create that differs is refused.
- A cancelled or older generation, a revoked source, and a previous generation
  without termination proof are refused before the Host is asked.
- A plan with its own `preparation` commands additionally requires the Host to
  advertise `execution_preparation_v1`. They run once in the Runner before input.

For a locally configured model provider, the executor uses its public reference,
for example `{"type":"omnigent","auth":{"type":"provider","name":"my-provider"},
"model":"my-model","config":{"harness":"codex-native","yolo":false}}`.
Use the native provider configuration and permissions appropriate for your task;
credentials are operator/Host configuration, never part of the plan. The service's
native inference configuration must resolve the same provider reference.

## Use a project's checkout outside an execution

Two operations take the registered integration client's HTTP Basic credentials and
the `executions:run` scope. `$PROJECT_ID` is the ID the service returned for the
project, not the source's own reference.

```bash
curl --fail-with-body --user "$CLIENT_ID:$CLIENT_SECRET" \
  --header 'Content-Type: application/json' \
  --data '{"connection_id": "'"$CONNECTION_ID"'", "expected_connection_revision": 1,
           "url": "https://git.example.com/team/repository.git"}' \
  "$HOSTED_URL/org/v2/orgs/$ORG_ID/projects/$PROJECT_ID/repository-preparation"
```

`repository-preparation` clones or fetches the main checkout and returns `host_id`,
`workspace` and `head`. Executions of the project on that Host branch from it.
Existing files are never reset. Git uses the authentication the Host's owner already
has; a URL containing credentials is refused. Repeat the identical request after any
503, including `execution_preparation_unconfirmed`, which may mean that the first
clone is still running. A 409 is a definite answer.

`worktree-operations` inspects (`inspect: true`) or removes a worktree that an
execution plan named, also after the project was deactivated. Send the plan's
`repository_id` and `worktree_id` and the prepared `workspace` as `path`. The answer is
200 with a `status`:

- `receipt`: the only proof of the state or of the removal. `recovery_ref` keeps the
  removed worktree's last commit.
- `waiting_host`: the Host is offline and was not asked.
- `failed`: nothing was removed; `reason` says why, for example `dirty` or `occupied`.
- `outcome_unknown`: repeat with the same `operation_id`, which returns a removal that
  already happened.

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
replacement or restart permission. A lost thread, changed configuration or
unproven termination fails closed instead of starting a replacement thread.
Only a context that provably never had a thread starts a new session.
Old execution, Runner and cancellation credentials cannot operate the new turn.

When the computer is disconnected, a create answers 503
`{"error": {"code": "host_offline", "message": "..."}}`, and a preparation answers 503
`execution_host_unavailable`. Both mean that no session was created and no input was
sent. Repeat the exact request once the computer reconnects, or cancel the generation:
the cancellation is terminal with `already_absent` at once, without the computer.
If the computer disconnects after a session may exist, the create reports `uncertain`
instead. An older service answers 400 `invalid_input` and then `uncertain`.

A context refusal is 409 `{"error": "native_context_unavailable", "reason": "<reason>"}`
(`NativeContextUnavailable` in the contract). An older service omits `reason`:

| `reason` | Meaning and action |
| --- | --- |
| `native_context_missing` | The conversation is lost and cannot be resumed. Use a new context only if the user accepts losing it. |
| `previous_execution_unproven` | The previous execution is not proven ended yet. Retry later with backoff. |
| `conflict` | This execution has no create on record, and its configuration or ownership differs from this context. Nothing started; repeating does not help. |
| `uncertain` | A create of this execution is on record, but its outcome is unknown or this request differs from it; or an earlier create in the context is unresolved. A session may exist and may have received input. Repeat only the exact original request; do not report it as refused. |

For source-bound inputs, a compatible service adds
`input_window: {"after_item_id": string | null}` to the dictionary returned by
`sessions.post_event`. It is captured in the original input ledger before
submission, and exact retries return the same window. Reconcile snapshots after
that item; null means a new session with no earlier items. If a non-null boundary
is absent, wait or report the unresolved result rather than replaying history.
Native startup queues can return an opaque `pending_id` and later replace the
input's transcript ID, so do not infer a boundary from input text or parse that
pending ID. These fields require no private package or additional SDK transport.

## Cancel one generation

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

When the create response was lost, or no create was sent, cancel the generation
itself. This needs no session identity and returns none:

```sh
curl -fsS -X POST -H "Authorization: Bearer $OMNIGENT_CANCELLATION_TOKEN" \
  "$HOSTED_URL/org/v2/orgs/$ORG_ID/executions/$EXECUTION_ID/attempts/$GENERATION/cancel"
```

The generation is sealed before the response, so a create still uploading its
body cannot start afterwards. `already_absent` is returned only when no Runner
was ever assigned. After the cancellation token expires, the backend's
registered integration client can cancel its own execution with HTTP Basic and
the exact body `{"binding_digest": "..."}`. That grants no other access.

A response with `terminal: false` acknowledges a durable cancellation request;
`cancel_requested` means the original cleanup worker still owns the exact stop.
It does not prove termination. Repeat the same cancel operation to observe the
existing cancellation worker's terminal receipt. Cancellation fences the original
generation against input and restart. Runner callbacks use a separate short-lived
session-bound credential, revalidated against the original source; it cannot
create another session or replace source revocation with a user login.
The attempt receipt may include `usage`, the session's cumulative usage per model.
Subtract `start_models` from `models`, per model, to get what this generation used. When
`start_models` is null the counter is not proven unbroken, so the amount is unknown: do not
estimate it and do not subtract two receipts instead. A model missing from `start_models`
started at zero. A null number means that no data was recorded, never zero, and makes that
difference unknown. An older server omits `start_models`; use `models` alone only when
`generation_only` is true.

Treat the amount as a lower bound while `complete` is false. It becomes true only when the
runtime closed its own usage, never after a delay, and stays false for a killed runner, an
interrupted request, a compaction or sub-agents. Repeat the cancel request to collect usage
that arrives late; `status` and `terminal` do not depend on it. Title requests made outside
the session's thread are never included. `cost_source` names the origin of a cost, not the
version of its price table. Older servers omit `usage`.

After a cancellation, the receipt also returns `output`: the assistant text and tool items that the
stopped turn had produced, in stored order and without its input. The device may deliver the last of
them shortly after termination, so repeat the request once after `terminal: true`. `null` means that no
turn was confirmed, and `truncated: true` that later items were left out. Older servers omit `output`.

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
