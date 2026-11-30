set shell := ["bash", "-uc"]
set dotenv-load

# Verify that uv.lock matches pyproject.toml without touching the environment
lock:
    uv lock --check

# Run full canonical verification
check: lock lint typecheck secrets test

# Fast linter check
lint:
    just --fmt --check
    uv run --frozen --no-sync ruff check .
    uv run --frozen --no-sync ruff format --check .

# Auto-format source code
fmt:
    uv run --frozen --no-sync ruff format .

# Strict typechecking
typecheck:
    uv run --frozen --no-sync basedpyright

# Secret scan using gitleaks
secrets:
    gitleaks dir . --no-banner --redact --log-level warn

# Run offline test suite
test *args:
    uv run --frozen --no-sync pytest {{ args }}

# Sync the exact locked environment (cold start)
sync:
    uv sync --frozen

# Host-only markdown lint; intentionally excluded from `check` for CI parity
lint-md:
    rumdl fmt --check README.md data_dictionary.md

# Live API smoke test (network; never part of check)
preview:
    #!/usr/bin/env bash
    set -euo pipefail
    since="$(uv run --frozen --no-sync python -c 'import datetime as d; print(d.datetime.now(d.UTC).date() - d.timedelta(days=7))')"
    uv run --frozen --no-sync fedreg-doc-harvester --out-dir out/preview discover --since "$since" --per-page 20 --max-pages 1
    uv run --frozen --no-sync fedreg-doc-harvester --out-dir out/preview fetch --limit 5
    uv run --frozen --no-sync fedreg-doc-harvester --out-dir out/preview export

# Discover with args, fetch, then write only changed rows (network)
run *args:
    uv run --frozen --no-sync fedreg-doc-harvester discover {{ args }}
    uv run --frozen --no-sync fedreg-doc-harvester fetch
    uv run --frozen --no-sync fedreg-doc-harvester export --changed-only
