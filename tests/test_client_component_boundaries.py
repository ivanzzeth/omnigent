"""Distribution ownership preserves upstream paths without shipping service implementations."""

from pathlib import Path

import pytest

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
    ):
        assert forbidden not in combined
    assert not any(name.endswith(".sqlalchemy_store") for name in combined)
    assert not any(name.startswith("omnigent.server.routes.sessions.") for name in combined)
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
