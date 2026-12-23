"""Distribution ownership preserves upstream paths without shipping service implementations."""

import ast
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from packages.component_build import resolve_modules
from scripts import export_client_protocol
from scripts.export_client_protocol import export

ROOT = Path(__file__).resolve().parents[1]


def test_shared_exports_match_their_upstream_authority():
    export(check=True)


def test_client_components_have_disjoint_sources_and_no_backend_implementations():
    protocol = resolve_modules(ROOT / "packages/protocol", ROOT)
    runtime = resolve_modules(ROOT / "packages/runtime", ROOT)
    assert protocol and runtime and not protocol & runtime
    combined = protocol | runtime
    for forbidden in (
        "omnigent.server.app",
        "omnigent.server.auth",
        "omnigent.server.host_registry",
        "omnigent.db.db_models",
        "omnigent.db.utils",
        "omnigent.stores.host_store",
        "omnigent.gadgets.service",
        "omnigent.gadgets.access",
        "omnigent.gadgets.accounts",
    ):
        assert forbidden not in combined
    assert not any(name.endswith(".sqlalchemy_store") for name in combined)
    assert not any(name.startswith("omnigent.server.routes.sessions.") for name in combined)
    assert not any(name.startswith("omnigent.gadgets.") for name in runtime)
    assert "omnigent.server.schemas" in protocol
    assert "omnigent.runtime.workflow" in runtime


@pytest.mark.parametrize(
    "dependency",
    ["from omnigent.db.db_models import SqlUser", "import omnigent.server.app"],
)
def test_upstream_export_rejects_new_local_service_dependencies(tmp_path, monkeypatch, dependency):
    authority = tmp_path / "authority.py"
    authority.write_text(f"def shared():\n    {dependency}\n    return 1\n")
    monkeypatch.setattr(export_client_protocol, "REPO_ROOT", tmp_path)
    with pytest.raises(ValueError, match="service implementation dependency"):
        export_client_protocol.render("authority.py", {"shared"})


def test_workspace_context_keeps_original_identity():
    from omnigent.db import current_workspace_id as package_current
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.protocol.workspace_context import current_workspace_id as shared_current

    assert package_current is current_workspace_id is shared_current
    original = current_workspace_id()
    with workspace_scope(917):
        assert package_current() == shared_current() == 917
    assert current_workspace_id() == original


@pytest.mark.asyncio
async def test_sdk_affinity_recovery_does_not_load_cloud_services(monkeypatch):
    import sys

    import httpx
    from omnigent_client import OmnigentClient

    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
    from omnigent.session_host import SessionRoutingTransport, get_session_host, set_session_host

    sid = "94a2d032f6c0466e909174ea976e84ad"
    for name in ("omnigent.server.managed_hosts", "omnigent.stores.conversation_store"):
        monkeypatch.setitem(sys.modules, name, None)
    seen = []

    def reply(request):
        seen.append(request)
        session = {"id": sid, "agent_id": "agent", "status": "idle", "created_at": 0}
        if "include_liveness" in request.url.params:
            return httpx.Response(
                200,
                json={
                    **session,
                    "labels": {
                        "omnigent.sandbox.requested_host_id": "owner",
                    },
                },
            )
        if request.headers.get(OMNIGENT_SLICE_KEY_HEADER) != "owner":
            return httpx.Response(400, json={"error": {"code": "wrong_replica"}})
        return httpx.Response(200, json=session)

    set_session_host(sid, None)
    try:
        transport = SessionRoutingTransport(transport=httpx.MockTransport(reply))
        async with OmnigentClient(
            "https://service.example.test/api/2.0/omnigent", transport=transport
        ) as client:
            assert (await client.sessions.get(sid)).id == sid
            assert (await client.sessions.get(sid)).id == sid
        assert len(seen) == 4 and get_session_host(sid) == "owner"
    finally:
        set_session_host(sid, None)


def test_host_exit_context_redacts_without_product_diagnostics(monkeypatch):
    import sys

    from omnigent.host import crash_reporting

    monkeypatch.setitem(sys.modules, "omnigent.diagnostics", None)
    monkeypatch.setattr(
        crash_reporting._state, "daemon_target", "https://user:secret@host/path?token=secret"
    )
    assert crash_reporting._context_attrs()["daemon_target"] == "https://host/path"


def test_client_build_does_not_require_product_generated_build_info(monkeypatch):
    generated = ROOT / "omnigent/_build_info.py"
    original = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda path: False if path == generated else original(path)
    )
    runtime = resolve_modules(ROOT / "packages/runtime", ROOT)
    assert "omnigent._build_info" not in runtime


def _re2_requirements(manifest):
    if manifest == "pyproject.toml":
        lines = tomllib.loads((ROOT / manifest).read_text())["project"]["dependencies"]
    else:
        lines = (ROOT / manifest).read_text().splitlines()
    parsed = map(Requirement, filter(None, lines))
    return [requirement for requirement in parsed if requirement.name == "google-re2"]


@pytest.mark.parametrize("manifest", ["pyproject.toml", "packages/runtime/requirements.txt"])
@pytest.mark.parametrize(
    ("sys_platform", "kernel", "release_installable"),
    [
        ("darwin", "Darwin Kernel Version 22.6.0: root:xnu-8796", False),  # macOS 13
        ("darwin", "Darwin Kernel Version 23.6.0: root:xnu-10063", False),  # macOS 14
        ("darwin", "Darwin Kernel Version 24.0.0: root:xnu-11215", True),  # macOS 15
        ("linux", "#100-Ubuntu SMP PREEMPT_DYNAMIC Version 22.", True),
    ],
)
def test_install_never_builds_re2_from_source_on_older_macos(
    manifest, sys_platform, kernel, release_installable
):
    """google-re2 1.1.20261208 has no wheel below macOS 15; its sdist needs re2 headers."""
    environment = {"sys_platform": sys_platform, "platform_version": kernel}
    constraints = [
        requirement.specifier
        for requirement in _re2_requirements(manifest)
        if requirement.marker is None or requirement.marker.evaluate(environment)
    ]
    assert all(spec.contains("1.1.20251105") for spec in constraints)
    assert all(spec.contains("1.1.20261208") for spec in constraints) is release_installable


def test_release_dependencies_never_order_the_kernel_release():
    """pip parses both sides of ``platform_release < "24"`` as versions.

    A Linux kernel such as ``6.8.0-100-generic`` is not one, so every pip aborts the
    whole install there, even when another marker clause already excludes Linux.
    """
    manifests = [ROOT / "pyproject.toml", *(ROOT / "packages").glob("*/requirements.txt")]
    assert len(manifests) > 1
    for manifest in manifests:
        declared = [
            line
            for line in manifest.read_text().splitlines()
            if "platform_release" in line and not line.lstrip().startswith("#")
        ]
        assert not declared, manifest


def _imported_on_load(source: Path) -> set[str]:
    """Omnigent modules a file needs as soon as it is imported."""
    found: set[str] = set()
    pending: list[ast.AST] = list(ast.parse(source.read_text()).body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.If) and "TYPE_CHECKING" not in ast.unparse(node.test):
            pending += [*node.body, *node.orelse]
    return {name for name in found if name.startswith("omnigent.")}


def test_installed_client_has_every_module_it_imports_on_load() -> None:
    """A new module missing from the lists breaks only the installed wheels, at launch."""
    shipped = resolve_modules(ROOT / "packages/runtime", ROOT) | resolve_modules(
        ROOT / "packages/protocol", ROOT
    )
    missing = {
        (name, needed)
        for name in shipped
        for needed in _imported_on_load(ROOT / (name.replace(".", "/") + ".py"))
        if (ROOT / (needed.replace(".", "/") + ".py")).is_file() and needed not in shipped
    }
    assert missing == set()
