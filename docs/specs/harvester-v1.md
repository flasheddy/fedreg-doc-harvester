# Spec: fedreg-doc-harvester v1

- Status: **Final — 2026-11-28**
- Date: 2026-11-28
- Scope: Public v1 specification; implementation follows this document.

## 1. Goal

A standalone, synchronous CLI that harvests public US Federal Register (FR) documents in three idempotent, resumable steps:

1. `discover`: page through `GET https://www.federalregister.gov/api/v1/documents.json` and upsert document metadata into a local SQLite ledger.
2. `fetch`: stream each document's linked PDF into content-addressed storage, with resume-after-kill and per-URL failure logging.
3. `export`: write the full dataset to `documents.csv` and `documents.parquet`, or (with `--changed-only`) only the rows changed since the last export to `changes.csv` and `changes.parquet`.

### Non-goals (v1)

PDF text extraction (`pypdf`/OCR), multi-source adapter frameworks, Excel output, LLM enrichment, web UI, schedulers, async I/O, HTTP Range resume of partial downloads, automatic date-range splitting for over-cap queries, deletion tracking, blob garbage collection, concurrent writers on one `out/` directory.

## 2. Dependencies

| Kind | Package | Note |
| :-- | :-- | :-- |
| runtime | `httpx` | Sync client only; `trust_env=True` honors the standard `HTTPS_PROXY`/`NO_PROXY` variables. |
| runtime | `pydantic` | Validates API envelopes and records (maps to exit `1`). |
| runtime | `pyarrow` | The only Parquet writer; used only in `export.py`. No pandas, no polars. |
| stdlib | `sqlite3`, `csv`, `hashlib`, `argparse` | Ledger, CSV, hashing, CLI. |
| dev | `pyarrow-stubs` | Keeps strict basedpyright clean without blanket ignores. |

Tests use `httpx.MockTransport`, so no `respx` or network access is needed. A minimal stdlib parser (`boundary.load_dotenv`) resolves the optional `FEDREG_CONTACT`; there is no `python-dotenv` dependency.

## 3. CLI surface

```text
fedreg-doc-harvester [--out-dir PATH] [--min-interval SECONDS] [--version] <command>

  discover [--since YYYY-MM-DD] [--until YYYY-MM-DD]
           [--agency SLUG ...] [--type {RULE,PRORULE,NOTICE,PRESDOCU} ...]
           [--term TEXT] [--per-page N] [--max-pages N] [--lookback-days N]
  fetch    [--limit N] [--max-attempts N]
  export   [--changed-only]
```

| Option | Default | Rule |
| :-- | :-- | :-- |
| `--out-dir` | `out` | Created on demand. |
| `--min-interval` | `1.0` | Minimum seconds between any two HTTP request starts; must be `> 0`. |
| `--since` | derived | Optional only when the ledger is non-empty: then `max(publication_date) − --lookback-days`. If the ledger is empty and `--since` is missing, exit `64`. |
| `--until` | today in UTC | `datetime.now(UTC).date()`, never local time. Must be on or after `--since`. |
| `--lookback-days` | `3` | Re-checks recent issues for post-publication metadata changes. |
| `--per-page` | `1000` | Range 1–1000 (API maximum). |
| `--max-pages` | unlimited | Safety cap for previews. |
| `--limit` | unlimited | Maximum number of PDFs to attempt in this run. |
| `--max-attempts` | `3` | `failed` rows with `attempts >= N` are skipped. |

With no arguments, the CLI prints this help and exits `0`. Invalid arguments still exit `64`.
Filters apply only to the current run; the ledger is the union of all runs. Use one `--out-dir` per filter set (documented in the README).

## 4. HTTP behavior (`http.py`)

- User-Agent: `fedreg-doc-harvester/<version>`. The optional contact is resolved from the explicit constructor argument, then `FEDREG_CONTACT` in the process environment, then `.env` in the current directory. When set, it is appended as `(+<contact>)`. Placeholder or malformed `.env` values are ignored because the contact is optional.
- Timeouts: 10 s connect, 60 s read. Redirects are followed.
- Host allowlist: every request, including each redirect hop, must be `https` to an exact host in `ALLOWED_HOSTS` = `www.federalregister.gov`, `federalregister.gov`, `www.govinfo.gov`, `govinfo.gov`. URLs are also checked with `boundary.validate_https_url`, which rejects embedded credentials and non-public hosts. A violation fails the request immediately with `host not allowed: <host>` and is not retried. Only the default HTTPS port is accepted. Adding a host requires a spec amendment.
- Rate limit: one global limiter enforces `--min-interval` across hosts. The clock and sleep are injectable for tests.
- Retries: at most 4 tries per request on transport errors, timeouts, `429`, and `5xx`. Backoff is `2^n` s, capped at 60 s; `Retry-After` (seconds) is honored and capped at 300 s. Retries happen inside a single request call and never touch the ledger.
- Other `4xx`: not retried. §9 lists the exit code for each status on API queries; for PDFs, see §6.

## 5. `discover` (`api.py`)

- Query: `order=oldest`, `per_page`, explicit `fields[]` (the API fields listed under `content_hash` below), `conditions[publication_date][gte|lte]`, plus optional `conditions[agencies][]`, `conditions[type][]`, and `conditions[term]`.
- Envelope: each page is validated with a pydantic model before any record is touched.
  - `count`: required int ≥ 0.
  - `results`: a list. A missing key is accepted as `[]` only when `count == 0` (confirmed by the captured fixtures).
  - `next_page_url`: absent, null, or an `https://www.federalregister.gov/` URL.
  - A failed envelope check exits `1`.
- Pagination: follow `next_page_url` until it is absent or `--max-pages` is reached. A set of already-requested URLs guards against cycles; a repeated URL aborts with exit `69` and the pages already committed stay.
- Result cap: the API returns at most `API_RESULT_CAP` results per query (10,000; confirmed by the captured fixtures). If page 1 reports `count > API_RESULT_CAP`, the run exits `64` before committing anything, regardless of `--max-pages`. The stderr message gives the count, the cap, and the window, and tells the user to narrow `--since`/`--until` (or add filters).
- Record validation (pydantic):
  - `document_number`: required and must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`. Values containing `/`, `\`, or `..` are rejected. This check runs before the value is ever used in a path.
  - Also required: `publication_date` (date), `type` (free string, not an enum), `title`, and `html_url`. All other fields are optional.
  - `agencies`: each item has `name`, `raw_name`, and `slug`, all nullable; any other keys are ignored.
- Persistence: one SQLite transaction per page. A validation error aborts the run before that page commits; pages already committed stay. Re-running is safe because writes are upserts.
- `content_hash` is the sha256 of the canonical JSON (sorted keys, compact separators, UTF-8, `ensure_ascii=False`) of exactly these normalized fields:
  - `document_number`, `publication_date` (ISO date), `type`, `title`, `abstract`, `action`
  - `agencies` (list of `{name, raw_name, slug}` in API order), `docket_ids`, `regulation_id_numbers`
  - `citation`, `start_page`, `end_page`, `page_length`, `effective_on`, `comments_close_on` (ISO dates)
  - `html_url`, `pdf_url`
  - Missing fields normalize to `null`; lists keep API order.
- Upsert:
  - New row: insert with `first_seen_at` and `last_changed_at` set.
  - Hash differs: update `raw_json` and `last_changed_at`.
  - Always: bump `last_seen_at`.
- Summary on stderr: `discover: pages=P new=N changed=C unchanged=U`.

### File-row transitions

Applied in the same transaction as the document upsert:

| Case | Result |
| :-- | :-- |
| New document, `pdf_url` set | `files` row `pending`, `attempts = 0`. |
| New document, `pdf_url` null | `files` row `no_pdf`. |
| `pdf_url` unchanged | `files` row untouched. |
| `pdf_url` changed (A→B, null→A, or A→null) | Reset: `pdf_url` = new value, `status` = `pending` (or `no_pdf` if null), `attempts = 0`, and `sha256`, `bytes`, `path`, `last_error`, `last_http_status`, `fetched_at` set to `NULL`. |

Rows in `fetch_failures` are history and are never deleted. Blobs under `out/files/` are never deleted, because content addressing lets one blob back several documents.

## 6. `fetch` (`fetch.py`)

- Selection: rows with status `pending`, or status `failed` with `attempts < --max-attempts`, ordered by `publication_date, document_number`, up to `--limit`.
- At startup: delete stale `out/files/.tmp/*.part` files left by a killed run.
- Per document:
  1. Re-check `document_number` against the §5 pattern before building `out/files/.tmp/<document_number>.pdf.part`. If it fails, fail the document without writing anything.
  2. Stream the body (allowlisted hosts only, §4), computing sha256 and byte count as it goes. Abort when the size passes `MAX_PDF_BYTES` (256 MiB): checked up front against `Content-Length` when present, and always while streaming.
  3. Reject the body if it doesn't start with the `%PDF-` magic bytes; this catches HTML error pages.
  4. `fsync` the `.part`, then atomically `Path.replace` it to `out/files/<sha[:2]>/<sha>.pdf` (atomic for that one file). If that path already exists (dedupe), delete the `.part` instead.
  5. In one transaction: set `status=done`, `sha256`, `bytes`, `path` (relative to `out/`), `fetched_at`, and clear `last_error` / `last_http_status`.
- Failure: any non-`2xx` status after the §4 retries, a transport error, a disallowed host, an oversized body, a malformed (non-integer or negative) `Content-Length`, a non-PDF body, or an invalid `document_number`.
  - Delete the `.part`.
  - Set `status=failed`, `last_error`, and `last_http_status`.
  - Increment `attempts` **once per document per `fetch` run**, after HTTP retries are exhausted (one run = at most one increment, however many HTTP tries happened).
  - Append one `fetch_failures` row.
  - Print one stderr line, `fetch: failed <document_number> <url> <error>`, and continue with the next document.
- Resume guarantee: resume works per document, not per byte. If the process is killed:
  - Mid-stream: the next run deletes the stale `.part` and re-downloads.
  - Between `Path.replace` and the DB commit: the next run re-downloads, dedupes against the existing file, and commits.
- Summary on stderr: `fetch: attempted=A done=D failed=F skipped_no_pdf=S`.
- Outcome:
  - `0`: nothing to do, all succeeded, or a partial failure (`done ≥ 1`); failures stay in SQLite and stderr.
  - `69`: `attempted ≥ 1` and `done = 0`, whatever the failure type.

## 7. Ledger (`ledger.py`, `<out-dir>/ledger.sqlite3`)

The database uses WAL mode with schema version `PRAGMA user_version = 1`. All timestamps are UTC ISO-8601.

| Table | Columns |
| :-- | :-- |
| `documents` | `document_number` PK, `publication_date`, `type`, `title`, `pdf_url`, `raw_json`, `content_hash`, `first_seen_at`, `last_seen_at`, `last_changed_at`, `exported_row_hash` (nullable) |
| `files` | `document_number` PK/FK, `pdf_url`, `status` (`pending`/`done`/`failed`/`no_pdf`), `sha256`, `bytes`, `path`, `attempts`, `last_error`, `last_http_status`, `fetched_at` |
| `fetch_failures` | `id` PK, `document_number`, `url`, `attempted_at`, `http_status` (nullable), `error` |
| `runs` | `id` PK, `command`, `params_json`, `started_at`, `finished_at`, `exit_code`, `stats_json` |

`raw_json` holds the full record as fetched, so new export columns don't require re-harvesting.

## 8. `export` (`export.py`)

- Two modes, never mixed:
  - `export` (full): every row goes to `<out-dir>/documents.csv` and `<out-dir>/documents.parquet`. On an empty ledger it writes nothing and exits `3`.
  - `export --changed-only`: only rows whose row hash differs from `exported_row_hash` (or where that is `NULL`) go to `<out-dir>/changes.csv` and `<out-dir>/changes.parquet`. It never touches `documents.*`. With zero changed rows it writes header-only `changes.*` and exits `0`.
- Both modes set `exported_row_hash` to the current row hash for every exported row, so a full export resets the change baseline.
- Row hash: the sha256 of the canonical JSON (same rules as `content_hash`) of exactly `content_hash`, `fetch_status`, `pdf_sha256`, `pdf_bytes`, `pdf_path`, and `fetch_error`. API metadata changes and fetch-state changes both surface; timestamps alone do not.
- Format: CSV is UTF-8 without BOM, with a header row, written by stdlib `csv`. Parquet uses pyarrow with an explicit schema and zstd. Both modes share one schema. Rows are sorted by `publication_date, document_number`.
- Write semantics:
  - Each file is prepared with `boundary.atomic_write_text` or `boundary.atomic_write_bytes` into a unique hidden `.part` sibling in the output directory, then renamed with `Path.replace`. The helper writes a unique `.<name>.<random>.tmp` sibling, fsyncs, and replaces the part file. Each file is atomic on its own; the CSV/Parquet pair is not. A crash between the two final renames can leave one new file next to one old file.
  - `exported_row_hash` is committed only after both renames succeed. After a crash, the next run re-exports the same rows (at-least-once delivery).
- Columns (exact types go into `data_dictionary.md`):
  - `document_number`, `publication_date`, `type`, `title`, `abstract`, `action`
  - `agency_names`, `agency_slugs`, `docket_ids`, `regulation_id_numbers`
  - `citation`, `start_page`, `end_page`, `page_length`, `effective_on`, `comments_close_on`
  - `html_url`, `pdf_url`
  - `pdf_sha256`, `pdf_bytes`, `pdf_path`, `fetch_status`, `fetch_error`
  - `first_seen_at`, `last_changed_at`
- Agency lists:
  - `agency_names[i]` is `name`, falling back to `raw_name`, else null; `agency_slugs[i]` is `slug`, else null.
  - Both lists stay index-aligned with the API `agencies` list.
- Lists in general:
  - Parquet: `list<string>` with nullable elements.
  - CSV: `;`-joined, with null elements written as empty strings. CSV list encoding is lossy if an element contains `;`; Parquet is authoritative.

## 9. Exit codes (`exit_codes.py`)

`exit_codes.py` stays on the existing contract (`0, 1, 3, 64, 69`); no codes are added.

| Code | Symbol | When |
| :-- | :-- | :-- |
| `0` | `EXIT_SUCCESS` | The command completed, including a bare invocation that prints help. Also covers: incremental `discover` with zero new documents, `fetch` with nothing to do or with partial failures, and `export --changed-only` with zero rows. |
| `1` | `EXIT_SCHEMA_ERROR` | An API envelope or record failed pydantic validation (`schema error:` naming the page, `document_number`, and field). Also uncaught internal errors (see below). |
| `3` | `EXIT_EMPTY_BATCH` | `discover`: the ledger was empty before the run *and* the query returned 0 documents. Full `export` on an existing but empty ledger. |
| `64` | `EXIT_EX_USAGE` | Bad arguments: invalid or reversed dates, `--since` missing on an empty ledger, out-of-range values, missing ledger for `fetch`/`export`, a query over `API_RESULT_CAP`, or API HTTP `400`/`422`. A bare invocation is not a usage error. |
| `69` | `EXIT_UNAVAILABLE` | API HTTP `401`/`403`/`404` and any other non-retryable `4xx`; `429`/`5xx` after retries; transport errors, disallowed hosts, non-JSON bodies, or a pagination cycle. Also `fetch` when every attempted download failed. |

- HTTP statuses on individual PDF downloads are per-document failures (§6). They decide the exit code only through the fetch outcome rule.
- Uncaught exceptions: `cli.main` catches `Exception` around command dispatch and prints `internal error: <Type>: <message>` followed by the traceback to stderr. It returns `1`, the same value Python uses for an uncaught exception; no new symbol is added. The `internal error:` versus `schema error:` prefix tells the two apart.
- Signals: `KeyboardInterrupt` and kill signals are not mapped. The shell reports them as signal exits, and §6 resume covers recovery.

## 10. Configuration and docs

- `.env.example`: contains only the optional `FEDREG_CONTACT=`, with notes that standard `HTTPS_PROXY`/`NO_PROXY` variables are honored and that `.env` is loaded by `just` and by the direct CLI contact fallback.
- `README.md`: covers purpose, requirements, quickstart, CLI usage, output layout, exit codes, offline development checks, and the container.
- `data_dictionary.md`: defines the shared `documents.*` / `changes.*` columns (name, Parquet type, CSV encoding, nullability, example), the hashed-field lists, and the ledger tables.
- `justfile`: enables `set dotenv-load`. `preview` and `run` are network-only recipes and are never part of `check`.
  - `preview`: a bash shebang recipe with `set -euo pipefail`.
    - Compute `since` portably with `uv run python -c 'import datetime as d; print(d.datetime.now(d.UTC).date() - d.timedelta(days=7))'` (no GNU `date -d`).
    - Run `--out-dir out/preview discover --since "$since" --per-page 20 --max-pages 1`.
    - Then `--out-dir out/preview fetch --limit 5`.
    - Then `--out-dir out/preview export`.
    - This proves real PDF streaming and hashing without touching `out/`.
  - `run *args`: `discover {{args}}`, then `fetch`, then `export --changed-only` (writes `changes.*`; run `export` for a full `documents.*` refresh).
- `pyproject.toml`: uses SPDX `MIT` metadata, `license-files = ["LICENSE"]`, Python 3.13, and `hatchling>=1.27`. The CLI `--version` reads `importlib.metadata`.

## 11. Module layout

```text
src/fedreg_doc_harvester/
├── cli.py         # argparse subcommands, exit-code mapping, internal-error guard
├── boundary.py    # stdlib URL validation, atomic writes, optional .env parsing
├── http.py        # client factory, UA, host allowlist, rate limiter, retry
├── api.py         # query building, envelope/record models, result-cap check, pagination + cycle guard
├── ledger.py      # sqlite schema, upserts, file-row transitions, selection queries
├── fetch.py       # streaming download, size cap, atomic content-addressed store
├── export.py      # row building, row hash, csv + parquet writers
└── exit_codes.py  # 0, 1, 3, 64, 69
```

## 12. Tests (offline)

### Fixture provenance

Fixtures were captured from a small, read-only check before the tests were written:

- A few `GET`s to `documents.json`: one short date window with a small `per_page`, plus its `next_page_url`, an empty window, and one wide-window request to confirm `count` and the result cap.
- One `GET` of a govinfo PDF URL taken from those results, to confirm redirect hosts, the content type, and the `%PDF-` header. The PDF is not committed.

The check confirms field names, the envelope shape (including the empty-result shape), nullable agency `slug`, and the PDF hosts. Its responses are trimmed and sanitized into the fixtures below. Further network use, including a live `just preview`, requires operator approval.

### Fixtures (`tests/fixtures/`)

- `documents_page1.json`, `documents_page2.json`, `documents_empty.json`, `documents_overcap.json`: trimmed from the captured responses. Agency entries with a null `slug` are kept or added.
- `tiny.pdf`: a synthetic minimal valid PDF.

### Cases

| Area | Cases |
| :-- | :-- |
| HTTP | UA with and without `FEDREG_CONTACT`, including process-env precedence and ignored placeholder `.env` values; rate-limiter spacing via a fake clock; retry on 429/5xx honors `Retry-After`; no retry on 404; disallowed host, embedded credentials, and invalid ports rejected before request, including on a redirect hop. |
| boundary | IDNA and host normalization; private, single-label, and numeric-IP rejection; HTTPS/credential/port/allowlist URL rules; atomic text/bytes writes and cleanup on `OSError`/`BaseException`; dotenv BOM, quotes, comments, placeholders, and malformed values. |
| discover | Pagination follows `next_page_url`; invalid envelope → `1`; repeated `next_page_url` → `69` with prior pages kept; `count > API_RESULT_CAP` → `64` with the narrow-the-window message and nothing committed; HTTP 400/422 → `64`; 401/403/404 → `69`; upsert new/changed/unchanged counts; `content_hash` covers exactly the listed fields; 3-day lookback derives `--since`; `--until` defaults to the UTC date (fake clock near midnight); empty initial batch → `3`; incremental with zero new documents → `0`; invalid record → `1` with prior pages kept; `document_number` with `/` or `..` → `1`; null agency `slug` keeps lists aligned; `--since` missing on an empty ledger → `64`. |
| file rows | `pdf_url` A→B, null→A, and A→null apply the §5 reset (`attempts = 0`, fetch fields cleared, `no_pdf` ↔ `pending`); a blob shared by two documents survives the reset of one. |
| fetch | Happy path writes `files/<aa>/<sha>.pdf`; dedupe of identical bytes; non-PDF body → failed and logged; oversized body (via `Content-Length` and via streaming) → failed and `.part` removed; one 404 among successes → failure row, stderr line, exit `0`; 4 HTTP tries in one run → `attempts` +1; kill mid-stream (exception injected in the stream) then re-run completes; stale `.part` cleanup; `--max-attempts` skip; every attempt fails (HTTP or transport) → `69`. |
| export | Column order and Parquet schema; CSV round-trip; list encoding with null elements; full export writes `documents.*` and sets `exported_row_hash`; a following `--changed-only` writes header-only `changes.*`, exits `0`, and leaves `documents.*` byte-identical; a fetch-status change appears in `changes.*`; empty-ledger full export → `3`. |
| CLI | Help, version, and bare invocation exit `0`; missing subcommands and invalid flags exit `64`; `exit_codes.py` exports exactly `0, 1, 3, 64, 69`; an injected uncaught exception prints `internal error:` and returns `1`. |

## 13. Acceptance criteria

1. `uv sync --frozen` works on a fresh clone; `just check` passes offline.
2. All §12 cases pass using `httpx.MockTransport` with no network access.
3. Fixtures come only from the read-only capture documented in §12.
4. With operator approval, a manual `just preview` against the live API produces non-empty `out/preview/documents.csv` and `out/preview/documents.parquet`, and at least one blob under `out/preview/files/` whose sha256 matches its filename.
5. `README.md`, `data_dictionary.md`, and `.env.example` describe the shipped contract and contain no internal artifact names.
