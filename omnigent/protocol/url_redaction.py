"""Generated from omnigent/diagnostics.py.

Run scripts/export_client_protocol.py. Do not edit.
"""

from __future__ import annotations

import re


def redact_url(url: str | None) -> str | None:
    """Strip userinfo and query/fragment from a URL so it's safe to print.

    A ``--server`` value could carry embedded basic-auth (``https://user:pass@h``)
    or a query token; the snapshot is meant to be pasted into a bug report, so
    keep only scheme + host + port + path.

    Operates on the raw string with no ``urlsplit`` — that would (a) raise
    ``ValueError`` on a malformed IPv6 URL, leaving a fallback that leaks the
    credentials, and (b) misparse scheme-less ``user:pass@host`` inputs. String
    surgery instead scrubs uniformly regardless of shape:

    1. cut everything from the first ``?`` or ``#`` (query + fragment);
    2. drop a ``user:pass@`` prefix from the authority (the part before the
       first ``/`` after any scheme), preserving IPv6 ``[...]`` brackets and
       host casing.
    """
    if not url:
        return url

    # 1. Drop query + fragment (works on well-formed and scheme-less inputs).
    without_qf = re.split(r"[?#]", url, maxsplit=1)[0]

    # 2. Split an optional ``scheme://`` prefix, then strip userinfo from the
    #    authority (up to the next ``/``). Also handles a scheme-less authority.
    m = re.match(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)?(?P<rest>.*)", without_qf, re.DOTALL)
    assert m is not None  # the pattern always matches
    scheme = m.group("scheme") or ""
    rest = m.group("rest")

    authority, sep, path = rest.partition("/")
    authority = authority.rsplit("@", 1)[-1]  # drop ``user:pass@`` if present
    return f"{scheme}{authority}{sep}{path}"
