"""The SDK owns renewal transport; it never forwards a proof or retries writes."""

import asyncio
import time

import httpx
import pytest
from omnigent_client._errors import OmnigentError
from omnigent_client.hosted_auth import HostedAccessAuth


@pytest.mark.asyncio
async def test_one_renewal_for_concurrent_requests():
    renewals = []

    def exchange(request):
        renewals.append(request)
        assert request.url.path == "/org/v2/execution-access-renewals"
        assert request.content == b""
        assert request.headers["Authorization"] == "Bearer initial-token"
        return httpx.Response(
            200, json={"access_token": "renewed-token", "token_type": "Bearer", "expires_in": 300}
        )

    auth = HostedAccessAuth(
        "https://hosted.example",
        access_token="initial-token",
        access_expires_at=int(time.time()) + 1,
        transport=httpx.MockTransport(exchange),
    )
    async with httpx.AsyncClient(
        auth=auth,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=dict(r.headers))),
    ) as client:
        responses = await asyncio.gather(
            *[client.get("https://hosted.example/v1/sessions/original") for _ in range(3)]
        )
    assert len(renewals) == 1
    assert all(r.json()["authorization"] == "Bearer renewed-token" for r in responses)
    assert "initial-token" not in repr(auth) and "renewed-token" not in repr(auth)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308, 401, 403, 503])
async def test_renewal_refuses_redirect_revocation_and_outage(status):
    calls = []

    def exchange(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://hosted.example/unexpected"})

    auth = HostedAccessAuth(
        "https://hosted.example",
        access_token="private-token",
        access_expires_at=int(time.time()) + 1,
        transport=httpx.MockTransport(exchange),
    )
    async with httpx.AsyncClient(
        auth=auth, transport=httpx.MockTransport(lambda r: pytest.fail("protected write was sent"))
    ) as client:
        with pytest.raises(OmnigentError) as error:
            await client.post("https://hosted.example/v1/sessions", json={})
    assert "private-token" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_wrong_origin_and_protected_401_do_not_trigger_retry():
    calls = []
    auth = HostedAccessAuth(
        "https://hosted.example",
        access_token="private-token",
        access_expires_at=int(time.time()) + 300,
        transport=httpx.MockTransport(lambda r: pytest.fail("unexpected renewal")),
    )

    def protected(request):
        calls.append(request)
        return httpx.Response(401)

    async with httpx.AsyncClient(auth=auth, transport=httpx.MockTransport(protected)) as client:
        with pytest.raises(OmnigentError):
            await client.get("https://other.example/v1/sessions")
        assert (
            await client.post("https://hosted.example/v1/sessions", json={})
        ).status_code == 401
    assert len(calls) == 1
