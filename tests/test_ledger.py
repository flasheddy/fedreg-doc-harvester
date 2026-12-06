"""Ledger schema, upsert counting, and file-row transition tests."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import make_record, make_upsert, record_payload

import fedreg_doc_harvester.ledger as ledger_module
from fedreg_doc_harvester.api import DocumentUpsert
from fedreg_doc_harvester.ledger import Ledger


def _file_row(ledger: Ledger, document_number: str) -> tuple[Any, ...]:
    row = ledger.conn.execute(
        """
        SELECT pdf_url, status, sha256, bytes, path, attempts, last_error,
               last_http_status, fetched_at
        FROM files WHERE document_number = ?
        """,
        (document_number,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_schema_version_and_tables(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    try:
        version = ledger.conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == 1
        tables = {
            row[0]
            for row in ledger.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"documents", "files", "fetch_failures", "runs"} <= tables
        assert ledger.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        ledger.close()


def test_initialize_failure_closes_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = sqlite3.connect
    connections: list[sqlite3.Connection] = []

    def tracking_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    def fail_initialize(_self: Ledger) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(ledger_module.sqlite3, "connect", tracking_connect)
    monkeypatch.setattr(Ledger, "_initialize", fail_initialize)

    with pytest.raises(RuntimeError, match="boom"):
        Ledger(tmp_path / "broken.sqlite3")

    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_new_document_with_pdf_creates_pending_file(ledger: Ledger) -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    ledger.upsert_page([make_upsert()], now=now)
    row = _file_row(ledger, "2026-23619")
    assert row[0].endswith("2026-23619.pdf")
    assert row[1] == "pending"
    assert row[5] == 0
    assert row[2:] == (None, None, None, 0, None, None, None)


def test_new_document_without_pdf_creates_no_pdf_file(ledger: Ledger) -> None:
    ledger.upsert_page([make_upsert(pdf_url=None)])
    row = _file_row(ledger, "2026-23619")
    assert row[0] is None
    assert row[1] == "no_pdf"
    assert row[5] == 0


def test_pdf_url_a_to_b_resets_fetch_state(ledger: Ledger) -> None:
    ledger.upsert_page([make_upsert()])
    ledger.mark_done(
        "2026-23619",
        sha256="a" * 64,
        byte_count=123,
        path="files/aa/" + "a" * 64 + ".pdf",
        fetched_at=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
    )
    changed = make_upsert(
        pdf_url="https://www.govinfo.gov/content/pkg/FR-2026-11-21/pdf/2026-23619.pdf"
    )
    counts = ledger.upsert_page([changed])
    assert counts == (0, 1, 0)
    row = _file_row(ledger, "2026-23619")
    assert row[0] == "https://www.govinfo.gov/content/pkg/FR-2026-11-21/pdf/2026-23619.pdf"
    assert row[1] == "pending"
    assert row[2:8] == (None, None, None, 0, None, None)
    assert row[8] is None


def test_pdf_url_null_to_a_resets_to_pending(ledger: Ledger) -> None:
    ledger.upsert_page([make_upsert(pdf_url=None)])
    assert _file_row(ledger, "2026-23619")[1] == "no_pdf"

    ledger.upsert_page([make_upsert()])
    row = _file_row(ledger, "2026-23619")
    assert row[0].endswith("2026-23619.pdf")
    assert row[1] == "pending"
    assert row[5] == 0


def test_pdf_url_a_to_null_resets_to_no_pdf(ledger: Ledger) -> None:
    ledger.upsert_page([make_upsert()])
    ledger.upsert_page([make_upsert(pdf_url=None)])
    row = _file_row(ledger, "2026-23619")
    assert row[0] is None
    assert row[1] == "no_pdf"
    assert row[2:] == (None, None, None, 0, None, None, None)


def test_pdf_url_unchanged_leaves_file_row_untouched(ledger: Ledger) -> None:
    ledger.upsert_page([make_upsert()])
    ledger.record_failure(
        "2026-23619",
        "https://www.govinfo.gov/old.pdf",
        attempted_at=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        http_status=500,
        error="HTTP 500",
    )
    before = _file_row(ledger, "2026-23619")
    ledger.upsert_page([make_upsert(title="Changed title only")])
    after = _file_row(ledger, "2026-23619")
    assert before == after
    assert after[1] == "failed"
    assert after[5] == 1


def test_document_hash_unchanged_bumps_last_seen_only(ledger: Ledger) -> None:
    first = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    second = datetime(2026, 11, 28, 13, 0, tzinfo=UTC)
    ledger.upsert_page([make_upsert()], now=first)
    ledger.upsert_page([make_upsert()], now=second)
    row = ledger.conn.execute(
        """
        SELECT content_hash, first_seen_at, last_seen_at, last_changed_at
        FROM documents WHERE document_number = '2026-23619'
        """
    ).fetchone()
    assert row is not None
    assert row[1] == first.isoformat()
    assert row[2] == second.isoformat()
    assert row[3] == first.isoformat()


def test_document_hash_changed_updates_raw_json_and_last_changed(ledger: Ledger) -> None:
    first = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    second = datetime(2026, 11, 28, 13, 0, tzinfo=UTC)
    ledger.upsert_page([make_upsert()], now=first)
    ledger.upsert_page([make_upsert(title="Revised")], now=second)
    row = ledger.conn.execute(
        """
        SELECT title, raw_json, first_seen_at, last_seen_at, last_changed_at
        FROM documents WHERE document_number = '2026-23619'
        """
    ).fetchone()
    assert row is not None
    assert row[0] == "Revised"
    assert '"title": "Revised"' in row[1]
    assert row[2] == first.isoformat()
    assert row[3] == second.isoformat()
    assert row[4] == second.isoformat()


def test_fetch_failures_history_is_never_deleted(ledger: Ledger) -> None:
    ledger.upsert_page([make_upsert()])
    ledger.record_failure(
        "2026-23619",
        "https://www.govinfo.gov/a.pdf",
        attempted_at=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        http_status=404,
        error="HTTP 404",
    )
    ledger.upsert_page([make_upsert(pdf_url="https://www.govinfo.gov/b.pdf")])
    count = ledger.conn.execute("SELECT COUNT(*) FROM fetch_failures").fetchone()[0]
    assert count == 1


def test_max_publication_date_and_empty(ledger: Ledger) -> None:
    assert ledger.is_empty()
    assert ledger.max_publication_date() is None
    ledger.upsert_page(
        [
            make_upsert(document_number="2026-00001", publication_date="2026-11-19"),
            make_upsert(document_number="2026-00002", publication_date="2026-11-21"),
        ]
    )
    assert not ledger.is_empty()
    assert ledger.max_publication_date() == date(2026, 11, 21)


def test_upsert_accepts_raw_payload_and_preserves_fields(ledger: Ledger) -> None:
    record = make_record()
    raw = record_payload()
    raw["custom_field"] = {"kept": True}
    upsert = DocumentUpsert.from_record(record, raw=raw)
    ledger.upsert_page([upsert])
    stored = ledger.conn.execute(
        "SELECT raw_json FROM documents WHERE document_number = ?",
        (record.document_number,),
    ).fetchone()[0]
    assert '"custom_field"' in stored
    assert '"kept": true' in stored
