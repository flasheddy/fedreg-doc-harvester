"""Shared offline fixtures and helpers for the harvester test suite."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from fedreg_doc_harvester.api import DocumentRecord, DocumentUpsert
from fedreg_doc_harvester.ledger import Ledger

FIXTURES = Path(__file__).parent / "fixtures"
Handler = Callable[[httpx.Request], httpx.Response]


def load_fixture(name: str) -> dict[str, Any]:
    """Load one captured API fixture as a JSON object."""
    return cast(
        dict[str, Any],
        json.loads((FIXTURES / name).read_text(encoding="utf-8")),
    )


def tiny_pdf() -> bytes:
    return (FIXTURES / "tiny.pdf").read_bytes()


def record_payload(
    document_number: str = "2026-23619",
    *,
    publication_date: str = "2026-11-20",
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "document_number": document_number,
        "publication_date": publication_date,
        "type": "Notice",
        "title": "Notice of Receipt of Complaint",
        "abstract": "A test abstract.",
        "action": "Notice.",
        "agencies": [
            {
                "raw_name": "INTERNATIONAL TRADE COMMISSION",
                "name": "International Trade Commission",
                "slug": "international-trade-commission",
            }
        ],
        "docket_ids": ["ITC-2026-001"],
        "regulation_id_numbers": ["1234-AB56"],
        "citation": "91 FR 75346",
        "start_page": 75346,
        "end_page": 75347,
        "page_length": 2,
        "effective_on": None,
        "comments_close_on": None,
        "html_url": (
            f"https://www.federalregister.gov/documents/2026/11/20/{document_number}/notice"
        ),
        "pdf_url": (f"https://www.govinfo.gov/content/pkg/FR-2026-11-20/pdf/{document_number}.pdf"),
    }
    payload.update(overrides)
    return payload


def make_record(**overrides: Any) -> DocumentRecord:
    return DocumentRecord.model_validate(record_payload(**overrides))


def make_upsert(record: DocumentRecord | None = None, **overrides: Any) -> DocumentUpsert:
    if record is None:
        record = make_record(**overrides)
    raw: dict[str, Any] = record.model_dump(mode="json", exclude_none=False)
    return DocumentUpsert.from_record(record, raw=raw)


def make_envelope(
    records: list[dict[str, Any]],
    *,
    count: int | None = None,
    next_page_url: str | None = None,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "count": len(records) if count is None else count,
        "results": records,
    }
    if next_page_url is not None:
        envelope["next_page_url"] = next_page_url
    return envelope


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    db = Ledger(tmp_path / "ledger.sqlite3")
    yield db
    db.close()
