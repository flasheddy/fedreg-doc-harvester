"""CSV and Parquet exports from the ledger."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast

import pyarrow as pa
import pyarrow.parquet as pq

from fedreg_doc_harvester.api import DocumentRecord, canonical_json
from fedreg_doc_harvester.boundary import atomic_write_bytes, atomic_write_text
from fedreg_doc_harvester.exit_codes import EXIT_EMPTY_BATCH, EXIT_SUCCESS
from fedreg_doc_harvester.ledger import Ledger

COLUMNS = (
    "document_number",
    "publication_date",
    "type",
    "title",
    "abstract",
    "action",
    "agency_names",
    "agency_slugs",
    "docket_ids",
    "regulation_id_numbers",
    "citation",
    "start_page",
    "end_page",
    "page_length",
    "effective_on",
    "comments_close_on",
    "html_url",
    "pdf_url",
    "pdf_sha256",
    "pdf_bytes",
    "pdf_path",
    "fetch_status",
    "fetch_error",
    "first_seen_at",
    "last_changed_at",
)
HASH_FIELDS = (
    "content_hash",
    "fetch_status",
    "pdf_sha256",
    "pdf_bytes",
    "pdf_path",
    "fetch_error",
)

PARQUET_SCHEMA = pa.schema(
    [
        pa.field("document_number", pa.string(), nullable=False),
        pa.field("publication_date", pa.date32(), nullable=False),
        pa.field("type", pa.string(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("abstract", pa.string()),
        pa.field("action", pa.string()),
        pa.field("agency_names", pa.list_(pa.string())),
        pa.field("agency_slugs", pa.list_(pa.string())),
        pa.field("docket_ids", pa.list_(pa.string()), nullable=False),
        pa.field("regulation_id_numbers", pa.list_(pa.string()), nullable=False),
        pa.field("citation", pa.string()),
        pa.field("start_page", pa.int64()),
        pa.field("end_page", pa.int64()),
        pa.field("page_length", pa.int64()),
        pa.field("effective_on", pa.date32()),
        pa.field("comments_close_on", pa.date32()),
        pa.field("html_url", pa.string(), nullable=False),
        pa.field("pdf_url", pa.string()),
        pa.field("pdf_sha256", pa.string()),
        pa.field("pdf_bytes", pa.int64()),
        pa.field("pdf_path", pa.string()),
        pa.field("fetch_status", pa.string()),
        pa.field("fetch_error", pa.string()),
        pa.field("first_seen_at", pa.string(), nullable=False),
        pa.field("last_changed_at", pa.string(), nullable=False),
    ]
)


@dataclass(frozen=True)
class ExportStats:
    rows: int
    exit_code: int


@dataclass(frozen=True)
class ExportRow:
    values: Mapping[str, Any]
    row_hash: str
    exported_row_hash: str | None


def row_hash(payload: Mapping[str, Any]) -> str:
    hashed = {key: payload.get(key) for key in HASH_FIELDS}
    return hashlib.sha256(canonical_json(hashed).encode("utf-8")).hexdigest()


def build_row(row: sqlite3.Row) -> ExportRow:
    raw = json.loads(str(row["raw_json"]))
    record = DocumentRecord.model_validate(raw)
    agencies = record.agencies or []
    agency_names = [agency.name if agency.name else agency.raw_name for agency in agencies]
    agency_slugs = [agency.slug if agency.slug else None for agency in agencies]

    values: dict[str, Any] = {
        "document_number": record.document_number,
        "publication_date": record.publication_date,
        "type": record.type,
        "title": record.title,
        "abstract": record.abstract,
        "action": record.action,
        "agency_names": agency_names,
        "agency_slugs": agency_slugs,
        "docket_ids": record.docket_ids or [],
        "regulation_id_numbers": record.regulation_id_numbers or [],
        "citation": record.citation,
        "start_page": record.start_page,
        "end_page": record.end_page,
        "page_length": record.page_length,
        "effective_on": record.effective_on,
        "comments_close_on": record.comments_close_on,
        "html_url": record.html_url,
        "pdf_url": record.pdf_url,
        "pdf_sha256": row["pdf_sha256"],
        "pdf_bytes": row["pdf_bytes"],
        "pdf_path": row["pdf_path"],
        "fetch_status": row["fetch_status"],
        "fetch_error": row["fetch_error"],
        "first_seen_at": row["first_seen_at"],
        "last_changed_at": row["last_changed_at"],
    }
    return ExportRow(
        values=values,
        row_hash=row_hash(
            {
                "content_hash": row["content_hash"],
                "fetch_status": row["fetch_status"],
                "pdf_sha256": row["pdf_sha256"],
                "pdf_bytes": row["pdf_bytes"],
                "pdf_path": row["pdf_path"],
                "fetch_error": row["fetch_error"],
            }
        ),
        exported_row_hash=row["exported_row_hash"],
    )


def _csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        elements = cast(list[Any], value)
        return ";".join("" if element is None else str(element) for element in elements)
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _write_csv(path: Path, rows: Sequence[ExportRow]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow([_csv_value(row.values[column]) for column in COLUMNS])
    atomic_write_text(path, buffer.getvalue())


def _write_parquet(path: Path, rows: Sequence[ExportRow]) -> None:
    data: dict[str, list[Any]] = {
        column: [row.values[column] for row in rows] for column in COLUMNS
    }
    table = pa.Table.from_pydict(  # pyright: ignore[reportUnknownMemberType]
        data, schema=PARQUET_SCHEMA
    )
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")  # pyright: ignore[reportUnknownMemberType]
    atomic_write_bytes(path, buffer.getvalue())


def _unique_part(out_dir: Path, stem: str, suffix: str) -> Path:
    """Return a per-run temp path in ``out_dir`` so parallel exports cannot collide."""
    return out_dir / f".{stem}.{uuid.uuid4().hex}{suffix}"


def export_documents(
    ledger: Ledger,
    out_dir: Path,
    *,
    changed_only: bool,
) -> ExportStats:
    rows = [build_row(row) for row in ledger.export_rows()]
    if changed_only:
        selected = [row for row in rows if row.exported_row_hash != row.row_hash]
    else:
        if not rows:
            return ExportStats(rows=0, exit_code=EXIT_EMPTY_BATCH)
        selected = rows

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = "changes" if changed_only else "documents"
    csv_path = out_dir / f"{stem}.csv"
    parquet_path = out_dir / f"{stem}.parquet"
    csv_part = _unique_part(out_dir, stem, ".csv.part")
    parquet_part = _unique_part(out_dir, stem, ".parquet.part")

    try:
        _write_csv(csv_part, selected)
        _write_parquet(parquet_part, selected)
        csv_part.replace(csv_path)
        parquet_part.replace(parquet_path)
    except BaseException:
        csv_part.unlink(missing_ok=True)
        parquet_part.unlink(missing_ok=True)
        raise

    ledger.set_exported_row_hashes(
        {str(row.values["document_number"]): row.row_hash for row in selected}
    )
    return ExportStats(rows=len(selected), exit_code=EXIT_SUCCESS)
