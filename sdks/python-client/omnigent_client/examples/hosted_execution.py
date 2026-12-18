"""Use a source-bound execution token with the native session SDK."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
from pathlib import Path

import httpx

from omnigent_client import OmnigentClient, OmnigentError


async def execute(args: argparse.Namespace, token: str) -> dict[str, object]:
    async with OmnigentClient(
        args.server, headers={"Authorization": f"Bearer {token}", "X-Org-Id": args.org}
    ) as client:
        if args.command == "create":
            session = await client.sessions.create(
                Path(args.bundle).read_bytes(), host_id=args.host, workspace=args.workspace
            )
            return {
                "session_id": session.id,
                "runner_id": session.runner_id,
                "status": session.status,
            }
        if args.command == "input":
            return await client.sessions.post_event(
                args.session,
                {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": args.text}],
                    },
                },
            )
        if args.command == "cancel":
            return await client.sessions.post_event(
                args.session, {"type": "stop_session", "data": {}}
            )
        session = await client.sessions.get(
            args.session, include_liveness=False, include_live_status=False, include_usage=False
        )
        return {
            "session_id": session.id,
            "runner_id": session.runner_id,
            "status": session.status,
            "items": session.items,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--org", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--bundle", required=True)
    create.add_argument("--host", required=True)
    create.add_argument("--workspace", required=True)
    for command in ("input", "cancel", "snapshot"):
        sub = commands.add_parser(command)
        sub.add_argument("--session", required=True)
        if command == "input":
            sub.add_argument("--text", required=True)
    args = parser.parse_args()
    token = os.environ.get("OMNIGENT_EXECUTION_TOKEN") or getpass.getpass("Execution token: ")
    try:
        result = asyncio.run(execute(args, token))
    except OmnigentError as exc:
        parser.exit(1, f"Execution request rejected (HTTP {exc.status_code}).\n")
    except (httpx.HTTPError, ValueError, OSError):
        parser.exit(1, "Execution transport or input rejected.\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
