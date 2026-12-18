"""Read a session in an explicitly selected hosted organization."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os

import httpx

from omnigent_client import OmnigentClient, OmnigentError


async def read_session(
    server: str, organization: str, session_id: str, token: str
) -> dict[str, str | None]:
    """Use a user/org credential, never the computer's tunnel credential."""
    async with OmnigentClient(
        server, headers={"Authorization": f"Bearer {token}", "X-Org-Id": organization}
    ) as client:
        session = await client.sessions.get(
            session_id,
            include_items=False,
            include_liveness=False,
            include_live_status=False,
            include_usage=False,
        )
        return {"session_id": session.id, "title": session.title, "status": session.status}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True)
    parser.add_argument("--org", required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    token = os.environ.get("OMNIGENT_USER_TOKEN") or getpass.getpass(
        "User or organization token: "
    )
    try:
        result = asyncio.run(read_session(args.server, args.org, args.session, token))
    except OmnigentError as exc:
        parser.exit(
            1, f"SDK request rejected (HTTP {exc.status_code}); check identity and organization.\n"
        )
    except (httpx.HTTPError, ValueError):
        parser.exit(
            1, "SDK transport or input rejected; check the service URL and credential format.\n"
        )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
