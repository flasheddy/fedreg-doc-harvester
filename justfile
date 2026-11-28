set shell := ["bash", "-uc"]
set dotenv-load

# Run full canonical verification
check: lint typecheck secrets test

# Fast linter check
lint:
    uv run ruff check .
    uv run ruff format --check .

# Auto-format source code
fmt:
    uv run ruff format .

# Strict typechecking
typecheck:
    uv run basedpyright

# Secret scan using gitleaks
secrets:
    gitleaks dir . --no-banner --redact --log-level warn

# Run offline test suite
test *args:
    uv run pytest {{ args }}

# Live API smoke test (network; never part of check)
preview:
    #!/usr/bin/env bash
    set -euo pipefail
    since="$(uv run python -c 'import datetime as d; print(d.datetime.now(d.UTC).date() - d.timedelta(days=7))')"
    uv run fedreg-doc-harvester --out-dir out/preview discover --since "$since" --per-page 20 --max-pages 1
    uv run fedreg-doc-harvester --out-dir out/preview fetch --limit 5
    uv run fedreg-doc-harvester --out-dir out/preview export

# Discover with args, fetch, then write only changed rows (network)
run *args:
    uv run fedreg-doc-harvester discover {{ args }}
    uv run fedreg-doc-harvester fetch
    uv run fedreg-doc-harvester export --changed-only
