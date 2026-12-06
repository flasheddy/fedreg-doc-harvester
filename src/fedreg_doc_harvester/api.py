"""Federal Register querying, validation, hashing, and discovery."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlparse

from httpx import InvalidURL, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from fedreg_doc_harvester.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from fedreg_doc_harvester.http import HostNotAllowed, HttpClient, TransportFailure

if TYPE_CHECKING:
    from fedreg_doc_harvester.ledger import Ledger

API_BASE_URL = "https://www.federalregister.gov/api/v1/documents.json"
API_RESULT_CAP = 10_000
DOCUMENT_NUMBER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DOCUMENT_FIELDS = (
    "document_number",
    "publication_date",
    "type",
    "title",
    "abstract",
    "action",
    "agencies",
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
)


def is_valid_document_number(value: str) -> bool:
    return (
        DOCUMENT_NUMBER_PATTERN.fullmatch(value) is not None
        and "/" not in value
        and "\\" not in value
        and ".." not in value
    )


class Agency(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    raw_name: str | None = None
    slug: str | None = None


class DocumentRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    document_number: str
    publication_date: date
    type: str
    title: str
    html_url: str

    abstract: str | None = None
    action: str | None = None
    agencies: list[Agency] | None = None
    docket_ids: list[str] | None = None
    regulation_id_numbers: list[str] | None = None
    citation: str | None = None
    start_page: int | None = None
    end_page: int | None = None
    page_length: int | None = None
    effective_on: date | None = None
    comments_close_on: date | None = None
    pdf_url: str | None = None

    @field_validator("document_number")
    @classmethod
    def _validate_document_number(cls, value: str) -> str:
        if not is_valid_document_number(value):
            raise ValueError(
                "must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ "
                "and must not contain '/', '\\', or '..'"
            )
        return value


class Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: int = Field(ge=0)
    results: list[dict[str, object]] | None = None
    next_page_url: str | None = None

    @model_validator(mode="after")
    def _validate_shape(self) -> Envelope:
        if self.results is None:
            if self.count == 0:
                self.results = []
            else:
                raise ValueError("results is required when count > 0")
        if self.next_page_url is not None:
            parsed = urlparse(self.next_page_url)
            if parsed.scheme != "https" or parsed.hostname != "www.federalregister.gov":
                raise ValueError("next_page_url must be an https://www.federalregister.gov/ URL")
        return self


def _normalized_content(record: DocumentRecord) -> dict[str, object]:
    def iso(value: date | None) -> str | None:
        return value.isoformat() if value is not None else None

    agencies = None
    if record.agencies is not None:
        agencies = [
            {"name": item.name, "raw_name": item.raw_name, "slug": item.slug}
            for item in record.agencies
        ]

    return {
        "document_number": record.document_number,
        "publication_date": record.publication_date.isoformat(),
        "type": record.type,
        "title": record.title,
        "abstract": record.abstract,
        "action": record.action,
        "agencies": agencies,
        "docket_ids": record.docket_ids,
        "regulation_id_numbers": record.regulation_id_numbers,
        "citation": record.citation,
        "start_page": record.start_page,
        "end_page": record.end_page,
        "page_length": record.page_length,
        "effective_on": iso(record.effective_on),
        "comments_close_on": iso(record.comments_close_on),
        "html_url": record.html_url,
        "pdf_url": record.pdf_url,
    }


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(record: DocumentRecord) -> str:
    return hashlib.sha256(canonical_json(_normalized_content(record)).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DocumentUpsert:
    document_number: str
    publication_date: date
    type: str
    title: str
    pdf_url: str | None
    raw_json: str
    content_hash: str

    @classmethod
    def from_record(
        cls,
        record: DocumentRecord,
        *,
        raw: Mapping[str, object] | None = None,
    ) -> DocumentUpsert:
        raw_value = dict(raw) if raw is not None else record.model_dump(mode="json")
        return cls(
            document_number=record.document_number,
            publication_date=record.publication_date,
            type=record.type,
            title=record.title,
            pdf_url=record.pdf_url,
            raw_json=json.dumps(raw_value, ensure_ascii=False, sort_keys=True),
            content_hash=content_hash(record),
        )


@dataclass(frozen=True)
class DiscoverOptions:
    since: date
    until: date
    agencies: tuple[str, ...] = field(default_factory=tuple)
    types: tuple[str, ...] = field(default_factory=tuple)
    term: str | None = None
    per_page: int = 1000
    max_pages: int | None = None


@dataclass(frozen=True)
class DiscoverStats:
    pages: int
    new: int
    changed: int
    unchanged: int
    exit_code: int


class ApiError(Exception):
    def __init__(self, exit_code: int, message: str) -> None:
        self.exit_code = exit_code
        super().__init__(message)


def build_discover_url(options: DiscoverOptions) -> str:
    params: list[tuple[str, str]] = [
        ("order", "oldest"),
        ("per_page", str(options.per_page)),
    ]
    params.extend(("fields[]", name) for name in DOCUMENT_FIELDS)
    params.append(("conditions[publication_date][gte]", options.since.isoformat()))
    params.append(("conditions[publication_date][lte]", options.until.isoformat()))
    params.extend(("conditions[agencies][]", value) for value in options.agencies)
    params.extend(("conditions[type][]", value) for value in options.types)
    if options.term:
        params.append(("conditions[term]", options.term))
    return f"{API_BASE_URL}?{urlencode(params)}"


def _validation_message(
    page: int,
    exc: ValidationError,
    document_number: str | None = None,
) -> str:
    error = exc.errors()[0]
    location = ".".join(str(part) for part in error["loc"])
    field_name = location or "<record>"
    number = document_number or "<unknown>"
    return f"schema error: page {page} document_number={number} field={field_name}: {error['msg']}"


def _result_cap_message(options: DiscoverOptions, count: int) -> str:
    return (
        f"query returned {count} documents, above API_RESULT_CAP={API_RESULT_CAP} "
        f"for window {options.since.isoformat()}..{options.until.isoformat()}; "
        "narrow --since/--until or add filters"
    )


def _raise_for_http(response: Response) -> None:
    status = int(response.status_code)
    if 200 <= status < 300:
        return
    if status in (400, 422):
        raise ApiError(EXIT_EX_USAGE, f"API rejected the query with HTTP {status}")
    raise ApiError(EXIT_UNAVAILABLE, f"API request failed with HTTP {status}")


def _fetch_page(http: HttpClient, url: str, page_number: int) -> Envelope:
    """Request one page, mapping transport, status, and envelope failures to ``ApiError``."""
    try:
        response = http.get(url)
    except InvalidURL as exc:
        raise ApiError(EXIT_UNAVAILABLE, f"invalid URL: {exc}") from exc
    except HostNotAllowed as exc:
        raise ApiError(EXIT_UNAVAILABLE, str(exc)) from exc
    except TransportFailure as exc:
        raise ApiError(EXIT_UNAVAILABLE, f"transport error: {exc}") from exc

    _raise_for_http(response)

    try:
        raw_envelope = response.json()
    except ValueError as exc:
        raise ApiError(
            EXIT_UNAVAILABLE,
            f"API returned a non-JSON body for page {page_number}",
        ) from exc

    try:
        return Envelope.model_validate(raw_envelope)
    except ValidationError as exc:
        raise ApiError(
            EXIT_SCHEMA_ERROR,
            _validation_message(page_number, exc),
        ) from exc


def _page_items(envelope: Envelope, page_number: int) -> list[DocumentUpsert]:
    """Validate every record on a page into ledger-ready upserts."""
    items: list[DocumentUpsert] = []
    for raw_record in envelope.results or []:
        try:
            record = DocumentRecord.model_validate(raw_record)
        except ValidationError as exc:
            number_value = raw_record.get("document_number")
            number = str(number_value) if number_value is not None else None
            raise ApiError(
                EXIT_SCHEMA_ERROR,
                _validation_message(page_number, exc, number),
            ) from exc
        items.append(DocumentUpsert.from_record(record, raw=raw_record))
    return items


def discover(
    ledger: Ledger,
    http: HttpClient,
    options: DiscoverOptions,
) -> DiscoverStats:
    initial_empty = ledger.is_empty()
    url = build_discover_url(options)
    requested: set[str] = set()
    pages = 0
    new = 0
    changed = 0
    unchanged = 0
    total_records = 0
    page_number = 1

    while url:
        if url in requested:
            raise ApiError(
                EXIT_UNAVAILABLE,
                f"pagination cycle detected at {url}",
            )
        requested.add(url)

        envelope = _fetch_page(http, url, page_number)
        if page_number == 1 and envelope.count > API_RESULT_CAP:
            raise ApiError(EXIT_EX_USAGE, _result_cap_message(options, envelope.count))

        items = _page_items(envelope, page_number)
        page_new, page_changed, page_unchanged = ledger.upsert_page(items)
        pages += 1
        new += page_new
        changed += page_changed
        unchanged += page_unchanged
        total_records += len(items)

        if options.max_pages is not None and pages >= options.max_pages:
            break
        url = envelope.next_page_url or ""
        page_number += 1

    exit_code = EXIT_EMPTY_BATCH if initial_empty and total_records == 0 else EXIT_SUCCESS
    return DiscoverStats(
        pages=pages,
        new=new,
        changed=changed,
        unchanged=unchanged,
        exit_code=exit_code,
    )
