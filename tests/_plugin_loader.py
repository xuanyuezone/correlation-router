"""Shared loader: import the repo-root ``__init__.py`` as the ``correlation_router`` module.

The plugin ships as a single root ``__init__.py`` (the form the Hermes plugin
loader imports); tests load it by path so no repackaging is involved.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_ROOT = Path(__file__).resolve().parents[1]


def load_plugin() -> ModuleType:
    name = "correlation_router"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, _ROOT / "__init__.py")
    if spec is None or spec.loader is None:  # pragma: no cover - malformed install
        raise ImportError(f"cannot load plugin from {_ROOT / '__init__.py'}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
