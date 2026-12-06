"""Offline discover tests using the captured API fixtures."""

from __future__ import annotations

import copy
import json
from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from conftest import Handler, load_fixture, make_envelope, make_record, record_payload

from fedreg_doc_harvester.api import (
    API_RESULT_CAP,
    ApiError,
    DiscoverOptions,
    DocumentRecord,
    build_discover_url,
    content_hash,
    discover,
)
from fedreg_doc_harvester.exit_codes import (
    EXIT_EMPTY_BATCH,
    EXIT_EX_USAGE,
    EXIT_SCHEMA_ERROR,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from fedreg_doc_harvester.http import HttpClient
from fedreg_doc_harvester.ledger import Ledger

OPTIONS = DiscoverOptions(since=date(2026, 11, 20), until=date(2026, 11, 20))


def _http(handler: Handler, *, sleep: Any = None) -> HttpClient:
    return HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=sleep or (lambda _: None),
    )


def _page_handler(
    page1: dict[str, Any],
    page2: dict[str, Any] | None = None,
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if page2 is not None and request.url.params.get("page") == "2":
            return httpx.Response(200, json=page2)
        return httpx.Response(200, json=page1)

    return handler


def test_build_discover_url_applies_all_filters() -> None:
    options = DiscoverOptions(
        since=date(2026, 11, 20),
        until=date(2026, 11, 22),
        agencies=("international-trade-commission", "nuclear-regulatory-commission"),
        types=("RULE", "NOTICE"),
        term="mammography",
        per_page=25,
        max_pages=2,
    )
    url = build_discover_url(options)
    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.hostname == "www.federalregister.gov"
    assert query["order"] == ["oldest"]
    assert query["per_page"] == ["25"]
    assert query["conditions[publication_date][gte]"] == ["2026-11-20"]
    assert query["conditions[publication_date][lte]"] == ["2026-11-22"]
    assert query["conditions[agencies][]"] == [
        "international-trade-commission",
        "nuclear-regulatory-commission",
    ]
    assert query["conditions[type][]"] == ["RULE", "NOTICE"]
    assert query["conditions[term]"] == ["mammography"]
    assert query["fields[]"] == [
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
    ]


def test_pagination_follows_next_page_url(ledger: Ledger) -> None:
    page1 = load_fixture("documents_page1.json")
    page2 = load_fixture("documents_page2.json")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=page2)
        return httpx.Response(200, json=page1)

    stats = discover(ledger, _http(handler), OPTIONS)
    assert stats.pages == 2
    assert stats.new == 5
    assert stats.changed == 0
    assert stats.unchanged == 0
    assert stats.exit_code == EXIT_SUCCESS
    assert ledger.count_documents() == 5
    assert len(calls) == 2


def test_invalid_envelope_exits_schema_error(ledger: Ledger) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"count": 1})

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_SCHEMA_ERROR
    assert "schema error" in str(caught.value)
    assert ledger.is_empty()


def test_empty_shape_without_results_is_accepted(ledger: Ledger) -> None:
    empty = load_fixture("documents_empty.json")
    assert "results" not in empty

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=empty)

    stats = discover(ledger, _http(handler), OPTIONS)
    assert stats.exit_code == EXIT_EMPTY_BATCH
    assert stats.new == 0
    assert stats.pages == 1


def test_non_object_next_page_url_is_schema_error(ledger: Ledger) -> None:
    envelope = make_envelope(
        [record_payload()],
        next_page_url="https://evil.example/api/v1/documents.json",
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=envelope)

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_SCHEMA_ERROR
    assert ledger.is_empty()


def test_overcap_exits_usage_and_commits_nothing(ledger: Ledger) -> None:
    overcap = load_fixture("documents_overcap.json")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=overcap)

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    message = str(caught.value)
    assert caught.value.exit_code == EXIT_EX_USAGE
    assert str(API_RESULT_CAP) in message
    assert "10001" in message
    assert "2026-11-20" in message
    assert "narrow" in message.lower()
    assert ledger.is_empty()


def test_pagination_cycle_exits_unavailable_and_keeps_prior_pages(ledger: Ledger) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        envelope = make_envelope(
            [record_payload()],
            next_page_url=str(request.url),
        )
        return httpx.Response(200, json=envelope)

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_UNAVAILABLE
    assert len(calls) == 1
    assert ledger.count_documents() == 1


@pytest.mark.parametrize("status", [400, 422])
def test_api_400_and_422_exit_usage(ledger: Ledger, status: int) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="bad query")

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_EX_USAGE


@pytest.mark.parametrize("status", [401, 403, 404, 418])
def test_api_non_retryable_4xx_exit_unavailable(ledger: Ledger, status: int) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="no")

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_UNAVAILABLE


def test_api_5xx_exits_unavailable_after_retries(ledger: Ledger) -> None:
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(503, text="down")

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_UNAVAILABLE
    assert len(attempts) == 4


def test_invalid_url_exits_unavailable(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _http(lambda _: httpx.Response(200, json={"count": 0}))

    def invalid_get(_url: str) -> httpx.Response:
        raise httpx.InvalidURL("bad URL")

    monkeypatch.setattr(client, "get", invalid_get)
    with pytest.raises(ApiError) as caught:
        discover(ledger, client, OPTIONS)
    assert caught.value.exit_code == EXIT_UNAVAILABLE
    assert "invalid URL" in str(caught.value)


def test_non_json_body_exits_unavailable(ledger: Ledger) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_UNAVAILABLE
    assert "JSON" in str(caught.value)


def test_upsert_counts_new_changed_unchanged(ledger: Ledger) -> None:
    payload = record_payload()
    responses = [make_envelope([payload])] * 3

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=responses.pop(0))

    first = discover(ledger, _http(handler), OPTIONS)
    assert (first.new, first.changed, first.unchanged) == (1, 0, 0)

    second = discover(ledger, _http(handler), OPTIONS)
    assert (second.new, second.changed, second.unchanged) == (0, 0, 1)

    changed_payload = copy.deepcopy(payload)
    changed_payload["title"] = "A revised title"
    # Replace the queued third response with the changed payload.
    responses.clear()
    responses.append(make_envelope([changed_payload]))

    third = discover(ledger, _http(handler), OPTIONS)
    assert (third.new, third.changed, third.unchanged) == (0, 1, 0)
    assert ledger.count_documents() == 1


def test_content_hash_covers_exactly_the_listed_fields() -> None:
    base_payload = record_payload()
    base = DocumentRecord.model_validate(base_payload)
    base_hash = content_hash(base)

    extra_payload = copy.deepcopy(base_payload)
    extra_payload["an_unlisted_field"] = "ignored"
    assert content_hash(DocumentRecord.model_validate(extra_payload)) == base_hash

    missing_abstract = copy.deepcopy(base_payload)
    del missing_abstract["abstract"]
    explicit_null = copy.deepcopy(base_payload)
    explicit_null["abstract"] = None
    assert content_hash(DocumentRecord.model_validate(missing_abstract)) == content_hash(
        DocumentRecord.model_validate(explicit_null)
    )

    for field, value in (
        ("document_number", "2026-99999"),
        ("title", "Different"),
        ("publication_date", "2026-11-21"),
        ("type", "Rule"),
        ("action", "Final rule."),
        ("docket_ids", ["OTHER"]),
        ("pdf_url", "https://www.govinfo.gov/other.pdf"),
    ):
        changed_payload = copy.deepcopy(base_payload)
        changed_payload[field] = value
        assert content_hash(DocumentRecord.model_validate(changed_payload)) != base_hash, field

    reversed_agencies = copy.deepcopy(base_payload)
    reversed_agencies["agencies"] = list(reversed(reversed_agencies["agencies"]))
    reversed_agencies["agencies"].append({"name": "Other", "raw_name": None, "slug": "other"})
    assert content_hash(DocumentRecord.model_validate(reversed_agencies)) != base_hash


def test_invalid_record_aborts_page_and_keeps_prior_pages(ledger: Ledger) -> None:
    page1 = load_fixture("documents_page1.json")
    page2 = load_fixture("documents_page2.json")
    page2["results"][0]["document_number"] = "../escape"

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(_page_handler(page1, page2)), OPTIONS)
    message = str(caught.value)
    assert caught.value.exit_code == EXIT_SCHEMA_ERROR
    assert "page 2" in message
    assert "document_number" in message
    assert ledger.count_documents() == len(page1["results"])


@pytest.mark.parametrize("document_number", ["../escape", "a/b", r"a\b"])
def test_invalid_document_number_in_first_page_commits_nothing(
    ledger: Ledger, document_number: str
) -> None:
    payload = record_payload(document_number=document_number)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=make_envelope([payload]))

    with pytest.raises(ApiError) as caught:
        discover(ledger, _http(handler), OPTIONS)
    assert caught.value.exit_code == EXIT_SCHEMA_ERROR
    assert "document_number" in str(caught.value)
    assert ledger.is_empty()


def test_null_agency_slug_is_preserved_in_alignment(ledger: Ledger) -> None:
    page1 = load_fixture("documents_page1.json")
    page1.pop("next_page_url", None)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page1)

    discover(ledger, _http(handler), OPTIONS)
    raw = json.loads(
        ledger.conn.execute(
            "SELECT raw_json FROM documents WHERE document_number = ?",
            ("2026-23619",),
        ).fetchone()[0]
    )
    assert raw["agencies"][0]["name"] == "International Trade Commission"
    assert raw["agencies"][1]["name"] is None
    assert raw["agencies"][1]["raw_name"] == "FALLBACK AGENCY"
    assert raw["agencies"][1]["slug"] is None


def test_incremental_zero_new_documents_exits_success(ledger: Ledger) -> None:
    payload = record_payload()
    seed = make_record()

    from conftest import make_upsert

    ledger.upsert_page([make_upsert(seed)])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=make_envelope([payload]))

    stats = discover(ledger, _http(handler), OPTIONS)
    assert stats.exit_code == EXIT_SUCCESS
    assert (stats.new, stats.changed, stats.unchanged) == (0, 0, 1)
