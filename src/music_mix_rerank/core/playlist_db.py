"""SQLite WAL storage, atomic JSON persistence, and policy loading."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_POLICY_PATH = PROJECT_ROOT / "configs" / "music_mix_policy.json"
DEFAULT_DATA_DIR = PROJECT_ROOT / "sample_data"

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS release_windows (
        track_id TEXT PRIMARY KEY,
        artist_id TEXT NOT NULL,
        release_ts TEXT NOT NULL,
        valid_from TEXT NOT NULL,
        valid_until TEXT NOT NULL,
        catalog_version TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artist_exposures (
        exposure_id INTEGER PRIMARY KEY AUTOINCREMENT,
        listener_id TEXT NOT NULL,
        artist_id TEXT NOT NULL,
        track_id TEXT NOT NULL,
        slot_seq INTEGER NOT NULL,
        played_at TEXT NOT NULL,
        slate_id TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_artist_exposures_listener_seq
    ON artist_exposures (listener_id, slot_seq DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS indie_quota_budgets (
        schedule_id TEXT NOT NULL,
        tier_id TEXT NOT NULL,
        weight REAL NOT NULL,
        initial_budget INTEGER NOT NULL,
        consumed_budget INTEGER NOT NULL DEFAULT 0,
        remaining_budget INTEGER NOT NULL,
        budget_version INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (schedule_id, tier_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS indie_quota_ledger (
        ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
        schedule_id TEXT NOT NULL,
        slate_id TEXT NOT NULL,
        tier_id TEXT NOT NULL,
        allocated_slots INTEGER NOT NULL,
        consumed_slots INTEGER NOT NULL,
        budget_version INTEGER NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS slate_journal (
        slate_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        listener_id TEXT NOT NULL,
        request_ts TEXT NOT NULL,
        catalog_version TEXT NOT NULL,
        spacing_policy_version TEXT NOT NULL,
        budget_version INTEGER NOT NULL,
        calibration_version INTEGER NOT NULL DEFAULT 0,
        total_tracks INTEGER NOT NULL,
        indie_tracks INTEGER NOT NULL,
        reconciled INTEGER NOT NULL DEFAULT 1,
        audit_payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS slate_items (
        slate_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        track_id TEXT NOT NULL,
        artist_id TEXT NOT NULL,
        genre TEXT NOT NULL,
        mood TEXT NOT NULL,
        is_indie INTEGER NOT NULL,
        indie_tier TEXT NOT NULL,
        final_score REAL NOT NULL,
        spacing_rule TEXT NOT NULL,
        PRIMARY KEY (slate_id, position),
        FOREIGN KEY (slate_id) REFERENCES slate_journal(slate_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calibration_batches (
        batch_id TEXT PRIMARY KEY,
        feedback_digest TEXT NOT NULL,
        status TEXT NOT NULL,
        sample_count INTEGER NOT NULL,
        sealed_ts TEXT NOT NULL,
        received_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calibration_publications (
        calibration_version INTEGER PRIMARY KEY,
        batch_id TEXT NOT NULL UNIQUE,
        effective_channels TEXT NOT NULL,
        ineffective_channels TEXT NOT NULL,
        slot_summary TEXT NOT NULL,
        receipt_json TEXT NOT NULL,
        published_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calibration_channel_states (
        channel TEXT PRIMARY KEY,
        active_version INTEGER NOT NULL,
        sample_count INTEGER NOT NULL,
        evidence_hash TEXT NOT NULL,
        artifact_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calibration_quarantine (
        quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        track_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        observed_ts TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calibration_slot_ledger (
        entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
        calibration_version INTEGER NOT NULL,
        channel TEXT NOT NULL,
        provisional_slots INTEGER NOT NULL,
        reserved_slots INTEGER NOT NULL,
        released_slots INTEGER NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
)


def parse_utc_epoch(timestamp: str) -> float:
    """Parse an ISO-8601 timestamp string into UTC epoch seconds."""
    cleaned = timestamp.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def utc_now_iso() -> str:
    """Return current UTC timestamp in compact ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_mix_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load reranking policy JSON from disk."""
    target = Path(policy_path) if policy_path else Path(os.environ.get("MUSIC_MIX_POLICY_PATH", DEFAULT_POLICY_PATH))
    with target.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Policy file must contain a JSON object: {target}")
    return data


def write_json_atomic(destination: str | Path, payload: dict[str, Any]) -> Path:
    """Persist JSON atomically via same-directory temporary file, fsync, and os.replace."""
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


class PlaylistDatabase:
    """SQLite WAL connection wrapper shared across persistence-backed domain services."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Write-serialized transaction (BEGIN IMMEDIATE) for version-assigning publishers.

        Concurrent publishers queue on the write lock instead of racing a deferred
        read-then-write upgrade, so monotonic versions cannot be assigned twice.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize_schema(self) -> None:
        with self.transaction() as conn:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)
            self._ensure_column(conn, "slate_journal", "calibration_version", "INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        """Idempotently add a column to a pre-existing table created by an older schema."""
        existing = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def journal_mode(self) -> str:
        conn = self.connect()
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"
        finally:
            conn.close()
