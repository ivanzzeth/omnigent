"""Use setuptools' module builder with explicit, disjoint source ownership."""

from __future__ import annotations

import fnmatch
import json
import shutil
from pathlib import Path


def resolve_modules(directory: Path, root: Path) -> set[str]:
    """Resolve explicit modules and directory ownership using standard glob matching."""
    declaration = json.loads((directory / "modules.json").read_text())
    patterns = declaration["include"] if isinstance(declaration, dict) else declaration
    excludes = declaration.get("exclude", []) if isinstance(declaration, dict) else []
    concrete = {name for name in patterns if not any(char in name for char in "*?[")}
    selectors = set(patterns) - concrete
    if selectors:
        for path in (root / "omnigent").rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            name = ".".join(path.relative_to(root).with_suffix("").parts)
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in selectors):
                concrete.add(name)
    concrete = {
        name
        for name in concrete
        if not any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes)
    }
    for name in concrete:
        if not (root / (name.replace(".", "/") + ".py")).is_file():
            raise ValueError(f"component source missing: {name}")
    return concrete


def component_setup(directory: Path) -> None:
    from setuptools import setup
    from setuptools.command.build_py import build_py

    root = directory / "src" if (directory / "src").is_dir() else directory.parent.parent
    owned = resolve_modules(directory, root)
    contracts_file = directory / "client_contract_modules.json"
    if not contracts_file.exists():
        contracts_file = directory.parent / "client_contract_modules.json"
    contracts = set(json.loads(contracts_file.read_text()))
    forbidden = ("omnigent.server.", "omnigent.db.", "omnigent.stores.", "omnigent.connections.")
    if any(name.startswith(forbidden) and name not in contracts for name in owned) or any(
        name.endswith(".sqlalchemy_store") for name in owned
    ):
        raise ValueError("client component includes a service implementation")
    assets_path = directory / "assets.json"
    assets = json.loads(assets_path.read_text()) if assets_path.exists() else []

    class OwnedModules(build_py):
        def run(self):
            destination = Path(self.build_lib) / "omnigent"
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            elif destination.exists():
                shutil.rmtree(destination)
            super().run()
            for name in assets:
                source = root / name
                if not source.resolve().is_relative_to((root / "omnigent").resolve()):
                    raise ValueError("component asset escapes its source tree")
                if source.suffix == ".py" or name.startswith(
                    ("omnigent/server/", "omnigent/db/", "omnigent/stores/")
                ):
                    raise ValueError("component asset bypasses module ownership")
                target = Path(self.build_lib) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)

        def find_modules(self):
            return [
                entry
                for entry in super().find_modules()
                if ".".join(entry[:2]).strip(".") in owned
            ]

    setup(
        packages=[],
        py_modules=sorted(owned),
        package_dir={"": "src" if root == directory / "src" else str(root)},
        include_package_data=False,
        cmdclass={"build_py": OwnedModules},
    )
