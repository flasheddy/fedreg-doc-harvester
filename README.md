# Federal Register Document Harvester

[![CI](https://github.com/flasheddy/fedreg-doc-harvester/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/fedreg-doc-harvester/actions/workflows/ci.yml)

A standalone Python CLI that harvests public US Federal Register documents. It pages the API into
a local SQLite ledger, streams linked PDFs into content-addressed storage, and exports CSV and
Parquet. Every step is idempotent, and invalid input is rejected before it reaches the ledger or disk.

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

## Requirements

- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- just, gitleaks, and rumdl for the verification and lint recipes
- Docker (optional)

## Quickstart

```bash
git clone https://github.com/flasheddy/fedreg-doc-harvester.git
cd fedreg-doc-harvester
uv sync --frozen
just check

uv run fedreg-doc-harvester --out-dir out discover --since 2026-11-01
uv run fedreg-doc-harvester --out-dir out fetch
uv run fedreg-doc-harvester --out-dir out export
```

The first `discover` on an empty ledger requires `--since`; later runs derive it from the newest
publication date minus `--lookback-days`. No API key is required. A bare invocation prints help and exits `0`.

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

```console
$ uv run fedreg-doc-harvester --out-dir out discover --since 2026-11-01 --per-page 20 --max-pages 1
discover: pages=1 new=20 changed=0 unchanged=0
$ uv run fedreg-doc-harvester --out-dir out fetch --limit 5
fetch: attempted=5 done=5 failed=0 skipped_no_pdf=0
$ uv run fedreg-doc-harvester --out-dir out export
```

`discover` and `fetch` print summaries to stderr; `export` is silent on success. PDF failures are
isolated per document and the batch continues. `--until` defaults to today in UTC, and
`--lookback-days` rechecks recent issues. Use one `--out-dir` per filter set.

Requests are HTTPS-only and restricted to `www.federalregister.gov`, `federalregister.gov`,
`www.govinfo.gov`, and `govinfo.gov`, including every redirect hop. PDFs are capped at 256 MiB and
must start with `%PDF-`; transient failures get four tries with backoff. The optional
`FEDREG_CONTACT` is read from the process environment, then `.env`.

## Output

```text
out/
├── ledger.sqlite3
├── documents.csv / documents.parquet
├── changes.csv / changes.parquet
└── files/
    ├── .tmp/
    └── <sha[:2]>/<sha>.pdf
```

A full export writes `documents.*` and resets the change baseline; `export --changed-only` writes only changed rows and leaves `documents.*` alone.
CSV is UTF-8 without a BOM; lists are `;`-joined, and [data_dictionary.md](data_dictionary.md) defines every column and type.

## Exit Codes

| Code | Symbol | Meaning |
| :--- | :--- | :--- |
| `0` | `EXIT_SUCCESS` | Command completed, including help, zero new rows, partial `fetch` success, and an empty delta. |
| `1` | `EXIT_SCHEMA_ERROR` | API envelope or record validation failed, or an uncaught internal error occurred. |
| `3` | `EXIT_EMPTY_BATCH` | The ledger was empty before `discover` and the query returned zero documents, or a full export found an empty ledger. |
| `64` | `EXIT_EX_USAGE` | Bad arguments, missing `--since` on an empty ledger, missing ledger, a query over the result cap, or API HTTP 400/422. |
| `69` | `EXIT_UNAVAILABLE` | Non-retryable API 4xx, exhausted retries, transport errors, disallowed hosts, non-JSON bodies, pagination cycles, or every attempted PDF failed. |

`1` failures print `schema error:` or `internal error:` on stderr. PDF HTTP errors are per-document
failures; the exit code is `69` only when at least one PDF was attempted and none succeeded.

## Development

```bash
just check          # lock, ruff, basedpyright, gitleaks, pytest
just lint-md        # optional host-only Markdown check
```

The suite is strictly offline: HTTP calls use `httpx.MockTransport` and sanitized fixtures.
It contains 160+ offline tests. `just preview` and `just run` hit the network and require approval.

## Container

```bash
docker build -t fedreg-doc-harvester:latest .
docker run --rm fedreg-doc-harvester:latest --help
docker run --rm --read-only --tmpfs /tmp -v "$PWD/out:/app/out" \
  fedreg-doc-harvester:latest --out-dir /app/out discover --since 2026-11-01
```

The image runs as non-root `appuser` and exposes `/app/.venv/bin` on `PATH`; mount a writable `/app/out`.

## License

MIT — see [LICENSE](LICENSE).
