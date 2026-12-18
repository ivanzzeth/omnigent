"""Export small pure helpers without moving their upstream source files."""

from __future__ import annotations

import argparse
import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXPORTS = {
    "omnigent/protocol/repository_workspace.py": (
        "omnigent/server/managed_hosts.py",
        {"is_repo_workspace", "parse_repo_workspace"},
    ),
    "omnigent/protocol/attachment_notices.py": (
        "omnigent/inner/native_attachments.py",
        {"reject_authored_framework_notices", "UNRESOLVED_ATTACHMENT_MARKER_PATTERN"},
    ),
    "omnigent/protocol/access_levels.py": (
        "omnigent/server/auth.py",
        {"LEVEL_READ", "LEVEL_EDIT", "LEVEL_MANAGE", "LEVEL_OWNER"},
    ),
    "omnigent/protocol/host_labels.py": (
        "omnigent/server/managed_hosts.py",
        {"REQUESTED_HOST_ID_LABEL_KEY"},
    ),
    "omnigent/protocol/session_labels.py": (
        "omnigent/stores/conversation_store/__init__.py",
        {"SIDE_CHAT_LABEL_KEY", "SIDE_CHAT_SOURCE_LABEL_KEY"},
    ),
    "omnigent/protocol/url_redaction.py": ("omnigent/diagnostics.py", {"redact_url"}),
    "omnigent/protocol/limits.py": ("omnigent/db/db_models.py", {"LABEL_VALUE_MAX_LEN"}),
}


def render(source: str, roots: set[str]) -> str:
    source_text = (REPO_ROOT / source).read_text()
    tree = ast.parse(source_text)
    nodes = {}
    imports = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)):
            nodes[node.name] = node
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    nodes[target.id] = node
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = (node, alias)
    selected = set()
    required_imports = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in imports:
            required_imports.add(name)
        elif name in nodes and name not in selected:
            selected.add(name)
            pending.extend(
                child.id
                for child in ast.walk(nodes[name])
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
            )
    if not roots <= selected:
        raise ValueError(f"upstream export missing in {source}")
    output = [
        f'"""Generated from {source}.\n\nRun scripts/export_client_protocol.py. Do not edit.\n"""',
        "from __future__ import annotations",
    ]
    for name in sorted(required_imports):
        node, alias = imports[name]
        if isinstance(node, ast.Import):
            output.append(ast.unparse(ast.Import(names=[alias])))
        else:
            module = node.module
            if module == "omnigent.db.db_models" and alias.name == "LABEL_VALUE_MAX_LEN":
                module = "omnigent.protocol.limits"
            elif module and module.startswith(
                ("omnigent.db.", "omnigent.server.", "omnigent.stores.")
            ):
                raise ValueError("upstream helper acquired a service implementation dependency")
            output.append(
                ast.unparse(ast.ImportFrom(module=module, names=[alias], level=node.level))
            )
    emitted = set()
    for node in tree.body:
        if any(nodes[name] is node for name in selected) and id(node) not in emitted:
            for dependency in ast.walk(node):
                modules = (
                    [dependency.module or ""]
                    if isinstance(dependency, ast.ImportFrom)
                    else [alias.name for alias in dependency.names]
                    if isinstance(dependency, ast.Import)
                    else []
                )
                if any(
                    module.startswith(("omnigent.db", "omnigent.server", "omnigent.stores"))
                    for module in modules
                ):
                    raise ValueError(
                        "upstream helper acquired a service implementation dependency"
                    )
            output.append(ast.get_source_segment(source_text, node) or ast.unparse(node))
            emitted.add(id(node))
    return "\n\n".join(output) + "\n"


def export(*, check: bool) -> None:
    for target, (source, roots) in EXPORTS.items():
        expected = render(source, roots)
        path = REPO_ROOT / target
        if check:
            if not path.exists() or normalized(path.read_text()) != normalized(expected):
                raise ValueError(f"client export stale: {target}; regenerate from upstream")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expected)


def normalized(source: str) -> tuple[list[str], list[str]]:
    """Formatting and import sorting do not create another definition authority."""
    nodes = ast.parse(source).body
    return (
        sorted(ast.dump(node) for node in nodes if isinstance(node, (ast.Import, ast.ImportFrom))),
        [ast.dump(node) for node in nodes if not isinstance(node, (ast.Import, ast.ImportFrom))],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    export(check=parser.parse_args().check)
