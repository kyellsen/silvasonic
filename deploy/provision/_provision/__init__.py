"""Workstation station-provisioning modules (ADR-0057, package ND2).

Standard library only (Python 3.12+). Imports ``silvasonic_layout``,
``silvasonic_slot``, ``scripts/model_assets.py``, and ``deploy/native/install.py``
directly from the repository without duplicating their logic.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

#: Root directory of the Silvasonic repository.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]

#: Default slot-bundle signing keyring shipped in the repository (ADR-0057 §2.4).
DEFAULT_KEYRING_PATH: Path = REPO_ROOT / "deploy" / "image" / "keyring" / "slot-keyring.pem"

#: Default persistence table (single source of truth, ADR-0057 §2.2).
DEFAULT_PERSISTENCE_TSV: Path = REPO_ROOT / "deploy" / "image" / "persistence.tsv"

_INSTALL_MODULE_CACHE: ModuleType | None = None


def load_abp4_install_module() -> ModuleType:
    """Import ``deploy/native/install.py`` (abp4) directly without copying its code."""
    global _INSTALL_MODULE_CACHE
    if _INSTALL_MODULE_CACHE is not None:
        return _INSTALL_MODULE_CACHE
    install_path = REPO_ROOT / "deploy" / "native" / "install.py"
    if not install_path.is_file():
        raise RuntimeError(f"abp4 installer not found at {install_path}")
    spec = importlib.util.spec_from_file_location("silvasonic_native_install", install_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot create module spec for {install_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["silvasonic_native_install"] = module
    spec.loader.exec_module(module)
    _INSTALL_MODULE_CACHE = module
    return module


def ensure_repo_import_paths() -> None:
    """Add stdlib-only sibling trees to ``sys.path`` for standalone execution."""
    candidates = (
        REPO_ROOT / "deploy" / "layout",
        REPO_ROOT / "deploy" / "slot" / "usr" / "local" / "libexec",
        REPO_ROOT / "scripts",
    )
    for directory in candidates:
        path_str = str(directory)
        if directory.is_dir() and path_str not in sys.path:
            sys.path.insert(0, path_str)


ensure_repo_import_paths()
