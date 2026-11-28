# Data Dictionary

This package writes the same schema to full exports (`documents.*`) and delta exports (`changes.*`). Parquet is authoritative; CSV is a UTF-8, header-row view of the same rows.

CSV encodes null scalars as an empty field, dates as ISO `YYYY-MM-DD`, and lists as `;`-joined values with null elements as empty strings. A `;` inside a list element makes the CSV representation lossy. Parquet stores lists natively as `list<string>` with nullable elements.

## Export Columns

| Column | Parquet type | CSV encoding | Nullable | Example |
| :--- | :--- | :--- | :--- | :--- |
| `document_number` | `string` | plain | no | `2026-23619` |
| `publication_date` | `date32` | ISO date | no | `2026-11-20` |
| `type` | `string` | plain | no | `Notice` |
| `title` | `string` | plain | no | `Notice of Receipt of Complaint` |
| `abstract` | `string` | plain | yes | `Notice is hereby given...` |
| `action` | `string` | plain | yes | `Notice.` |
| `agency_names` | `list<string>` | `;`-joined | yes (list and elements) | `International Trade Commission;FALLBACK AGENCY;` |
| `agency_slugs` | `list<string>` | `;`-joined | yes (list and elements) | `international-trade-commission;;` |
| `docket_ids` | `list<string>` | `;`-joined | no (list; empty when missing) | `ITC-2026-001` |
| `regulation_id_numbers` | `list<string>` | `;`-joined | no (list; empty when missing) | `1234-AB56` |
| `citation` | `string` | plain | yes | `91 FR 75346` |
| `start_page` | `int64` | decimal integer | yes | `75346` |
| `end_page` | `int64` | decimal integer | yes | `75347` |
| `page_length` | `int64` | decimal integer | yes | `2` |
| `effective_on` | `date32` | ISO date | yes | `2026-12-21` |
| `comments_close_on` | `date32` | ISO date | yes | `2026-12-21` |
| `html_url` | `string` | plain | no | `https://www.federalregister.gov/documents/...` |
| `pdf_url` | `string` | plain | yes | `https://www.govinfo.gov/content/pkg/FR-2026-11-20/pdf/2026-23619.pdf` |
| `pdf_sha256` | `string` | lowercase hex | yes | `7f83...` |
| `pdf_bytes` | `int64` | decimal integer | yes | `216658` |
| `pdf_path` | `string` | plain, relative to `out/` | yes | `files/7f/7f83....pdf` |
| `fetch_status` | `string` | plain | yes | `done` |
| `fetch_error` | `string` | plain | yes | `HTTP 404` |
| `first_seen_at` | `string` | UTC ISO-8601 | no | `2026-11-28T12:00:00+00:00` |
| `last_changed_at` | `string` | UTC ISO-8601 | no | `2026-11-28T12:00:00+00:00` |

`fetch_status` is one of `pending`, `done`, `failed`, or `no_pdf`. Rows are sorted by `publication_date`, then `document_number`.

`agency_names[i]` is the agency `name`, falling back to `raw_name`, then null. `agency_slugs[i]` is the agency `slug`, then null. Both lists remain index-aligned with the API `agencies` list.

## Hashes

All hashes use canonical JSON: sorted keys, compact separators (`,` and `:`), UTF-8, and `ensure_ascii=False`. Missing fields normalize to `null`; lists keep API order.

### `content_hash`

SHA-256 of exactly these normalized fields:

- `document_number`, `publication_date`, `type`, `title`, `abstract`, `action`
- `agencies` as a list of `{name, raw_name, slug}` objects in API order
- `docket_ids`, `regulation_id_numbers`
- `citation`, `start_page`, `end_page`, `page_length`, `effective_on`, `comments_close_on`
- `html_url`, `pdf_url`

`document_number` is always the safe pattern `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`; values containing `/`, `\`, or `..` are rejected before they can reach a path.

### `exported_row_hash`

SHA-256 of exactly:

- `content_hash`
- `fetch_status`
- `pdf_sha256`
- `pdf_bytes`
- `pdf_path`
- `fetch_error`

API metadata changes and fetch-state changes both surface. Timestamps alone do not. A full export resets this baseline for every row; `export --changed-only` updates it only for exported rows.

## Ledger Tables

`<out-dir>/ledger.sqlite3` uses WAL mode and `PRAGMA user_version = 1`. All timestamps are UTC ISO-8601.

### `documents`

| Column | Meaning |
| :--- | :--- |
| `document_number` | Primary key; validated document identifier. |
| `publication_date` | ISO date. |
| `type` | API document type (free string). |
| `title` | Document title. |
| `pdf_url` | Current PDF URL, if any. |
| `raw_json` | Full record as fetched, so new export columns do not need re-harvesting. |
| `content_hash` | Hash of the normalized API fields listed above. |
| `first_seen_at` | First upsert timestamp. |
| `last_seen_at` | Most recent upsert timestamp. |
| `last_changed_at` | Last timestamp where `content_hash` changed. |
| `exported_row_hash` | Last exported row hash, or null. |

### `files`

| Column | Meaning |
| :--- | :--- |
| `document_number` | Primary key and foreign key to `documents`. |
| `pdf_url` | URL associated with the current fetch state. |
| `status` | `pending`, `done`, `failed`, or `no_pdf`. |
| `sha256` | SHA-256 of the stored blob when `done`. |
| `bytes` | Blob size when `done`. |
| `path` | Blob path relative to `out/` when `done`. |
| `attempts` | Failure count; incremented once per `fetch` run. |
| `last_error` | Most recent failure message. |
| `last_http_status` | Most recent HTTP status, when one exists. |
| `fetched_at` | Successful fetch timestamp. |

### `fetch_failures`

Append-only history; rows are never deleted.

| Column | Meaning |
| :--- | :--- |
| `id` | Auto-incrementing primary key. |
| `document_number` | Document identifier. |
| `url` | URL attempted. |
| `attempted_at` | Failure timestamp. |
| `http_status` | HTTP status, or null for transport/path failures. |
| `error` | Error message. |

### `runs`

| Column | Meaning |
| :--- | :--- |
| `id` | Auto-incrementing primary key. |
| `command` | CLI command name. |
| `params_json` | Serialized command parameters. |
| `started_at` | Run start timestamp. |
| `finished_at` | Run finish timestamp. |
| `exit_code` | Final exit code. |
| `stats_json` | Serialized summary statistics. |
