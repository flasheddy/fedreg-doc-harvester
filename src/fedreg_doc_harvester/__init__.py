"""Standalone Federal Register document harvester."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version


def package_version() -> str:
    """Return the installed distribution version with a source-tree fallback."""
    try:
        return distribution_version("fedreg-doc-harvester")
    except PackageNotFoundError:
        return "0.1.0"


__all__ = ["package_version"]
