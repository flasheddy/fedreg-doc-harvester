"""Standalone Federal Register document harvester."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version

UNKNOWN_VERSION = "0.0.0+unknown"


def package_version() -> str:
    """Return the installed distribution version with a source-tree fallback."""
    try:
        return distribution_version("fedreg-doc-harvester")
    except PackageNotFoundError:
        return UNKNOWN_VERSION


__all__ = ["package_version"]
