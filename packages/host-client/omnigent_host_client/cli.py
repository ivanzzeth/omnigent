"""Generic host enrollment and reconnect CLI."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import secrets
import time
import uuid
from pathlib import Path

import click
from filelock import FileLock, Timeout

from omnigent.version import VERSION, client_release_problem
from omnigent_host_client.client import (
    ConnectionError,
    HostedConnectionClient,
    server_url,
    validate,
)
from omnigent_host_client.state import ConnectionState, read_earlier_connection


@click.group()
@click.version_option(VERSION)
def main():
    """Connect this computer to an explicitly selected hosted service."""
    problem = client_release_problem()
    if problem is not None:
        error = click.ClickException(problem)
        error.exit_code = 78
        raise error


@main.command()
def capabilities():
    """Print local client capabilities for product launchers."""
    click.echo(
        json.dumps({"client": "omnigent-host", "version": VERSION, "claim_api_version": "2"})
    )


def run_host(receipt: dict, workspace_root: Path | None) -> None:
    from omnigent.harnesses.codex_native.executable import ManagedCodex
    from omnigent.host import crash_reporting
    from omnigent.host.connect import HostConnectError, HostProcess
    from omnigent.host.identity import HostIdentity

    previous = os.environ.get("OMNIGENT_HOST_TOKEN")
    os.environ["OMNIGENT_HOST_TOKEN"] = receipt["token"]
    restore_signals = crash_reporting.install_host_signal_handlers()
    try:
        host = HostProcess(
            HostIdentity(host_id=receipt["host_id"], name=receipt["name"]),
            receipt["server"],
            repository_root=(workspace_root or Path.home() / ".omnigent" / "repositories")
            .expanduser()
            .absolute(),
            managed_codex=ManagedCodex(),
        )
        crash_reporting.set_hangup_callback(host.signal_runners_finish_work)
        try:
            asyncio.run(host.run())
        except HostConnectError as exc:
            error = click.ClickException(
                "host connection was revoked or has expired; retrying will not help, "
                "request a new claim code and connect again"
                if exc.status == 410
                else "host connection rejected; check authorization and service compatibility"
            )
            error.exit_code = 78
            raise error from None
    finally:
        crash_reporting.set_hangup_callback(None)
        restore_signals()
        if previous is None:
            os.environ.pop("OMNIGENT_HOST_TOKEN", None)
        else:
            os.environ["OMNIGENT_HOST_TOKEN"] = previous


@main.command()
@click.option("--server", required=True)
@click.option(
    "--state-dir", type=click.Path(path_type=Path), default="~/.omnigent/host-connections"
)
@click.option("--code", help="One-time claim code; omit to enter without terminal echo.")
@click.option("--claim-attempt", help="Recover an attempt whose reply or local write was lost.")
@click.option("--connection", help="Reconnect an already saved connection.")
@click.option("--workspace-root", type=click.Path(path_type=Path))
def connect(server, state_dir, code, claim_attempt, connection, workspace_root):
    """Claim this computer, recover an interrupted claim, or reconnect."""
    try:
        server = server_url(server)
        if sum(bool(value) for value in (code, claim_attempt, connection)) > 1:
            raise ConnectionError("choose only one of code, claim-attempt or connection")
        receipt = read_earlier_connection(state_dir, connection) if connection else None
        if receipt is not None and workspace_root is None:
            raise ConnectionError(
                "this connection was saved by an earlier client; pass --workspace-root with "
                "the directory that client used, or its existing workspaces are not found"
            )
        if receipt is None:
            state = ConnectionState(state_dir)
        if connection:
            receipt = receipt or state.read("connections", connection)
        else:
            if claim_attempt:
                saved = state.read("attempts", claim_attempt)
                if saved.get("server") != server:
                    raise ConnectionError("saved attempt belongs to another service")
                if saved.get("connection"):
                    receipt = state.read("connections", saved["connection"])
                else:
                    attempt = saved["request"]
            else:
                code = code or click.prompt("Claim code", hide_input=True)
                attempt = {
                    "code": code,
                    "claim_attempt_id": str(uuid.uuid4()),
                    "recovery_secret": secrets.token_urlsafe(32),
                    "detection": {"os": platform.system(), "architecture": platform.machine()},
                }
                validate("ClaimRequest", attempt)
                state.write(
                    "attempts", attempt["claim_attempt_id"], {"server": server, "request": attempt}
                )
        if receipt is None:
            click.echo(f"Claim attempt: {attempt['claim_attempt_id']}")
            lock = state.root / "attempts" / f"{uuid.UUID(attempt['claim_attempt_id']).hex}.lock"
            with FileLock(lock):
                with HostedConnectionClient(server) as client:
                    client.capabilities()
                    receipt = {**client.claim(attempt), "server": server}
                state.write("connections", receipt["id"], receipt)
                state.finish_attempt(attempt["claim_attempt_id"], receipt)
        validate("ClaimReceipt", receipt)
        if receipt.get("server") != server:
            raise ConnectionError("saved connection belongs to another service")
        if receipt["expires_at"] <= time.time():
            raise ConnectionError("connection credential expired; request a new authorization")
        click.echo(f"Connection: {receipt['id']}")
        # Two processes on one connection would keep replacing each other's tunnel.
        lock = FileLock(state_dir.expanduser() / f"{receipt['id']}.lock", timeout=0)
        try:
            lock.acquire()
        except Timeout:
            raise ConnectionError("this connection is already running on this computer") from None
        with lock:
            run_host(receipt, workspace_root)
    except ConnectionError as exc:
        error = click.ClickException(str(exc))
        if connection:
            # Nothing was asked of the network yet, so starting again cannot help.
            error.exit_code = 78
        raise error from None
    except (KeyError, TypeError, ValueError):
        raise click.ClickException("invalid saved connection state") from None
