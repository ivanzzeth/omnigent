# Connect to Hosted without private source

The service operator runs Hosted. A client user needs its URL and an authorized
identity, not the operator's repository, database, deployment configuration or
integration secret. All client code below belongs to this public fork.

## Install the client artifacts

This boundary-migration candidate is not a published package-index release yet.
Obtain the four reviewed wheels and their checksums from the release owner. Do
not assume a package with the same version on another index is this candidate.
With Python 3.12 and uv installed:

```sh
uv venv --python 3.12 ./client-env
uv pip install --python ./client-env/bin/python \
  ./wheels/omnigent_protocol-0.24.0.post5-py3-none-any.whl \
  ./wheels/omnigent_client-0.24.0.post5-py3-none-any.whl \
  ./wheels/omnigent_runtime-0.24.0.post5-py3-none-any.whl \
  ./wheels/omnigent_host_client-0.24.0.post5-py3-none-any.whl
```

No private wheel or complete `omnigent` server package is required. If you want
to build instead, clone only this public fork and run its existing package builder:

```sh
uv venv --python 3.12 ./build-env
uv pip install --python ./build-env/bin/python build
./build-env/bin/python scripts/build_subpackages.py omnigent-protocol omnigent-client \
  omnigent-runtime omnigent-host-client --out-dir dist
```

The builder requires the public Python `build` tool. It stages self-contained
sdists and wheels; the private service repository is not a build input.

## Choose the right credential

| Credential | Purpose | Organization selection |
| --- | --- | --- |
| User session / delegated access token | Authorized user API calls; computer management also requires organization admin/owner and applicable scopes | `X-Org-Id` selects an authorized organization; an already tenant-bound delegation cannot be rebound |
| Organization API key | Native session SDK operations within its read/write scope | Already bound to its organization; changing a header does not move it to another tenant. Hosted management APIs reject it |
| One-time claim code | Enroll one computer connection | The server fixes the organization when issuing the code |
| Saved machine credential | Reconnect that exact Host tunnel | Cannot log in as a user, read another organization, or mint user access |
| Confidential integration client secret | A consuming application's registered backend integration | Never distribute it to the local Host client |

The deployment supplies the login or delegated-token flow. For a self-hosted
account, normal login can save cookies with curl's `--cookie-jar`; use those
cookies for administrator operations. Organization API keys can be issued through
`POST /org/v1/orgs/{org}/api-keys` by an authorized logged-in administrator.
External identity deployments use their configured source flow, not a local copy
of their confidential integration secret.

## Enroll and reconnect a computer

An administrator issues a code through the public API using a login session or
suitably scoped delegated user identity:

```sh
curl --fail --cookie ./login.cookies \
  -H 'Content-Type: application/json' -H "X-Org-Id: $ORG_ID" \
  --data '{"name":"My workstation"}' \
  "$HOSTED_URL/org/v2/orgs/$ORG_ID/execution-connections"
```

The reply contains an `id` and a secret one-time `code`. Do not put that reply in
shared logs. Enter the code at the client's hidden prompt:

```sh
./client-env/bin/omnigent-host connect --server "$HOSTED_URL" \
  --state-dir "$HOME/.omnigent/connections/team-a"
```

For organization B use its own claim code and a different state directory such
as `team-b`. This uses the same installed client. A state directory holds private
connection identities, not a password or integration secret for the organization.
Once enrolled, reconnect without another claim:

```sh
./client-env/bin/omnigent-host connect --server "$HOSTED_URL" \
  --state-dir "$HOME/.omnigent/connections/team-a" --connection "$CONNECTION_ID"
```

One connection runs once: a second command on the same state directory is refused, and
the service refuses an older client while a newer one is connected.

A connection saved by an earlier client (in `execution-connections` below the state
directory) is reused with the same `--state-dir` and `--connection`. Pass the
`--workspace-root` that client used, or its workspaces are not found. The old file is
left as it was, so going back to that client works; stop this one first.

Upgrade `omnigent-protocol`, `omnigent-runtime`, `omnigent-client` and
`omnigent-host-client` together, at one version. Installers only warn about a mixture;
the Host then refuses to start and names the versions.

A lost claim reply or interrupted credential write has a saved attempt ID. Retry
with `--claim-attempt "$ATTEMPT_ID"` and the same server/state directory. This
recovers the original identity; it does not enroll another computer. `--workspace-root`
can separately choose the local repository root. It only says where repositories are
kept and does not limit where sessions may run: a session can use any other directory
its organization names, and the Host then prints a line with that directory. A link
below the root that leads outside it is refused as a workspace.
Switching profiles does not move existing repositories or worktrees.

Codex sessions need one exact Codex version, because the service only accepts a turn
as finished when that version proves it. A matching Codex already on the computer is
used. Otherwise the Host downloads its own copy (about 150 MB, 400 MB on disk) from
the npm registry to `~/.omnigent/managed-codex`, checks it against a fixed SHA-512 and
leaves the installed Codex and its sign-in alone. The Host is online meanwhile and
offers Codex when the copy is ready; a failed download is retried. Set
`OMNIGENT_CODEX_REGISTRY` to use an npm mirror; the usual proxy variables apply.
`OMNIGENT_CODEX_PATH` names a Codex to use instead, which must have that version.
Copies are available for Linux and macOS on x86_64 and arm64; only Linux x86_64 and
macOS arm64 have been run so far.

Network failures and temporary service errors reconnect automatically. A revoked
or expired connection is final (HTTP 410 with code `host_connection_ended`; a 410
without that code is retried): the command stops, says so and exits with code 78.
Ask the organization for a new claim code instead of restarting it. Stopping the
command also closes its sessions' terminals; allow a few seconds for them to exit.

### Run it as a service

Exit code 78 means that starting again cannot help: the connection ended, another
client holds it, the saved state cannot be used, or the packages are mixed. A service
manager must not restart after it. Everything else, including an unreachable service,
is retried by the Host itself or by a restart. Replace each `/ABSOLUTE/...` path,
`SERVER_URL` and `CONNECTION_ID`; `PATH` must reach `tmux` and `git`.

`OMNIGENT_*` settings of the shell or of an earlier service do not reach a new service
by themselves. Repeat each one that is in use, such as `OMNIGENT_CONFIG_HOME` and
`OMNIGENT_DATA_DIR` below; leave them out to use the defaults under `~/.omnigent`.

Linux, `~/.config/systemd/user/omnigent-host.service`:

```ini
[Unit]
Description=Omnigent Host

[Service]
ExecStart=/ABSOLUTE/client-env/bin/omnigent-host connect --server SERVER_URL --state-dir /ABSOLUTE/state --workspace-root /ABSOLUTE/workspaces --connection CONNECTION_ID
Environment=PATH=/usr/local/bin:/usr/bin:/bin
# Only if they are in use already; add any other OMNIGENT_* setting the same way.
#Environment=OMNIGENT_CONFIG_HOME=/ABSOLUTE/config
#Environment=OMNIGENT_DATA_DIR=/ABSOLUTE/data
#Environment=OMNIGENT_HARNESS_TMP_PARENT=/ABSOLUTE/harness-tmp
#Environment=OMNIGENT_CURSOR_PATH=/ABSOLUTE/cursor-agent
#Environment=OMNIGENT_RUNNER_ENV_PASSTHROUGH=NAME_ONE,NAME_TWO
#Environment=OMNIGENT_LOG_LEVEL=INFO
Restart=on-failure
RestartSec=10
RestartPreventExitStatus=78
KillMode=mixed
TimeoutStopSec=60

[Install]
WantedBy=default.target
```

Start it with `systemctl --user daemon-reload` and
`systemctl --user enable --now omnigent-host`. It stops at logout unless
`loginctl enable-linger` was run once for the account. A service created with
`systemd-run`, or one with `Restart=no`, does not come back after a crash or a reboot;
replace it with this unit. `OMNIGENT_RUNNER_ENV_PASSTHROUGH` lists names only: the
service must have those variables too, secrets preferably from an `EnvironmentFile=`
that only its owner can read.

macOS, `~/Library/LaunchAgents/ai.omnigent.host.plist`. launchd cannot exclude one exit
code, so the small shell line reports 78 as a finished job and passes the stop signal on:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>ai.omnigent.host</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string><string>-c</string>
    <string>"$@" &amp; child=$!; trap 'kill -TERM $child' TERM; wait $child; code=$?; while kill -0 $child 2&gt;/dev/null; do wait $child; code=$?; done; [ $code -eq 78 ] &amp;&amp; exit 0; exit $code</string>
    <string>omnigent-host</string>
    <string>/ABSOLUTE/client-env/bin/omnigent-host</string><string>connect</string>
    <string>--server</string><string>SERVER_URL</string>
    <string>--state-dir</string><string>/ABSOLUTE/state</string>
    <string>--workspace-root</string><string>/ABSOLUTE/workspaces</string>
    <string>--connection</string><string>CONNECTION_ID</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ExitTimeOut</key><integer>60</integer>
  <key>StandardOutPath</key><string>/ABSOLUTE/state/host.log</string>
  <key>StandardErrorPath</key><string>/ABSOLUTE/state/host.log</string>
</dict>
</plist>
```

Settings go into `EnvironmentVariables` as further keys. Start it with
`launchctl bootstrap gui/$(id -u)` and that file, stop it with
`launchctl bootout gui/$(id -u)/ai.omnigent.host`.

### Upgrade and go back

1. Note the connection ID and its Host ID from the organization's connection list, and
   the old service's `--state-dir`, `--workspace-root` and `OMNIGENT_*` settings.
2. Install all four packages into a new environment. Keep the old one.
3. Stop the old service and wait until it has exited. Two clients cannot hold one
   connection; the second one is refused.
4. Start the new client with the same `--state-dir`, `--workspace-root`, `--connection`
   and `OMNIGENT_*` settings. Without `--state-dir` it looks in
   `~/.omnigent/host-connections` and does not find a connection saved elsewhere.
   With another data or config directory it starts without the earlier local data.
5. Check that the list shows the same connection ID and Host ID online, then run one
   turn in an existing session. A different ID means that a new claim was made: stop.
6. To go back, stop the new client, wait until it has exited, and start the old
   environment with its original command. Clients up to 0.24.0.post2 cannot read an
   agent's bundled skills after the first turn of a resumed Codex session, so that
   limitation returns until the new client runs again.

## Use the connection SDK

The installed example calls `HostedConnectionClient.capabilities()` and
`claim()`. It saves the request before contacting the service, persists the
credential, removes consumed claim secrets, and prints only public references:

```sh
./client-env/bin/python -m omnigent_host_client.examples.claim \
  --server "$HOSTED_URL" --state-dir "$HOME/.omnigent/connections/team-b"
```

Then use the normal `omnigent-host connect --connection ...` command to start the
Host. The example does not print the machine credential. If enrollment fails,
recover using the attempt ID with the normal CLI rather than creating a new one.

## Use the native Python session SDK

A runnable example ships inside `omnigent-client`, so no example checkout is
needed. It asks for a user/org access token without echoing it, or reads the
`OMNIGENT_USER_TOKEN` environment variable:

```sh
./client-env/bin/python -m omnigent_client.examples.hosted_session \
  --server "$HOSTED_URL" --org "$ORG_ID" --session "$SESSION_ID"
```

Its core operation is the existing SDK:

```python
from omnigent_client import OmnigentClient

async with OmnigentClient(
    server,
    headers={"Authorization": f"Bearer {user_token}", "X-Org-Id": organization_id},
) as client:
    snapshot = await client.sessions.get(session_id)
```

The command prints the session ID, title and status, not its items, tokens or
raw error body. Transport/invalid-header errors also use a fixed diagnostic, so
a malformed token cannot escape through a library traceback. Session IDs come from the normal session creation/UI workflow;
the read example does not start an agent.

`OmnigentClient.list_hosts()` lists hosts owned by its caller. It is not the
organization computer inventory: use the public
`GET /org/v2/orgs/{org}/execution-connections` management operation for that.
`HostedConnectionClient` is a narrow capabilities/claim SDK, not a complete
Hosted management SDK. The full reviewed management contract and checksum are
[here](hosted-integration-v2.openapi.json); they can be used by standard OpenAPI
client generators without obtaining the private implementation.

## When a Codex session ends abnormally

Stopping a session normally ends Codex and the command it is running. If the session's
runner was killed instead, the client ends what is left, and reports the session as
stopped only after that. Until then the session is shown as still stopping.

Known limits:

- This cleanup also ends background services that the agent started, including ones you
  share. If the agent started a tmux server, windows you opened in that server close too.
  Start your own tmux server before the agent does, or use a separate socket (`tmux -L`).
- On macOS, if Codex itself was killed too, a command it was running may be impossible to
  attribute. The client leaves that command alone and the session stays unconfirmed until
  the command exits. End the command yourself, or restart the computer.
- If such a command works outside the session's workspace, the client does not notice it.
  The next turn can then change files at the same time as that command.

## Verification boundary

The opt-in Hosted component test exercises these installed examples and CLI
against a real service and two non-system-admin organizations, including real
Host tunnels, cross-organization refusals, reconnect and independent revocation.
Client processes run with private checkouts and the server's configuration hidden.
This demonstrates connection and SDK access, not coding-agent execution, issue
dispatch, production rollout, or a completed migration of existing sessions.
