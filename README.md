# Federal Register Document Harvester

[![CI](https://github.com/flasheddy/fedreg-doc-harvester/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/fedreg-doc-harvester/actions/workflows/ci.yml)

A standalone Python CLI that harvests public US Federal Register documents. It pages the
Federal Register API into a local SQLite ledger, streams linked PDFs into content-addressed
storage, and exports the dataset as CSV and Parquet. Every step is idempotent, and invalid
input is rejected before it reaches the ledger or disk.

```mermaid
flowchart TD
    API["Federal Register API"] --> D["discover"]
    D --> L[("SQLite ledger")]
    L --> F["fetch PDFs"]
    F --> P["PDF store"]
    F -->|"status"| L
    L --> X["export"]
    X --> O["CSV + Parquet"]
```

## How it works

1. `discover` pages the API, validates each document, and upserts metadata into the ledger.
2. `fetch` downloads pending PDFs, checks the size and `%PDF-` header, stores each blob by SHA-256, and records the result.
3. `export` reads ledger rows and writes a full snapshot or only rows changed since the previous export.

Re-running is safe: `discover` updates changed metadata, `fetch` skips completed documents and
retries failed ones up to `--max-attempts`, and `export` replaces its output atomically.

## Quickstart

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), and [just](https://github.com/casey/just).
`just check` also needs [gitleaks](https://github.com/gitleaks/gitleaks).

```bash
git clone https://github.com/flasheddy/fedreg-doc-harvester.git
cd fedreg-doc-harvester
uv sync --frozen
just check

uv run fedreg-doc-harvester --out-dir out discover --since 2026-11-01
uv run fedreg-doc-harvester --out-dir out fetch
uv run fedreg-doc-harvester --out-dir out export
```

The first `discover` on an empty ledger requires `--since`. Later runs derive it from the newest
publication date minus `--lookback-days`. No API key is required.

## Usage

Global options go before the subcommand.

```text
fedreg-doc-harvester [--out-dir PATH] [--min-interval SECONDS] [--version] <command>

  discover [--since YYYY-MM-DD] [--until YYYY-MM-DD]
           [--agency SLUG ...] [--type {RULE,PRORULE,NOTICE,PRESDOCU} ...]
           [--term TEXT] [--per-page N] [--max-pages N] [--lookback-days N]
  fetch    [--limit N] [--max-attempts N]
  export   [--changed-only]
```

| Command | Purpose |
| :--- | :--- |
| `discover` | Page the API and upsert document metadata. |
| `fetch` | Download pending PDFs and record per-document failures. |
| `export` | Write a full snapshot or a delta to CSV and Parquet. |

Example run:

```console
$ uv run fedreg-doc-harvester --out-dir out discover --since 2026-11-01 --per-page 20 --max-pages 1
discover: pages=1 new=20 changed=0 unchanged=0
$ uv run fedreg-doc-harvester --out-dir out fetch --limit 5
fetch: attempted=5 done=5 failed=0 skipped_no_pdf=0
$ uv run fedreg-doc-harvester --out-dir out export
```

`discover` and `fetch` print summaries to stderr. `export` is silent on success. A failed PDF is
reported and the batch continues:

```text
fetch: failed 2026-23743 https://www.govinfo.gov/content/pkg/FR-2026-11-23/pdf/2026-23743.pdf HTTP 404
```

`--until` defaults to today in UTC. `--lookback-days` defaults to 3, which rechecks recent issues
for post-publication changes. `--per-page` is capped at 1000.

`discover` filters apply only to the current run. The ledger accumulates every run, so use one
`--out-dir` per filter set.

### Result cap

The API returns at most 10,000 documents for one query. If page 1 reports a larger `count`,
`discover` exits 64 before committing any records and prints the count, the cap, and the active window.
Narrow `--since`/`--until` or add filters.

## Output

```text
out/
├── ledger.sqlite3              # documents, files, fetch_failures, runs
├── documents.csv               # full export
├── documents.parquet           # full export
├── changes.csv                 # export --changed-only
├── changes.parquet             # export --changed-only
└── files/
    ├── .tmp/                   # transient .part downloads
    └── <sha[:2]>/<sha>.pdf     # content-addressed blobs
```

A full export writes `documents.*` and resets the change baseline. `export --changed-only` writes
only rows whose API metadata or fetch state changed, updates the baseline for those rows, and
leaves `documents.*` alone. With no changed rows it writes header-only `changes.*` and exits 0.

CSV is UTF-8 without a BOM. Lists are `;`-joined, with null elements written as empty strings.
Parquet is authoritative because CSV list encoding is lossy when an element contains `;`.
`data_dictionary.md` defines every column, Parquet type, CSV encoding, and nullability rule.

## Exit Codes

| Code | Symbol | Meaning |
| :--- | :--- | :--- |
| `0` | `EXIT_SUCCESS` | Command completed, including zero new rows, partial `fetch` success, and an empty delta export. |
| `1` | `EXIT_SCHEMA_ERROR` | API envelope or record validation failed, or an uncaught internal error occurred. |
| `3` | `EXIT_EMPTY_BATCH` | The ledger was empty before `discover` and the query returned zero documents, or a full export found an empty ledger. |
| `64` | `EXIT_EX_USAGE` | Bad arguments, missing `--since` on an empty ledger, missing ledger, a query over the result cap, or API HTTP 400/422. |
| `69` | `EXIT_UNAVAILABLE` | API 401/403/404 or another non-retryable 4xx, exhausted retries, transport errors, disallowed hosts, non-JSON bodies, pagination cycles, or every attempted PDF failed. |

`1` failures print `schema error:` or `internal error:` on stderr. HTTP errors on individual PDFs
are per-document failures. They affect the exit code only through the fetch outcome rule: 69 when
at least one PDF was attempted and none succeeded.

## Network and Storage

- User-Agent: `fedreg-doc-harvester/<version>`. Set `FEDREG_CONTACT` to append `(+contact)`.
- Hosts: HTTPS only, and only `www.federalregister.gov`, `federalregister.gov`, `www.govinfo.gov`, and `govinfo.gov`. Every redirect hop is checked.
- Timeouts: 10 seconds to connect, 60 seconds to read.
- Pacing: one global limiter enforces `--min-interval` between request starts.
- Retries: four attempts for transport errors, timeouts, 429, and 5xx. Backoff is `2^n` seconds capped at 60; `Retry-After` is honored up to 300 seconds.
- PDFs: 256 MiB cap from `Content-Length` and while streaming. Bodies must start with `%PDF-`.
- Writes: downloads go to `files/.tmp/<document_number>.pdf.part`, are fsynced, then atomically renamed to `files/<sha[:2]>/<sha>.pdf`. Identical bytes are deduplicated.
- Resume: per document, not per byte. Stale `.part` files are removed at startup, and a killed run re-downloads that document. A crash between the rename and the ledger commit is safe because the next run deduplicates against the existing blob.
- Retention: blobs and `fetch_failures` history are never deleted, and one blob can back several documents.

## Development

```bash
just check    # ruff, basedpyright, gitleaks, pytest
just fmt      # auto-format with ruff
just test     # offline pytest suite
just typecheck
```

These commands hit the network and are not part of `just check`:

```bash
just preview                    # one-page smoke test under out/preview
just run --since 2026-11-01     # discover, fetch, export changed rows under out
```

All tests run offline against fixtures in `tests/fixtures/`. CI runs `just check` on every push to
`main` and on every pull request.

## Project Layout

```text
src/fedreg_doc_harvester/
├── cli.py         # argparse subcommands, exit-code mapping, internal-error guard
├── http.py        # client factory, UA, host allowlist, rate limiter, retry
├── api.py         # query building, envelope/record models, cap check, pagination
├── ledger.py      # SQLite schema, upserts, file rows, selection queries
├── fetch.py       # streaming download, size cap, atomic content-addressed store
├── export.py      # row building, row hash, CSV and Parquet writers
└── exit_codes.py  # 0, 1, 3, 64, 69
```

## Container

```bash
docker build -t fedreg-doc-harvester:latest .
docker run --rm fedreg-doc-harvester:latest --help
```

## License

MIT — see [LICENSE](LICENSE).
