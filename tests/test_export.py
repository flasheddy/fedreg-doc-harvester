"""Export schema, CSV/Parquet parity, and change-baseline tests."""

from __future__ import annotations

import csv
import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import make_upsert

import fedreg_doc_harvester.export as export_module
from fedreg_doc_harvester.exit_codes import EXIT_EMPTY_BATCH, EXIT_SUCCESS
from fedreg_doc_harvester.export import COLUMNS, export_documents
from fedreg_doc_harvester.ledger import Ledger


def _seed(ledger: Ledger) -> None:
    ledger.upsert_page(
        [
            make_upsert(
                document_number="2026-00001",
                publication_date="2026-11-19",
                agencies=[
                    {"name": "Alpha", "raw_name": "ALPHA", "slug": "alpha"},
                    {"name": None, "raw_name": "Beta Raw", "slug": None},
                    {"name": None, "raw_name": None, "slug": None},
                ],
            ),
            make_upsert(
                document_number="2026-00002",
                publication_date="2026-11-20",
                title="Second document",
            ),
            make_upsert(
                document_number="2026-00003",
                publication_date="2026-11-21",
                pdf_url=None,
                docket_ids=None,
                regulation_id_numbers=None,
            ),
        ]
    )
    ledger.mark_done(
        "2026-00001",
        sha256="a" * 64,
        byte_count=218,
        path=f"files/aa/{'a' * 64}.pdf",
        fetched_at=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
    )
    ledger.record_failure(
        "2026-00002",
        "https://www.govinfo.gov/content/pkg/FR-2026-11-20/pdf/2026-00002.pdf",
        attempted_at=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
        http_status=404,
        error="HTTP 404",
    )


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        assert reader.fieldnames is not None
        return list(reader.fieldnames), cast(list[dict[str, str]], rows)


def _read_table(path: Path) -> pa.Table:
    return pq.read_table(path)  # pyright: ignore[reportUnknownMemberType]


def _field_nullable(schema: pa.Schema, name: str) -> bool:
    return bool(schema.field(name).nullable)  # pyright: ignore[reportUnknownMemberType]


def test_full_export_column_order_and_values(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    stats = export_documents(ledger, tmp_path, changed_only=False)
    assert stats.rows == 3
    assert stats.exit_code == EXIT_SUCCESS

    header, rows = _read_csv(tmp_path / "documents.csv")
    assert tuple(header) == COLUMNS
    assert [row["document_number"] for row in rows] == [
        "2026-00001",
        "2026-00002",
        "2026-00003",
    ]
    assert rows[0]["publication_date"] == "2026-11-19"
    assert rows[0]["agency_names"] == "Alpha;Beta Raw;"
    assert rows[0]["agency_slugs"] == "alpha;;"
    assert rows[0]["pdf_sha256"] == "a" * 64
    assert rows[0]["pdf_bytes"] == "218"
    assert rows[0]["fetch_status"] == "done"
    assert rows[0]["fetch_error"] == ""
    assert rows[1]["fetch_status"] == "failed"
    assert rows[1]["fetch_error"] == "HTTP 404"
    assert rows[2]["fetch_status"] == "no_pdf"

    raw = (tmp_path / "documents.csv").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")


def test_parquet_schema_matches_columns_and_nullable_lists(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    export_documents(ledger, tmp_path, changed_only=False)
    table = _read_table(tmp_path / "documents.parquet")
    assert table.column_names == list(COLUMNS)

    schema = table.schema
    assert schema.field("publication_date").type == pa.date32()  # pyright: ignore[reportUnknownMemberType]
    assert schema.field("start_page").type == pa.int64()  # pyright: ignore[reportUnknownMemberType]
    assert schema.field("pdf_bytes").type == pa.int64()  # pyright: ignore[reportUnknownMemberType]
    assert schema.field("agency_names").type == pa.list_(pa.string())  # pyright: ignore[reportUnknownMemberType]
    assert schema.field("agency_names").type.value_field.nullable  # pyright: ignore[reportUnknownMemberType]
    assert schema.field("effective_on").type == pa.date32()  # pyright: ignore[reportUnknownMemberType]
    assert schema.field("first_seen_at").type == pa.string()  # pyright: ignore[reportUnknownMemberType]

    for name in (
        "document_number",
        "publication_date",
        "type",
        "title",
        "html_url",
        "first_seen_at",
        "last_changed_at",
        "docket_ids",
        "regulation_id_numbers",
    ):
        assert not _field_nullable(schema, name), name
    for name in (
        "abstract",
        "action",
        "agency_names",
        "agency_slugs",
        "citation",
        "pdf_url",
        "pdf_sha256",
        "pdf_bytes",
        "pdf_path",
        "fetch_status",
        "fetch_error",
    ):
        assert _field_nullable(schema, name), name

    agency_names = table.column("agency_names")[0].as_py()
    agency_slugs = table.column("agency_slugs")[0].as_py()
    assert agency_names == ["Alpha", "Beta Raw", None]
    assert agency_slugs == ["alpha", None, None]
    assert table.column("docket_ids")[2].as_py() == []
    assert table.column("regulation_id_numbers")[2].as_py() == []
    assert table.column("pdf_bytes")[0].as_py() == 218
    assert table.column("pdf_bytes")[2].as_py() is None


def test_csv_round_trip_matches_parquet(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    export_documents(ledger, tmp_path, changed_only=False)
    _, rows = _read_csv(tmp_path / "documents.csv")
    table = _read_table(tmp_path / "documents.parquet")
    assert len(rows) == table.num_rows
    for index, row in enumerate(rows):
        assert row["document_number"] == table.column("document_number")[index].as_py()
        assert int(row["start_page"]) == table.column("start_page")[index].as_py()


def test_full_export_sets_every_exported_row_hash(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    export_documents(ledger, tmp_path, changed_only=False)
    rows = ledger.conn.execute(
        "SELECT exported_row_hash FROM documents ORDER BY document_number"
    ).fetchall()
    assert len(rows) == 3
    assert all(row[0] is not None for row in rows)
    assert len({row[0] for row in rows}) == 3


def test_changed_only_zero_rows_writes_headers_and_leaves_documents_alone(
    ledger: Ledger, tmp_path: Path
) -> None:
    _seed(ledger)
    export_documents(ledger, tmp_path, changed_only=False)
    documents_csv = (tmp_path / "documents.csv").read_bytes()
    documents_parquet = (tmp_path / "documents.parquet").read_bytes()

    stats = export_documents(ledger, tmp_path, changed_only=True)
    assert stats.rows == 0
    assert stats.exit_code == EXIT_SUCCESS
    header, rows = _read_csv(tmp_path / "changes.csv")
    assert tuple(header) == COLUMNS
    assert rows == []
    table = _read_table(tmp_path / "changes.parquet")
    assert table.num_rows == 0
    assert table.column_names == list(COLUMNS)
    assert (tmp_path / "documents.csv").read_bytes() == documents_csv
    assert (tmp_path / "documents.parquet").read_bytes() == documents_parquet


def test_fetch_state_change_appears_in_changed_export(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    export_documents(ledger, tmp_path, changed_only=False)
    documents_csv = (tmp_path / "documents.csv").read_bytes()

    ledger.record_failure(
        "2026-00003",
        "https://www.govinfo.gov/content/pkg/FR-2026-11-21/pdf/2026-00003.pdf",
        attempted_at=datetime(2026, 11, 28, 13, 0, tzinfo=UTC),
        http_status=500,
        error="HTTP 500",
    )
    stats = export_documents(ledger, tmp_path, changed_only=True)
    assert stats.rows == 1
    _, rows = _read_csv(tmp_path / "changes.csv")
    assert len(rows) == 1
    assert rows[0]["document_number"] == "2026-00003"
    assert rows[0]["fetch_status"] == "failed"
    assert rows[0]["fetch_error"] == "HTTP 500"
    assert (tmp_path / "documents.csv").read_bytes() == documents_csv


def test_base_exception_cleans_part_files(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(ledger)

    def explode(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(export_module, "_write_parquet", explode)
    with pytest.raises(KeyboardInterrupt):
        export_documents(ledger, tmp_path, changed_only=False)
    assert not list(tmp_path.glob("*.part"))
    assert not (tmp_path / "documents.csv").exists()
    assert not (tmp_path / "documents.parquet").exists()


def test_unique_part_names_never_repeat(tmp_path: Path) -> None:
    names = {
        export_module._unique_part(tmp_path, "documents", ".csv.part")  # pyright: ignore[reportPrivateUsage]
        for _ in range(100)
    }
    assert len(names) == 100
    assert all(name.parent == tmp_path for name in names)
    assert all(name.name.endswith(".csv.part") for name in names)


def test_export_writes_through_unique_temp_paths(
    ledger: Ledger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(ledger)
    seen: list[Path] = []
    original = export_module._write_csv  # pyright: ignore[reportPrivateUsage]

    def spy(path: Path, rows: Sequence[export_module.ExportRow]) -> None:
        seen.append(path)
        assert path.parent == tmp_path
        assert path.name.endswith(".csv.part")
        original(path, rows)

    monkeypatch.setattr(export_module, "_write_csv", spy)  # pyright: ignore[reportPrivateUsage]
    export_documents(ledger, tmp_path, changed_only=False)
    export_documents(ledger, tmp_path, changed_only=False)

    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert not list(tmp_path.glob("*.part"))
    assert (tmp_path / "documents.csv").is_file()
    assert (tmp_path / "documents.parquet").is_file()


def test_export_does_not_reuse_a_preexisting_part_file(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    sentinel = tmp_path / "documents.csv.part"
    sentinel.write_text("sentinel", encoding="utf-8")

    export_documents(ledger, tmp_path, changed_only=False)

    assert sentinel.read_text(encoding="utf-8") == "sentinel"
    assert (tmp_path / "documents.csv").is_file()
    assert (tmp_path / "documents.parquet").is_file()


def test_empty_ledger_full_export_exits_empty_batch(ledger: Ledger, tmp_path: Path) -> None:
    stats = export_documents(ledger, tmp_path, changed_only=False)
    assert stats.rows == 0
    assert stats.exit_code == EXIT_EMPTY_BATCH
    assert not (tmp_path / "documents.csv").exists()
    assert not (tmp_path / "documents.parquet").exists()


def test_empty_ledger_changed_only_writes_empty_files(ledger: Ledger, tmp_path: Path) -> None:
    stats = export_documents(ledger, tmp_path, changed_only=True)
    assert stats.exit_code == EXIT_SUCCESS
    header, rows = _read_csv(tmp_path / "changes.csv")
    assert tuple(header) == COLUMNS
    assert rows == []
    assert _read_table(tmp_path / "changes.parquet").num_rows == 0


def test_row_hash_ignores_timestamps_but_tracks_fetch_state(ledger: Ledger, tmp_path: Path) -> None:
    _seed(ledger)
    export_documents(ledger, tmp_path, changed_only=False)
    ledger.conn.execute("UPDATE documents SET last_seen_at = '2099-01-01T00:00:00+00:00'")
    ledger.conn.commit()
    assert export_documents(ledger, tmp_path, changed_only=True).rows == 0

    ledger.mark_done(
        "2026-00002",
        sha256="b" * 64,
        byte_count=10,
        path=f"files/bb/{'b' * 64}.pdf",
        fetched_at=datetime(2026, 11, 28, 14, 0, tzinfo=UTC),
    )
    assert export_documents(ledger, tmp_path, changed_only=True).rows == 1


def test_export_row_hash_is_sha256_of_canonical_payload() -> None:
    """The helper is exercised through change tracking; this anchors the algorithm."""
    from fedreg_doc_harvester.export import row_hash

    payload = {
        "content_hash": "abc",
        "fetch_status": "done",
        "pdf_sha256": "def",
        "pdf_bytes": 3,
        "pdf_path": "files/de/fdef.pdf",
        "fetch_error": None,
    }
    expected = hashlib.sha256(
        b'{"content_hash":"abc","fetch_error":null,"fetch_status":"done",'
        b'"pdf_bytes":3,"pdf_path":"files/de/fdef.pdf","pdf_sha256":"def"}'
    ).hexdigest()
    assert row_hash(payload) == expected
