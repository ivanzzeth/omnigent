import json
import stat
import tomllib
import uuid
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import click
import httpx
import pytest
from click.testing import CliRunner
from omnigent_host_client import cli
from omnigent_host_client.client import ConnectionError, HostedConnectionClient, server_url
from omnigent_host_client.state import ConnectionState

from omnigent import version as release


@pytest.mark.parametrize(
    "url", ["https://service.example.test", "http://127.0.0.1:8080", "http://[::1]:8080"]
)
def test_explicit_service_url(url):
    assert server_url(url + "/") == url


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test",
        "ftp://localhost",
        "https://user:password@example.test",
        "https://example.test?a=b",
        "https://[broken",
        "https://example.test:bad",
    ],
)
def test_unsafe_service_url(url):
    with pytest.raises(ConnectionError):
        server_url(url)


def test_claim_attempt_is_durable_before_network_and_recovers_lost_reply(tmp_path, monkeypatch):
    requests = []
    receipt = {
        "id": uuid.uuid4().hex,
        "host_id": uuid.uuid4().hex,
        "name": "Desktop",
        "org_id": "org",
        "token": "secret-host-token-" + "x" * 32,
        "expires_at": 4000000000,
        "connection_revision": 1,
    }
    fail = True

    def respond(request):
        nonlocal fail
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"api_version": "2", "recoverable_claims": True})
        body = json.loads(request.content)
        saved = ConnectionState(tmp_path).read("attempts", body["claim_attempt_id"])
        assert saved == {"server": "https://service.example.test", "request": body}
        requests.append(body)
        if fail:
            fail = False
            raise httpx.ReadError("lost reply", request=request)
        return httpx.Response(200, json={**receipt, "claim_attempt_id": body["claim_attempt_id"]})

    factory = HostedConnectionClient
    monkeypatch.setattr(
        cli,
        "HostedConnectionClient",
        lambda server: factory(server, transport=httpx.MockTransport(respond)),
    )
    runs = []
    monkeypatch.setattr(cli, "run_host", lambda value, _root: runs.append(value))
    args = ["connect", "--server", "https://service.example.test", "--state-dir", str(tmp_path)]
    first = CliRunner().invoke(cli.main, [*args, "--code", "a" * 43])
    assert first.exit_code != 0
    attempt = requests[0]["claim_attempt_id"]
    retry = CliRunner().invoke(cli.main, [*args, "--claim-attempt", attempt])
    assert retry.exit_code == 0, retry.output
    assert len(runs) == 1 and requests[0] == requests[1]
    assert "secret-host-token" not in first.output + retry.output
    path = tmp_path / "connections" / f"{receipt['id']}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.read_bytes()
    reconnect = CliRunner().invoke(cli.main, [*args, "--connection", receipt["id"]])
    assert reconnect.exit_code == 0 and len(requests) == 2 and len(runs) == 2
    assert path.read_bytes() == before
    completed = ConnectionState(tmp_path).read("attempts", attempt)
    assert completed == {"server": "https://service.example.test", "connection": receipt["id"]}
    recovered = CliRunner().invoke(cli.main, [*args, "--claim-attempt", attempt])
    assert recovered.exit_code == 0 and len(requests) == 2 and len(runs) == 3


def test_a_connection_saved_by_an_earlier_client_is_reused_untouched(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir(mode=0o755)  # That client kept only its own subdirectory private.
    root.chmod(0o755)
    (root / "execution-connections").mkdir(mode=0o700)
    saved = {
        "id": uuid.uuid4().hex,
        "host_id": uuid.uuid4().hex,
        "name": "Desktop",
        "org_id": "org",
        "token": "secret-host-token-" + "x" * 32,
        "expires_at": 4000000000,
        "server": "https://service.example.test",
    }
    path = root / "execution-connections" / f"{saved['id']}.json"
    path.write_text(json.dumps(saved))
    path.chmod(0o600)
    runs = []
    args = ["connect", "--server", saved["server"], "--state-dir", str(root)]
    args += ["--connection", saved["id"]]

    def run_host(*values):
        runs.append(values)
        again = [*args, "--workspace-root", str(tmp_path / "work")]
        second = CliRunner().invoke(cli.main, again)
        assert second.exit_code == 78 and "already running" in second.output

    monkeypatch.setattr(cli, "run_host", run_host)

    refused = CliRunner().invoke(cli.main, args)
    assert refused.exit_code == 78 and "--workspace-root" in refused.output and runs == []
    result = CliRunner().invoke(cli.main, [*args, "--workspace-root", str(tmp_path / "work")])
    assert result.exit_code == 0, result.output
    receipt, workspace_root = runs[0]
    assert {key: receipt[key] for key in saved} == saved
    assert workspace_root == tmp_path / "work"
    # Going back to that client finds exactly what it wrote.
    assert json.loads(path.read_text()) == saved
    assert [entry.name for entry in root.iterdir() if entry.is_dir()] == ["execution-connections"]

    path.chmod(0o644)
    exposed = CliRunner().invoke(cli.main, [*args, "--workspace-root", str(tmp_path / "work")])
    assert exposed.exit_code != 0 and "private" in exposed.output and len(runs) == 1


def test_receipt_write_conflict_preserves_original(tmp_path):
    state = ConnectionState(tmp_path)
    key = uuid.uuid4().hex
    state.write("connections", key, {"token": "original"})
    with pytest.raises(ConnectionError):
        state.write("connections", key, {"token": "different"})
    assert state.read("connections", key) == {"token": "original"}


@pytest.mark.parametrize("mode", [0o777, 0o755])
def test_unsafe_existing_state_directory_is_rejected(tmp_path, mode):
    directory = tmp_path / "unsafe"
    directory.mkdir(mode=mode)
    directory.chmod(mode)
    with pytest.raises(ConnectionError, match="private"):
        ConnectionState(directory)


def test_attempt_secrets_survive_failed_credential_persistence(tmp_path, monkeypatch):
    # Completion must never precede durable credential publication.
    state = ConnectionState(tmp_path)
    attempt = str(uuid.uuid4())
    pending = {
        "server": "https://service.example.test",
        "request": {
            "claim_attempt_id": attempt,
            "code": "claim",
            "recovery_secret": "secret",
        },
    }
    state.write("attempts", attempt, pending)

    def fail_link(*_args):
        raise OSError("disk failure")

    monkeypatch.setattr("os.link", fail_link)
    with pytest.raises(ConnectionError, match="persist"):
        state.write("connections", uuid.uuid4().hex, {"token": "host"})
    assert state.read("attempts", attempt) == pending


def test_reported_versions_match_distribution_metadata():
    metadata = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    expected = metadata["project"]["version"]
    version = CliRunner().invoke(cli.main, ["--version"])
    assert version.exit_code == 0
    assert version.output.strip().endswith("version " + expected)
    capabilities = CliRunner().invoke(cli.main, ["capabilities"])
    assert capabilities.exit_code == 0
    assert json.loads(capabilities.output)["version"] == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [(410, "revoked or has expired"), (403, "check authorization"), (None, "check authorization")],
)
def test_ended_connection_is_reported_without_server_text(tmp_path, monkeypatch, status, expected):
    from omnigent.host.connect import HostConnectError, HostProcess

    async def rejected(_self):
        raise HostConnectError("server text with synthetic-secret", status=status)

    monkeypatch.setattr(HostProcess, "run", rejected)
    receipt = {
        "token": "synthetic-token",
        "host_id": "a" * 32,
        "name": "machine",
        "server": "https://hosted.example.test",
    }
    with pytest.raises(click.ClickException) as refused:
        cli.run_host(receipt, tmp_path)
    assert refused.value.exit_code == 78
    assert expected in refused.value.message
    assert "synthetic" not in refused.value.message


def _installed(monkeypatch, versions):
    def version(package):
        if package not in versions:
            raise PackageNotFoundError(package)
        return versions[package]

    monkeypatch.setattr(release, "version", version)


def test_mixed_client_releases_stop_before_any_command(monkeypatch):
    _installed(
        monkeypatch,
        {
            "omnigent-host-client": "1.0.post2",
            "omnigent-runtime": "1.0.post1",
            "omnigent-client": "1.0.post1",
            "omnigent-protocol": "1.0.post1",
        },
    )
    result = CliRunner().invoke(cli.main, ["capabilities"])
    assert result.exit_code == 78
    assert "omnigent-host-client 1.0.post2" in result.output
    assert "omnigent-runtime 1.0.post1" in result.output
    assert "claim_api_version" not in result.output


def test_upgrading_only_the_runtime_stops_an_older_host_client(monkeypatch):
    """That client has no check of its own, so the runtime it starts must refuse."""
    from omnigent.host.connect import HostProcess
    from omnigent.host.identity import HostIdentity

    _installed(
        monkeypatch,
        {
            **dict.fromkeys(release._CLIENT_PACKAGES, "0.24.0.post3"),
            "omnigent-host-client": "0.24.0.post2",
        },
    )
    with pytest.raises(
        click.ClickException, match=r"omnigent-host-client 0\.24\.0\.post2"
    ) as error:
        HostProcess(HostIdentity("host", "laptop"), "http://127.0.0.1")
    assert error.value.exit_code == 78


@pytest.mark.parametrize(
    "versions",
    [dict.fromkeys(release._CLIENT_PACKAGES, "1.0.post2"), {}],
    ids=["release", "source"],
)
def test_one_release_or_a_source_checkout_starts(monkeypatch, versions):
    _installed(monkeypatch, versions)
    result = CliRunner().invoke(cli.main, ["capabilities"])
    assert result.exit_code == 0
    assert json.loads(result.output)["client"] == "omnigent-host"
