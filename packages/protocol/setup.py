import importlib
import sys
from pathlib import Path

directory = Path(__file__).resolve().parent
sys.path.insert(
    0, str(directory if (directory / "component_build.py").exists() else directory.parent)
)
importlib.import_module("component_build").component_setup(directory)
