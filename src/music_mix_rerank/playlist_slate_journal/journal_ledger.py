"""SQLite WAL ledger persistence, atomic JSON snapshot serialization, and conservation verifier."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from music_mix_rerank.core.playlist_db import PlaylistDatabase, utc_now_iso, write_json_atomic
from music_mix_rerank.indie_track_uplifter.contracts import QuotaConservationStatus
from music_mix_rerank.mood_diversity_solver.contracts import SolvedPlaylistSlate
from music_mix_rerank.playlist_slate_journal.contracts import (
    JournalReconciliationReport,
    JournalReplayRecord,
)


def derive_slate_id(
    request_id: str,
    listener_id: str,
    request_ts: str,
    track_ids: list[str],
    existing_count: int = 0,
) -> str:
    """Create a deterministic, collision-resistant slate identifier for audit replay."""
    seed = f"{request_id}|{listener_id}|{request_ts}|{','.join(track_ids)}|{existing_count}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"slate_{digest}"


def compute_consumed_by_tier(
    slate: SolvedPlaylistSlate,
    tracked_tiers: set[str],
) -> dict[str, int]:
    """Count placed indie tracks per tracked quota tier, capped by quota_filled or tier budget eligibility."""
    consumed: dict[str, int] = {tier: 0 for tier in sorted(tracked_tiers)}
    for item in slate.items:
        if item.is_indie and item.quota_filled and item.indie_tier in tracked_tiers:
            consumed[item.indie_tier] += 1
    return consumed


def insert_slate_journal_rows(
    db: PlaylistDatabase,
    slate_id: str,
    slate: SolvedPlaylistSlate,
    request_ts: str,
    catalog_version: str,
    spacing_policy_version: str,
    budget_version: int,
    reconciled: bool,
    calibration_version: int = 0,
) -> None:
    """Write journal header and ordered slate_items into SQLite WAL inside one transaction."""
    created_at = utc_now_iso()
    indie_count = sum(1 for item in slate.items if item.is_indie)
    audit_json = json.dumps(slate.to_dict(), ensure_ascii=False, sort_keys=True)

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO slate_journal (
                slate_id, request_id, listener_id, request_ts,
                catalog_version, spacing_policy_version, budget_version, calibration_version,
                total_tracks, indie_tracks, reconciled, audit_payload, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                slate_id,
                slate.request_id,
                slate.listener_id,
                request_ts,
                catalog_version,
                spacing_policy_version,
                budget_version,
                calibration_version,
                len(slate.items),
                indie_count,
                1 if reconciled else 0,
                audit_json,
                created_at,
            ),
        )
        for item in slate.items:
            conn.execute(
                """
                INSERT INTO slate_items (
                    slate_id, position, track_id, artist_id, genre, mood,
                    is_indie, indie_tier, final_score, spacing_rule
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slate_id,
                    item.position,
                    item.track_id,
                    item.artist_id,
                    item.genre,
                    item.mood,
                    1 if item.is_indie else 0,
                    item.indie_tier,
                    item.final_score,
                    item.spacing_rule,
                ),
            )


def persist_atomic_replay_snapshot(
    snapshot_dir: str | Path,
    slate_id: str,
    payload: dict[str, Any],
) -> Path:
    """Persist an atomic JSON snapshot file for offline audit replay."""
    target = Path(snapshot_dir) / f"{slate_id}.json"
    return write_json_atomic(target, payload)


def fetch_replay_record(db: PlaylistDatabase, slate_id: str) -> JournalReplayRecord | None:
    """Load one committed slate and its ordered track rows from SQLite WAL."""
    conn = db.connect()
    try:
        header = conn.execute(
            """
            SELECT slate_id, request_id, listener_id, request_ts,
                   catalog_version, spacing_policy_version, budget_version, calibration_version,
                   total_tracks, indie_tracks, reconciled, audit_payload
            FROM slate_journal
            WHERE slate_id = ?
            """,
            (slate_id,),
        ).fetchone()
        if header is None:
            return None
        item_rows = conn.execute(
            """
            SELECT position, track_id, artist_id, genre, mood,
                   is_indie, indie_tier, final_score, spacing_rule
            FROM slate_items
            WHERE slate_id = ?
            ORDER BY position ASC
            """,
            (slate_id,),
        ).fetchall()
    finally:
        conn.close()

    items = tuple(
        {
            "position": int(row["position"]),
            "track_id": str(row["track_id"]),
            "artist_id": str(row["artist_id"]),
            "genre": str(row["genre"]),
            "mood": str(row["mood"]),
            "is_indie": bool(row["is_indie"]),
            "indie_tier": str(row["indie_tier"]),
            "final_score": float(row["final_score"]),
            "spacing_rule": str(row["spacing_rule"]),
        }
        for row in item_rows
    )
    audit_payload = json.loads(str(header["audit_payload"]))
    return JournalReplayRecord(
        slate_id=str(header["slate_id"]),
        request_id=str(header["request_id"]),
        listener_id=str(header["listener_id"]),
        request_ts=str(header["request_ts"]),
        catalog_version=str(header["catalog_version"]),
        spacing_policy_version=str(header["spacing_policy_version"]),
        budget_version=int(header["budget_version"]),
        total_tracks=int(header["total_tracks"]),
        indie_tracks=int(header["indie_tracks"]),
        reconciled=bool(header["reconciled"]),
        items=items,
        audit_payload=audit_payload,
        calibration_version=int(header["calibration_version"]),
    )


def build_reconciliation_report(
    db: PlaylistDatabase,
    schedule_id: str,
    quota_status: QuotaConservationStatus,
) -> JournalReconciliationReport:
    """Cross-check journal headers, slate_items, committed exposures, and indie quota conservation."""
    conn = db.connect()
    try:
        j_row = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(total_tracks), 0) AS expected_items FROM slate_journal"
        ).fetchone()
        i_row = conn.execute("SELECT COUNT(*) AS cnt FROM slate_items").fetchone()
        e_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM artist_exposures WHERE slate_id != ''"
        ).fetchone()
    finally:
        conn.close()

    slate_count = int(j_row["cnt"]) if j_row else 0
    expected_items = int(j_row["expected_items"]) if j_row else 0
    item_count = int(i_row["cnt"]) if i_row else 0
    exposure_count = int(e_row["cnt"]) if e_row else 0

    discrepancies: list[str] = []
    items_match = item_count == expected_items
    exposures_match = exposure_count == expected_items

    if not items_match:
        discrepancies.append(f"slate_items count ({item_count}) != journal sum ({expected_items})")
    if not exposures_match:
        discrepancies.append(f"committed artist_exposures ({exposure_count}) != journal sum ({expected_items})")
    if not quota_status.conserved:
        discrepancies.append(
            f"indie quota not conserved: initial={quota_status.total_initial}, "
            f"consumed={quota_status.total_consumed}, remaining={quota_status.total_remaining}, "
            f"ledger={quota_status.ledger_consumed_sum}"
        )

    return JournalReconciliationReport(
        schedule_id=schedule_id,
        slate_count=slate_count,
        item_count=item_count,
        exposure_count=exposure_count,
        quota_initial=quota_status.total_initial,
        quota_consumed=quota_status.total_consumed,
        quota_remaining=quota_status.total_remaining,
        quota_conserved=quota_status.conserved,
        item_count_matches_journal=items_match,
        exposure_count_matches_journal=exposures_match,
        all_checks_passed=(len(discrepancies) == 0),
        discrepancies=tuple(discrepancies),
    )
