"""Optional short-lived Hosted execution access, independent of server code."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator

import httpx
from pydantic import BaseModel, Field, SecretStr

from ._errors import OmnigentError


class _Access(BaseModel):
    access_token: SecretStr = Field(min_length=1, max_length=16384)
    token_type: str
    expires_in: int = Field(gt=0, le=300)


class HostedAccessAuth(httpx.Auth):
    """Renew the same live execution bearer before expiry; never retry a 401.

    The caller supplies an already exchanged execution token, not an integration
    secret or original identity proof. Renewal rechecks the original authority
    and cannot extend its lifetime or select another scope/target. The caller
    still owns the original execution deadline and cancellation capability.
    """

    def __init__(
        self,
        server: str,
        *,
        access_token: str,
        access_expires_at: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._server = httpx.URL(server.rstrip("/"))
        self._token = SecretStr(access_token)
        self._expires: float = access_expires_at
        self._lock = asyncio.Lock()
        self._transport = transport

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        if (request.url.scheme, request.url.host, request.url.port) != (
            self._server.scheme,
            self._server.host,
            self._server.port,
        ):
            raise OmnigentError("Hosted authorization origin mismatch", 403)
        async with self._lock:
            if self._expires <= time.time() + 20:
                async with httpx.AsyncClient(
                    timeout=15, follow_redirects=False, trust_env=False, transport=self._transport
                ) as exchange:
                    try:
                        response = await exchange.post(
                            str(self._server).rstrip("/") + "/org/v2/execution-access-renewals",
                            headers={"Authorization": "Bearer " + self._token.get_secret_value()},
                        )
                        if response.status_code != 200:
                            raise OmnigentError(
                                "Hosted execution access renewal rejected", response.status_code
                            )
                        value = _Access.model_validate(response.json())
                        if value.token_type.lower() != "bearer":
                            raise ValueError("unsupported token type")
                    except (httpx.HTTPError, ValueError) as exc:
                        raise OmnigentError(
                            "Hosted execution access renewal unavailable", 502
                        ) from exc
                self._token = value.access_token
                self._expires = time.time() + value.expires_in
        request.headers["Authorization"] = "Bearer " + self._token.get_secret_value()
        yield request
