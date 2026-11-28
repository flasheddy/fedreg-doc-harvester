"""SQLite ledger: schema, document upserts, fetch state, and export reads."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fedreg_doc_harvester.api import DocumentUpsert

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    document_number TEXT PRIMARY KEY,
    publication_date TEXT NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    pdf_url TEXT,
    raw_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_changed_at TEXT NOT NULL,
    exported_row_hash TEXT
);

CREATE TABLE IF NOT EXISTS files (
    document_number TEXT PRIMARY KEY REFERENCES documents(document_number),
    pdf_url TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed', 'no_pdf')),
    sha256 TEXT,
    bytes INTEGER,
    path TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    last_http_status INTEGER,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS fetch_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_number TEXT NOT NULL,
    url TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    http_status INTEGER,
    error TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    command TEXT NOT NULL,
    params_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    exit_code INTEGER,
    stats_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_documents_publication_date
    ON documents(publication_date, document_number);
CREATE INDEX IF NOT EXISTS idx_files_status
    ON files(status, attempts);
CREATE INDEX IF NOT EXISTS idx_fetch_failures_document
    ON fetch_failures(document_number);
"""


def utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None = None) -> str:
    return (value or utc_now()).astimezone(UTC).isoformat()


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")
        try:
            self._initialize()
        except BaseException:
            self.conn.close()
            raise

    def _initialize(self) -> None:
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if version not in (0, SCHEMA_VERSION):
            raise RuntimeError(
                f"unsupported ledger schema version {version}; expected {SCHEMA_VERSION}"
            )
        if version == 0:
            self.conn.executescript(_SCHEMA)
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def is_empty(self) -> bool:
        row = self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()
        return int(row[0]) == 0

    def count_documents(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()
        return int(row[0])

    def max_publication_date(self) -> date | None:
        row = self.conn.execute("SELECT MAX(publication_date) FROM documents").fetchone()
        value = row[0]
        return date.fromisoformat(value) if value is not None else None

    def upsert_page(
        self,
        items: Sequence[DocumentUpsert],
        *,
        now: datetime | None = None,
    ) -> tuple[int, int, int]:
        """Upsert one page in a single transaction."""
        seen_at = _iso(now)
        new = 0
        changed = 0
        unchanged = 0

        with self.conn:
            for item in items:
                existing = self.conn.execute(
                    "SELECT content_hash, pdf_url FROM documents WHERE document_number = ?",
                    (item.document_number,),
                ).fetchone()

                if existing is None:
                    self.conn.execute(
                        """
                        INSERT INTO documents (
                            document_number, publication_date, type, title, pdf_url,
                            raw_json, content_hash, first_seen_at, last_seen_at,
                            last_changed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item.document_number,
                            item.publication_date.isoformat(),
                            item.type,
                            item.title,
                            item.pdf_url,
                            item.raw_json,
                            item.content_hash,
                            seen_at,
                            seen_at,
                            seen_at,
                        ),
                    )
                    status = "no_pdf" if item.pdf_url is None else "pending"
                    self.conn.execute(
                        """
                        INSERT INTO files (document_number, pdf_url, status, attempts)
                        VALUES (?, ?, ?, 0)
                        """,
                        (item.document_number, item.pdf_url, status),
                    )
                    new += 1
                    continue

                old_hash = str(existing["content_hash"])
                old_pdf_url = existing["pdf_url"]
                hash_changed = old_hash != item.content_hash

                if hash_changed:
                    self.conn.execute(
                        """
                        UPDATE documents
                        SET publication_date = ?, type = ?, title = ?, pdf_url = ?,
                            raw_json = ?, content_hash = ?, last_seen_at = ?,
                            last_changed_at = ?
                        WHERE document_number = ?
                        """,
                        (
                            item.publication_date.isoformat(),
                            item.type,
                            item.title,
                            item.pdf_url,
                            item.raw_json,
                            item.content_hash,
                            seen_at,
                            seen_at,
                            item.document_number,
                        ),
                    )
                    changed += 1
                else:
                    self.conn.execute(
                        "UPDATE documents SET last_seen_at = ? WHERE document_number = ?",
                        (seen_at, item.document_number),
                    )
                    unchanged += 1

                if old_pdf_url != item.pdf_url:
                    self._reset_file_row(item.document_number, item.pdf_url)

        return new, changed, unchanged

    def _reset_file_row(
        self,
        document_number: str,
        pdf_url: str | None,
    ) -> None:
        status = "no_pdf" if pdf_url is None else "pending"
        cursor = self.conn.execute(
            """
            UPDATE files
            SET pdf_url = ?, status = ?, attempts = 0, sha256 = NULL, bytes = NULL,
                path = NULL, last_error = NULL, last_http_status = NULL,
                fetched_at = NULL
            WHERE document_number = ?
            """,
            (pdf_url, status, document_number),
        )
        if cursor.rowcount == 0:
            self.conn.execute(
                """
                INSERT INTO files (document_number, pdf_url, status, attempts)
                VALUES (?, ?, ?, 0)
                """,
                (document_number, pdf_url, status),
            )

    def mark_done(
        self,
        document_number: str,
        *,
        sha256: str,
        byte_count: int,
        path: str,
        fetched_at: datetime | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE files
                SET status = 'done', sha256 = ?, bytes = ?, path = ?, fetched_at = ?,
                    last_error = NULL, last_http_status = NULL
                WHERE document_number = ?
                """,
                (sha256, byte_count, path, _iso(fetched_at), document_number),
            )

    def record_failure(
        self,
        document_number: str,
        url: str,
        *,
        attempted_at: datetime | None = None,
        http_status: int | None,
        error: str,
    ) -> None:
        attempted = _iso(attempted_at)
        with self.conn:
            cursor = self.conn.execute(
                """
                UPDATE files
                SET status = 'failed', attempts = attempts + 1, last_error = ?,
                    last_http_status = ?, pdf_url = COALESCE(pdf_url, ?)
                WHERE document_number = ?
                """,
                (error, http_status, url, document_number),
            )
            if cursor.rowcount == 0:
                self.conn.execute(
                    """
                    INSERT INTO files (
                        document_number, pdf_url, status, attempts, last_error,
                        last_http_status
                    ) VALUES (?, ?, 'failed', 1, ?, ?)
                    """,
                    (document_number, url, error, http_status),
                )
            self.conn.execute(
                """
                INSERT INTO fetch_failures (
                    document_number, url, attempted_at, http_status, error
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (document_number, url, attempted, http_status, error),
            )

    def fetch_candidates(
        self,
        *,
        max_attempts: int,
        limit: int | None,
    ) -> list[sqlite3.Row]:
        limit_value = -1 if limit is None else limit
        return list(
            self.conn.execute(
                """
                SELECT d.document_number, d.publication_date, f.pdf_url
                FROM documents AS d
                JOIN files AS f ON f.document_number = d.document_number
                WHERE f.pdf_url IS NOT NULL
                  AND (
                      f.status = 'pending'
                      OR (f.status = 'failed' AND f.attempts < ?)
                  )
                ORDER BY d.publication_date, d.document_number
                LIMIT ?
                """,
                (max_attempts, limit_value),
            )
        )

    def count_no_pdf(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'no_pdf'").fetchone()
        return int(row[0])

    def export_rows(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                """
                SELECT
                    d.document_number, d.publication_date, d.type, d.title,
                    d.pdf_url, d.raw_json, d.content_hash, d.exported_row_hash,
                    d.first_seen_at, d.last_changed_at,
                    f.status AS fetch_status, f.sha256 AS pdf_sha256,
                    f.bytes AS pdf_bytes, f.path AS pdf_path,
                    f.last_error AS fetch_error
                FROM documents AS d
                LEFT JOIN files AS f ON f.document_number = d.document_number
                ORDER BY d.publication_date, d.document_number
                """
            )
        )

    def set_exported_row_hashes(self, hashes: Mapping[str, str]) -> None:
        if not hashes:
            return
        with self.conn:
            self.conn.executemany(
                "UPDATE documents SET exported_row_hash = ? WHERE document_number = ?",
                [(row_hash, number) for number, row_hash in hashes.items()],
            )

    def start_run(
        self,
        command: str,
        params: Mapping[str, Any],
        *,
        started_at: datetime | None = None,
    ) -> int:
        params_json = json.dumps(dict(params), sort_keys=True, ensure_ascii=False)
        with self.conn:
            cursor = self.conn.execute(
                """
                INSERT INTO runs (command, params_json, started_at)
                VALUES (?, ?, ?)
                """,
                (command, params_json, _iso(started_at)),
            )
        if cursor.lastrowid is None:
            raise RuntimeError("failed to create run row")
        return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        exit_code: int,
        stats: Mapping[str, Any] | None = None,
        finished_at: datetime | None = None,
    ) -> None:
        stats_json = (
            None if stats is None else json.dumps(dict(stats), sort_keys=True, ensure_ascii=False)
        )
        with self.conn:
            self.conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, exit_code = ?, stats_json = ?
                WHERE id = ?
                """,
                (_iso(finished_at), exit_code, stats_json, run_id),
            )
