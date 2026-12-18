"""HTTP operations validated against the published service contract."""

from __future__ import annotations

import ipaddress
import json
from importlib.resources import files
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator

_contract = json.loads(files(__package__).joinpath("execution-v2.openapi.json").read_text())
_schemas = _contract["components"]["schemas"]


class ConnectionError(RuntimeError):
    """A stable error message that never includes credentials or response bodies."""


def validate(name: str, value: dict) -> None:
    schema = {"$ref": f"#/components/schemas/{name}", "components": {"schemas": _schemas}}
    if not Draft202012Validator(schema).is_valid(value):
        raise ConnectionError("invalid connection data")


def server_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ConnectionError("invalid service URL") from None
    try:
        loopback = host == "localhost" or bool(host and ipaddress.ip_address(host).is_loopback)
    except ValueError:
        loopback = False
    if (
        not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and port < 1)
        or parsed.scheme not in {"http", "https"}
        or (parsed.scheme == "http" and not loopback)
    ):
        raise ConnectionError("service URL requires HTTPS; HTTP is allowed only on loopback")
    return value.rstrip("/")


class HostedConnectionClient:
    def __init__(self, server: str, *, transport: httpx.BaseTransport | None = None):
        self.server = server_url(server)
        self._http = httpx.Client(
            base_url=self.server, timeout=30, follow_redirects=False, transport=transport
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._http.close()

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self._http.request(method, self.server + path, **kwargs)
            if not response.is_success:
                raise ConnectionError(
                    f"service returned HTTP {response.status_code}; retry the saved attempt"
                )
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise ConnectionError("service request failed; retry the saved attempt") from None

    def capabilities(self) -> dict:
        result = self._request("GET", "/org/v2/capabilities")
        validate("Capabilities", result)
        if result["api_version"] != "2" or not result["recoverable_claims"]:
            raise ConnectionError("service does not support recoverable claims")
        return result

    def claim(self, attempt: dict) -> dict:
        validate("ClaimRequest", attempt)
        result = self._request("POST", "/org/v2/execution-connection-claims", json=attempt)
        validate("ClaimReceipt", result)
        if result["claim_attempt_id"] != attempt["claim_attempt_id"]:
            raise ConnectionError("service returned a different claim attempt")
        return result
