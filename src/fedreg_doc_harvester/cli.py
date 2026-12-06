"""Command-line entry point for the Federal Register document harvester."""

from __future__ import annotations

import argparse
import math
import sys
import traceback
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NoReturn

from fedreg_doc_harvester import package_version
from fedreg_doc_harvester.api import ApiError, DiscoverOptions, DiscoverStats, discover
from fedreg_doc_harvester.exit_codes import EXIT_EX_USAGE, EXIT_SCHEMA_ERROR, EXIT_SUCCESS
from fedreg_doc_harvester.export import export_documents
from fedreg_doc_harvester.fetch import FetchOptions, fetch_documents
from fedreg_doc_harvester.http import HttpClient
from fedreg_doc_harvester.ledger import Ledger

DOCUMENT_TYPES = ("RULE", "PRORULE", "NOTICE", "PRESDOCU")


class _UsageArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"error: {message}\n")
        raise SystemExit(EXIT_EX_USAGE)


class CommandError(Exception):
    def __init__(self, exit_code: int, message: str) -> None:
        self.exit_code = exit_code
        super().__init__(message)


def _date_arg(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid date: {value}") from exc


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _make_http_client(min_interval: float) -> HttpClient:
    return HttpClient(min_interval=min_interval)


def _build_parser() -> _UsageArgumentParser:
    parser = _UsageArgumentParser(
        prog="fedreg-doc-harvester",
        description="Harvest public Federal Register documents into a local ledger.",
    )
    parser.add_argument("--out-dir", default="out", help="output directory (default: out)")
    parser.add_argument(
        "--min-interval",
        type=float,
        default=1.0,
        help="minimum seconds between HTTP request starts (default: 1.0)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"fedreg-doc-harvester {package_version()}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True, metavar="command")

    discover_parser = subparsers.add_parser(
        "discover",
        help="page the API and upsert document metadata",
    )
    discover_parser.add_argument("--since", type=_date_arg, default=None)
    discover_parser.add_argument("--until", type=_date_arg, default=None)
    discover_parser.add_argument("--agency", action="append", default=[])
    discover_parser.add_argument(
        "--type",
        dest="types",
        action="append",
        choices=DOCUMENT_TYPES,
        default=[],
    )
    discover_parser.add_argument("--term", default=None)
    discover_parser.add_argument("--per-page", type=int, default=1000)
    discover_parser.add_argument("--max-pages", type=int, default=None)
    discover_parser.add_argument("--lookback-days", type=int, default=3)

    fetch_parser = subparsers.add_parser("fetch", help="download pending PDFs")
    fetch_parser.add_argument("--limit", type=int, default=None)
    fetch_parser.add_argument("--max-attempts", type=int, default=3)

    export_parser = subparsers.add_parser("export", help="write CSV and Parquet")
    export_parser.add_argument("--changed-only", action="store_true")

    return parser


def _validate_common(args: argparse.Namespace) -> None:
    min_interval = float(args.min_interval)
    if not math.isfinite(min_interval) or min_interval <= 0:
        raise CommandError(EXIT_EX_USAGE, "--min-interval must be a finite value > 0")


def _validate_discover_args(args: argparse.Namespace) -> tuple[int, int | None, int]:
    per_page = int(args.per_page)
    if not 1 <= per_page <= 1000:
        raise CommandError(EXIT_EX_USAGE, "--per-page must be between 1 and 1000")

    max_pages_value = args.max_pages
    max_pages = None if max_pages_value is None else int(max_pages_value)
    if max_pages is not None and max_pages < 1:
        raise CommandError(EXIT_EX_USAGE, "--max-pages must be >= 1")

    lookback_days = int(args.lookback_days)
    if lookback_days < 0:
        raise CommandError(EXIT_EX_USAGE, "--lookback-days must be >= 0")
    return per_page, max_pages, lookback_days


def _resolve_discover_window(
    args: argparse.Namespace,
    lookback_days: int,
    ledger: Ledger | None,
) -> tuple[date, date]:
    since_value: date | None = args.since
    if since_value is None:
        if ledger is None or ledger.is_empty():
            raise CommandError(
                EXIT_EX_USAGE,
                "discover: --since is required when the ledger is empty",
            )
        max_date = ledger.max_publication_date()
        if max_date is None:
            raise CommandError(
                EXIT_EX_USAGE,
                "discover: --since is required when the ledger is empty",
            )
        try:
            since_value = max_date - timedelta(days=lookback_days)
        except OverflowError as exc:
            raise CommandError(
                EXIT_EX_USAGE,
                "--lookback-days is out of range",
            ) from exc

    until_value: date = args.until if args.until is not None else _utc_now().date()
    if until_value < since_value:
        raise CommandError(EXIT_EX_USAGE, "--until must be on or after --since")
    return since_value, until_value


@dataclass
class _RunRecord:
    ledger: Ledger
    run_id: int
    exit_code: int | None = None

    def finish(self, exit_code: int, stats: Mapping[str, object] | None = None) -> None:
        if self.exit_code is not None:
            return
        self.exit_code = exit_code
        self.ledger.finish_run(self.run_id, exit_code=exit_code, stats=stats)


@contextmanager
def _log_run(
    ledger: Ledger,
    command: str,
    params: Mapping[str, object],
) -> Generator[_RunRecord]:
    record = _RunRecord(ledger=ledger, run_id=ledger.start_run(command, params))
    completed = False
    try:
        yield record
        completed = True
    except CommandError as exc:
        record.finish(exc.exit_code)
        raise
    except ApiError as exc:
        record.finish(exc.exit_code)
        raise
    except Exception:
        record.finish(EXIT_SCHEMA_ERROR)
        raise
    finally:
        if completed and record.exit_code is None:
            record.finish(EXIT_SUCCESS)


def _execute_discover(
    args: argparse.Namespace,
    ledger: Ledger,
    *,
    since: date,
    until: date,
    per_page: int,
    max_pages: int | None,
) -> int:
    options = DiscoverOptions(
        since=since,
        until=until,
        agencies=tuple(args.agency),
        types=tuple(args.types),
        term=args.term,
        per_page=per_page,
        max_pages=max_pages,
    )
    params: dict[str, object] = {
        "since": since.isoformat(),
        "until": until.isoformat(),
        "agencies": list(args.agency),
        "types": list(args.types),
        "term": args.term,
        "per_page": per_page,
        "max_pages": max_pages,
        "lookback_days": int(args.lookback_days),
        "min_interval": float(args.min_interval),
    }
    with (
        _log_run(ledger, "discover", params) as run,
        _make_http_client(float(args.min_interval)) as http,
    ):
        stats: DiscoverStats = discover(ledger, http, options)
        print(
            f"discover: pages={stats.pages} new={stats.new} "
            f"changed={stats.changed} unchanged={stats.unchanged}",
            file=sys.stderr,
        )
        run.finish(stats.exit_code, asdict(stats))
        return stats.exit_code


def _run_discover(args: argparse.Namespace) -> int:
    per_page, max_pages, lookback_days = _validate_discover_args(args)
    out_dir = Path(args.out_dir)
    ledger_path = out_dir / "ledger.sqlite3"

    if args.since is None:
        if not ledger_path.exists():
            raise CommandError(
                EXIT_EX_USAGE,
                "discover: --since is required when the ledger is empty",
            )
        with Ledger(ledger_path) as ledger:
            since, until = _resolve_discover_window(args, lookback_days, ledger)
            return _execute_discover(
                args,
                ledger,
                since=since,
                until=until,
                per_page=per_page,
                max_pages=max_pages,
            )

    since, until = _resolve_discover_window(args, lookback_days, None)
    out_dir.mkdir(parents=True, exist_ok=True)
    with Ledger(ledger_path) as ledger:
        return _execute_discover(
            args,
            ledger,
            since=since,
            until=until,
            per_page=per_page,
            max_pages=max_pages,
        )


def _run_fetch(args: argparse.Namespace) -> int:
    limit = args.limit
    if limit is not None and int(limit) < 1:
        raise CommandError(EXIT_EX_USAGE, "--limit must be >= 1")
    max_attempts = int(args.max_attempts)
    if max_attempts < 1:
        raise CommandError(EXIT_EX_USAGE, "--max-attempts must be >= 1")

    out_dir = Path(args.out_dir)
    ledger_path = out_dir / "ledger.sqlite3"
    if not ledger_path.exists():
        raise CommandError(EXIT_EX_USAGE, f"ledger not found: {ledger_path}")

    resolved_limit = None if limit is None else int(limit)
    params: dict[str, object] = {
        "limit": resolved_limit,
        "max_attempts": max_attempts,
        "min_interval": float(args.min_interval),
    }
    with (
        Ledger(ledger_path) as ledger,
        _log_run(ledger, "fetch", params) as run,
        _make_http_client(float(args.min_interval)) as http,
    ):
        stats = fetch_documents(
            ledger,
            http,
            out_dir,
            FetchOptions(
                limit=resolved_limit,
                max_attempts=max_attempts,
            ),
        )
        for warning in stats.warnings:
            print(warning, file=sys.stderr)
        print(
            f"fetch: attempted={stats.attempted} done={stats.done} "
            f"failed={stats.failed} skipped_no_pdf={stats.skipped_no_pdf}",
            file=sys.stderr,
        )
        run.finish(stats.exit_code, asdict(stats))
        return stats.exit_code


def _run_export(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    ledger_path = out_dir / "ledger.sqlite3"
    if not ledger_path.exists():
        raise CommandError(EXIT_EX_USAGE, f"ledger not found: {ledger_path}")

    changed_only = bool(args.changed_only)
    with (
        Ledger(ledger_path) as ledger,
        _log_run(ledger, "export", {"changed_only": changed_only}) as run,
    ):
        stats = export_documents(ledger, out_dir, changed_only=changed_only)
        run.finish(stats.exit_code, asdict(stats))
        return stats.exit_code


def _execute_command(args: argparse.Namespace) -> int:
    _validate_common(args)
    if args.command == "discover":
        return _run_discover(args)
    if args.command == "fetch":
        return _run_fetch(args)
    if args.command == "export":
        return _run_export(args)
    raise CommandError(EXIT_EX_USAGE, f"unknown command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, dispatch a command, and map failures to exit codes."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    if not raw_args:
        parser.print_help()
        return EXIT_SUCCESS
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_EX_USAGE

    try:
        return _execute_command(args)
    except CommandError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except ApiError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001 - top-level guard reports internal errors
        print(f"internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
