"""Runtime source of truth for the omnigent version.

``VERSION`` is the version string the runtime imports directly — the CLI
(``--version``), the server's ``/api/version`` endpoint, and the
host/runner ``hello`` frames all read this same value. Importing the
constant (rather than reading ``importlib.metadata``) means the version is
correct regardless of how the package was installed.

This constant mirrors the canonical ``[project].version`` in
``pyproject.toml``; a pre-commit hook (``scripts/sync_version_py.py``) keeps
the two in sync, so releases are cut by bumping pyproject alone (via
``scripts/update_versions.py``).
"""

from importlib.metadata import PackageNotFoundError, version

VERSION = "0.24.0.post4"

# Released together and pinned to each other; see the packages' own metadata.
_CLIENT_PACKAGES = (
    "omnigent-host-client",
    "omnigent-runtime",
    "omnigent-client",
    "omnigent-protocol",
)


def client_release_problem() -> str | None:
    """Say which client packages an upgrade left behind, if any.

    Installing a newer runtime replaces the packages it depends on, but not the
    host client that depends on it: pip reports the conflict, still installs and
    exits zero. The mix would surface later as an unrelated error.
    """
    installed = {}
    for package in _CLIENT_PACKAGES:
        try:
            installed[package] = version(package)
        except PackageNotFoundError:
            continue  # A source checkout or full product install has no such metadata.
    if "omnigent-host-client" not in installed or len(set(installed.values())) == 1:
        return None
    found = "\n".join(f"  {package} {value}" for package, value in installed.items())
    return (
        f"client packages from different releases are installed:\n{found}\n"
        "Install all four from the same release, then try again."
    )
