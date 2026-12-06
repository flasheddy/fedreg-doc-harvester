"""CLI surface, argument validation, and internal-error guard tests."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_envelope, make_upsert, record_payload, tiny_pdf

import fedreg_doc_harvester.cli as cli
from fedreg_doc_harvester import exit_codes
from fedreg_doc_harvester.exit_codes import (
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from fedreg_doc_harvester.http import HttpClient
from fedreg_doc_harvester.ledger import Ledger


def test_help_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == EXIT_SUCCESS
    assert "usage:" in capsys.readouterr().out.lower()


def test_no_args_prints_help_and_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == EXIT_SUCCESS
    assert "usage:" in capsys.readouterr().out.lower()


def test_global_options_without_subcommand_exit_usage() -> None:
    assert cli.main(["--out-dir", "out"]) == EXIT_EX_USAGE


def test_invalid_option_exits_usage() -> None:
    assert cli.main(["--definitely-not-a-flag"]) == EXIT_EX_USAGE


def test_version_exits_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == EXIT_SUCCESS
    assert "fedreg-doc-harvester" in capsys.readouterr().out


def test_module_entrypoint_exits_success() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "fedreg_doc_harvester", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == EXIT_SUCCESS
    assert "usage:" in result.stdout.lower()


def test_module_entrypoint_without_args_prints_help() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "fedreg_doc_harvester"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == EXIT_SUCCESS
    assert "usage:" in result.stdout.lower()


def test_exit_codes_exports_exact_contract() -> None:
    values = {
        exit_codes.EXIT_SUCCESS,
        exit_codes.EXIT_SCHEMA_ERROR,
        exit_codes.EXIT_EMPTY_BATCH,
        exit_codes.EXIT_EX_USAGE,
        exit_codes.EXIT_UNAVAILABLE,
    }
    assert values == {0, 1, 3, 64, 69}
    assert set(exit_codes.__all__) == {
        "EXIT_SUCCESS",
        "EXIT_SCHEMA_ERROR",
        "EXIT_EMPTY_BATCH",
        "EXIT_EX_USAGE",
        "EXIT_UNAVAILABLE",
    }


def test_internal_error_guard_prints_prefix_and_returns_schema_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "_execute_command", explode)
    code = cli.main(["discover", "--since", "2026-11-01"])
    captured = capsys.readouterr()
    assert code == EXIT_SCHEMA_ERROR
    assert "internal error: RuntimeError: boom" in captured.err
    assert "Traceback" in captured.err


@pytest.mark.parametrize(
    "args",
    [
        ["--min-interval", "0", "discover", "--since", "2026-11-01"],
        ["--min-interval", "nan", "discover", "--since", "2026-11-01"],
        ["discover", "--since", "not-a-date"],
        ["discover", "--since", "2026-11-10", "--until", "2026-11-01"],
        ["discover", "--since", "2026-11-01", "--per-page", "0"],
        ["discover", "--since", "2026-11-01", "--per-page", "1001"],
        ["discover", "--since", "2026-11-01", "--max-pages", "0"],
        ["discover", "--since", "2026-11-01", "--lookback-days", "-1"],
        ["fetch", "--max-attempts", "0"],
        ["export", "--changed-only", "--bogus"],
    ],
)
def test_bad_arguments_exit_usage(args: list[str]) -> None:
    assert cli.main(args) == EXIT_EX_USAGE


def test_missing_since_on_empty_ledger_exits_usage(tmp_path: Path) -> None:
    assert cli.main(["--out-dir", str(tmp_path / "out"), "discover"]) == EXIT_EX_USAGE
    assert not (tmp_path / "out").exists()


def test_invalid_window_does_not_create_out_dir(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert (
        cli.main(
            [
                "--out-dir",
                str(out),
                "discover",
                "--since",
                "2026-11-10",
                "--until",
                "2026-11-01",
            ]
        )
        == EXIT_EX_USAGE
    )
    assert not out.exists()


def test_overflow_lookback_days_exits_usage(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    ledger = Ledger(out / "ledger.sqlite3")
    ledger.upsert_page([make_upsert(publication_date="2026-11-20")])
    ledger.close()

    assert (
        cli.main(
            [
                "--out-dir",
                str(out),
                "discover",
                "--lookback-days",
                str(10**20),
            ]
        )
        == EXIT_EX_USAGE
    )


def test_fetch_and_export_require_existing_ledger(tmp_path: Path) -> None:
    assert cli.main(["--out-dir", str(tmp_path / "out"), "fetch"]) == EXIT_EX_USAGE
    assert cli.main(["--out-dir", str(tmp_path / "out"), "export"]) == EXIT_EX_USAGE


def test_fetch_renders_failure_warnings_and_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with Ledger(out / "ledger.sqlite3") as ledger:
        ledger.upsert_page([make_upsert(document_number="2026-00002")])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="missing")

    def fake_client(min_interval: float) -> HttpClient:
        return HttpClient(
            transport=httpx.MockTransport(handler),
            min_interval=min_interval,
            sleep=lambda _: None,
        )

    monkeypatch.setattr(cli, "_make_http_client", fake_client)

    assert cli.main(["--out-dir", str(out), "fetch"]) == EXIT_UNAVAILABLE
    stderr = capsys.readouterr().err
    assert "fetch: failed 2026-00002" in stderr
    assert "HTTP 404" in stderr
    assert "fetch: attempted=1 done=0 failed=1 skipped_no_pdf=0" in stderr


def test_lookback_derives_since_and_until_uses_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    ledger = Ledger(out / "ledger.sqlite3")
    ledger.upsert_page([make_upsert(publication_date="2026-11-20")])
    ledger.close()

    requested: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url)
        return httpx.Response(200, json={"count": 0})

    def fake_client(min_interval: float) -> HttpClient:
        return HttpClient(
            transport=httpx.MockTransport(handler),
            min_interval=min_interval,
            sleep=lambda _: None,
        )

    monkeypatch.setattr(cli, "_make_http_client", fake_client)
    monkeypatch.setattr(
        cli,
        "_utc_now",
        lambda: datetime(2026, 11, 28, 23, 59, tzinfo=UTC),
    )

    code = cli.main(["--out-dir", str(out), "discover", "--lookback-days", "3"])
    assert code == EXIT_SUCCESS
    assert len(requested) == 1
    query = requested[0].params
    assert query["conditions[publication_date][gte]"] == "2026-11-17"
    assert query["conditions[publication_date][lte]"] == "2026-11-28"


def test_explicit_since_and_until_are_used(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "out"
    requested: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url)
        return httpx.Response(200, json=make_envelope([record_payload()]))

    def fake_client(min_interval: float) -> HttpClient:
        return HttpClient(
            transport=httpx.MockTransport(handler),
            min_interval=min_interval,
            sleep=lambda _: None,
        )

    monkeypatch.setattr(cli, "_make_http_client", fake_client)
    code = cli.main(
        [
            "--out-dir",
            str(out),
            "discover",
            "--since",
            "2026-11-01",
            "--until",
            "2026-11-02",
            "--agency",
            "sec",
            "--type",
            "RULE",
            "--term",
            "test",
        ]
    )
    assert code == 0
    query = requested[0].params
    assert query["conditions[publication_date][gte]"] == "2026-11-01"
    assert query["conditions[publication_date][lte]"] == "2026-11-02"
    assert query["conditions[agencies][]"] == "sec"
    assert query["conditions[type][]"] == "RULE"
    assert query["conditions[term]"] == "test"
    assert "discover: pages=1 new=1 changed=0 unchanged=0" in capsys.readouterr().err


def test_runs_table_logs_command_start_and_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.federalregister.gov":
            return httpx.Response(200, json=make_envelope([record_payload()]))
        return httpx.Response(200, content=tiny_pdf())

    def fake_client(min_interval: float) -> HttpClient:
        return HttpClient(
            transport=httpx.MockTransport(handler),
            min_interval=min_interval,
            sleep=lambda _: None,
        )

    monkeypatch.setattr(cli, "_make_http_client", fake_client)
    assert (
        cli.main(
            [
                "--out-dir",
                str(out),
                "discover",
                "--since",
                "2026-11-20",
                "--until",
                "2026-11-20",
            ]
        )
        == EXIT_SUCCESS
    )
    assert cli.main(["--out-dir", str(out), "fetch"]) == EXIT_SUCCESS
    assert cli.main(["--out-dir", str(out), "export"]) == EXIT_SUCCESS

    with Ledger(out / "ledger.sqlite3") as ledger:
        rows = ledger.conn.execute(
            """
            SELECT command, params_json, started_at, finished_at, exit_code, stats_json
            FROM runs ORDER BY id
            """
        ).fetchall()

    assert [row["command"] for row in rows] == ["discover", "fetch", "export"]
    for row in rows:
        assert row["started_at"]
        assert row["finished_at"]
        assert row["exit_code"] == EXIT_SUCCESS
        assert row["stats_json"] is not None
        assert isinstance(json.loads(row["params_json"]), dict)
        assert isinstance(json.loads(row["stats_json"]), dict)
    discover_params = json.loads(rows[0]["params_json"])
    assert discover_params["since"] == "2026-11-20"
    assert discover_params["until"] == "2026-11-20"


def test_cli_discover_overcap_exits_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import load_fixture

    overcap = load_fixture("documents_overcap.json")

    def fake_client(min_interval: float) -> HttpClient:
        return HttpClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=overcap)),
            min_interval=min_interval,
            sleep=lambda _: None,
        )

    monkeypatch.setattr(cli, "_make_http_client", fake_client)
    assert (
        cli.main(
            [
                "--out-dir",
                str(tmp_path / "out"),
                "discover",
                "--since",
                "2026-01-01",
            ]
        )
        == EXIT_EX_USAGE
    )
    with Ledger(tmp_path / "out" / "ledger.sqlite3") as ledger:
        row = ledger.conn.execute(
            "SELECT command, finished_at, exit_code FROM runs ORDER BY id"
        ).fetchone()
    assert row is not None
    assert row["command"] == "discover"
    assert row["finished_at"] is not None
    assert row["exit_code"] == EXIT_EX_USAGE
