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
repository preparation. Nonempty required-tool or conflicting-local-server
policies fail closed until their startup enforcement is connected. The tested
tool declaration is `{"inherit": false, "allow": []}`. Existing native and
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

Cancellation uses the same native event route:

```sh
python -m omnigent_client.examples.hosted_execution \
  --server "$HOSTED_URL" --org "$ORG_ID" cancel --session "$SESSION_ID"
```

A response with `terminal: false` acknowledges a durable cancellation request;
it does not prove termination. Repeat the same cancel operation to observe the
existing cancellation worker's terminal receipt. Cancellation fences the original
generation against input and restart. Runner callbacks use a separate short-lived
session-bound credential, revalidated against the original source; it cannot
create another session or replace source revocation with a user login.

## Evidence scope

The opt-in maintainer journey runs a real installed Host, Runner, Codex CLI and
model against isolated Hosted/PostgreSQL. A controlled standard HTTP introspection
fixture supplies the external identity authority. No consuming-product backend or
issue workflow is implied by that fixture. Clients run with private repositories
and server configuration hidden; the public DNS resolver remains available.
Actual results, including pending checks, belong in the service's dated delivery
record. Installation/import success alone does not prove execution or termination.
