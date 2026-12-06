"""Package version helper: installed lookup and unknown-distribution fallback."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError

import pytest

import fedreg_doc_harvester
from fedreg_doc_harvester import UNKNOWN_VERSION, package_version


def test_package_version_reads_installed_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fake_version(name: str) -> str:
        seen.append(name)
        return "1.2.3"

    monkeypatch.setattr(fedreg_doc_harvester, "distribution_version", fake_version)

    assert package_version() == "1.2.3"
    assert seen == ["fedreg-doc-harvester"]


def test_package_version_falls_back_when_distribution_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(fedreg_doc_harvester, "distribution_version", missing)

    assert package_version() == "0.0.0+unknown"
    assert UNKNOWN_VERSION == "0.0.0+unknown"
