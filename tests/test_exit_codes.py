"""Unit tests for canonical exit codes and CLI usage mapping."""

from __future__ import annotations

from fedreg_doc_harvester.cli import main
from fedreg_doc_harvester.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)


def test_canonical_exit_code_values() -> None:
    assert {
        EXIT_SUCCESS,
        EXIT_SCHEMA_ERROR,
        EXIT_EMPTY_BATCH,
        EXIT_EX_USAGE,
        EXIT_UNAVAILABLE,
    } == {0, 1, 3, 64, 69}


def test_invalid_arguments_map_to_ex_usage() -> None:
    assert main(["--definitely-not-a-command"]) == EXIT_EX_USAGE
