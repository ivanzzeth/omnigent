"""Claim through the SDK, persist the identity, then reconnect with the CLI."""

from __future__ import annotations

import argparse
import getpass
import json
import secrets
import uuid
from pathlib import Path

from omnigent_host_client.client import (
    ConnectionError,
    HostedConnectionClient,
    server_url,
    validate,
)
from omnigent_host_client.state import ConnectionState


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    attempt_id = str(uuid.uuid4())
    persisted = False
    try:
        server = server_url(args.server)
        state = ConnectionState(args.state_dir)
        request = {
            "code": getpass.getpass("Claim code: "),
            "claim_attempt_id": attempt_id,
            "recovery_secret": secrets.token_urlsafe(32),
            "detection": {},
        }
        validate("ClaimRequest", request)
        state.write("attempts", attempt_id, {"server": server, "request": request})
        persisted = True
        with HostedConnectionClient(server) as client:
            client.capabilities()
            receipt = {**client.claim(request), "server": server}
        state.write("connections", receipt["id"], receipt)
        state.finish_attempt(attempt_id, receipt)
    except ConnectionError as exc:
        recovery = f" Recover with --claim-attempt {attempt_id}." if persisted else ""
        parser.exit(1, f"{exc}.{recovery}\n")
    print(json.dumps({key: receipt[key] for key in ("id", "org_id", "host_id")}))


if __name__ == "__main__":
    main()
