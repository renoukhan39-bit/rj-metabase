"""Dynamic auto-discovery registry for isolated R37 platform feature routers."""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter

from features.common import R37FeatureContext

_FEATURE_FILE_RE = re.compile(r"^f(\d{2})_.*\.py$")


def discover_feature_routers() -> list[
    tuple[str, Callable[[R37FeatureContext], APIRouter]]
]:
    """Auto-discover all installed fXX_*.py feature routers in deterministic order."""
    pkg_dir = Path(__file__).resolve().parent
    discovered: list[tuple[str, Callable[[R37FeatureContext], APIRouter]]] = []
    for path in sorted(pkg_dir.glob("f*.py")):
        match = _FEATURE_FILE_RE.match(path.name)
        if not match:
            continue
        fnum = match.group(1)
        mod = importlib.import_module(f"features.{path.stem}")
        builder = getattr(mod, f"build_f{fnum}_router", None)
        feature_id = getattr(mod, "FEATURE_ID", f"R37-F{fnum}")
        if callable(builder):
            discovered.append((feature_id, builder))
    return discovered


__all__ = ["R37FeatureContext", "discover_feature_routers"]
