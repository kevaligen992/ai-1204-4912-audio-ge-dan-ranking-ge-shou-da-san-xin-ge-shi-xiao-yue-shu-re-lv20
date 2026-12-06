"""Service facade orchestrating slate commit, cross-module state propagation, and audit reconciliation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from music_mix_rerank.artist_spacing_guard.service import ArtistSpacingService
from music_mix_rerank.core.playlist_db import PlaylistDatabase
from music_mix_rerank.indie_track_uplifter.contracts import QuotaReservation
from music_mix_rerank.indie_track_uplifter.service import IndieQuotaService
from music_mix_rerank.mood_diversity_solver.contracts import SolvedPlaylistSlate
from music_mix_rerank.playlist_slate_journal.contracts import (
    JournalCommitReceipt,
    JournalReconciliationReport,
    JournalReplayRecord,
)
from music_mix_rerank.playlist_slate_journal.journal_ledger import (
    build_reconciliation_report,
    compute_consumed_by_tier,
    derive_slate_id,
    fetch_replay_record,
    insert_slate_journal_rows,
    persist_atomic_replay_snapshot,
)


class PlaylistSlateJournalService:
    """Commits solved slates to SQLite WAL, propagates exposures & quota decrements, and verifies conservation."""

    def __init__(
        self,
        db: PlaylistDatabase,
        spacing_service: ArtistSpacingService,
        quota_service: IndieQuotaService,
        snapshot_dir: str | Path | None = None,
    ) -> None:
        self.db = db
        self.spacing_service = spacing_service
        self.quota_service = quota_service
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None

    def commit_slate(
        self,
        slate: SolvedPlaylistSlate,
        request_ts: str,
        catalog_version: str,
        spacing_policy_version: str,
        quota_reservation: QuotaReservation,
        calibration_version: int = 0,
    ) -> JournalCommitReceipt:
        """Persist slate, append artist exposures to M4, decrement indie quota in M6, and write JSON audit."""
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM slate_journal").fetchone()
            existing_count = int(row["cnt"]) if row else 0
        finally:
            conn.close()

        track_ids = [item.track_id for item in slate.items]
        slate_id = derive_slate_id(
            request_id=slate.request_id,
            listener_id=slate.listener_id,
            request_ts=request_ts,
            track_ids=track_ids,
            existing_count=existing_count,
        )

        tracked_tiers = set(quota_reservation.slots_by_tier.keys())
        consumed_by_tier = compute_consumed_by_tier(slate, tracked_tiers)

        quota_status = self.quota_service.commit_consumption(
            schedule_id=quota_reservation.schedule_id,
            slate_id=slate_id,
            allocated_by_tier=quota_reservation.slots_by_tier,
            consumed_by_tier=consumed_by_tier,
        )

        played_pairs = [(item.artist_id, item.track_id) for item in slate.items]
        exposures_written = self.spacing_service.record_committed_slate_exposures(
            listener_id=slate.listener_id,
            slate_id=slate_id,
            played_items=played_pairs,
            played_at=request_ts,
        )

        insert_slate_journal_rows(
            db=self.db,
            slate_id=slate_id,
            slate=slate,
            request_ts=request_ts,
            catalog_version=catalog_version,
            spacing_policy_version=spacing_policy_version,
            budget_version=quota_status.budget_version,
            reconciled=quota_status.conserved,
            calibration_version=calibration_version,
        )

        snapshot_str: str | None = None
        if self.snapshot_dir is not None:
            snapshot_payload: dict[str, Any] = {
                "slate_id": slate_id,
                "request_ts": request_ts,
                "catalog_version": catalog_version,
                "spacing_policy_version": spacing_policy_version,
                "budget_version": quota_status.budget_version,
                "calibration_version": calibration_version,
                "quota_conservation": quota_status.to_dict(),
                "slate": slate.to_dict(),
            }
            snapshot_path = persist_atomic_replay_snapshot(self.snapshot_dir, slate_id, snapshot_payload)
            snapshot_str = str(snapshot_path)

        return JournalCommitReceipt(
            slate_id=slate_id,
            request_id=slate.request_id,
            listener_id=slate.listener_id,
            request_ts=request_ts,
            catalog_version=catalog_version,
            spacing_policy_version=spacing_policy_version,
            budget_version=quota_status.budget_version,
            total_tracks=len(slate.items),
            indie_tracks=sum(1 for item in slate.items if item.is_indie),
            exposures_recorded=exposures_written,
            quota_conserved=quota_status.conserved,
            snapshot_path=snapshot_str,
            calibration_version=calibration_version,
        )

    def replay_slate(self, slate_id: str) -> JournalReplayRecord | None:
        """Load a previously committed playlist slate for audit inspection."""
        return fetch_replay_record(self.db, slate_id)

    def list_recent_slates(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent journal headers ordered newest first."""
        conn = self.db.connect()
        try:
            rows = conn.execute(
                """
                SELECT slate_id, request_id, listener_id, request_ts,
                       catalog_version, spacing_policy_version, budget_version, calibration_version,
                       total_tracks, indie_tracks, reconciled, created_at
                FROM slate_journal
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]

    def reconcile(self, schedule_id: str) -> JournalReconciliationReport:
        """Reconcile all journaled slates against slate_items, artist exposures, and indie quota conservation."""
        quota_status = self.quota_service.audit_conservation(schedule_id)
        return build_reconciliation_report(self.db, schedule_id, quota_status)
