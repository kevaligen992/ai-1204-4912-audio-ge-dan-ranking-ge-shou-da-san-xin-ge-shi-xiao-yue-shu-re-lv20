"""Service facade for idempotent, versioned channel feedback calibration publication."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping, Sequence
from music_mix_rerank.channel_calibration_registry.calibration_store import (
    allocatable_pool_total,
    build_slot_summary,
    compute_slot_movements,
    load_active_anchors,
    load_latest_receipt,
    load_receipt_by_batch,
    next_calibration_version,
    persist_publication,
    review_batch_evidence,
)
from music_mix_rerank.channel_calibration_registry.contracts import (
    REASON_BATCH_ALREADY_SEALED,
    REASON_LATE_ARRIVAL,
    REASON_UNKNOWN_BATCH,
    VERDICT_EFFECTIVE,
    ActiveCalibrationView,
    BatchConflictError,
    CalibrationPublishReceipt,
    ChannelCalibrationPolicy,
    ChannelFeedbackBatch,
    ChannelFeedbackSample,
    QuarantinedSample,
)
from music_mix_rerank.core.playlist_db import PlaylistDatabase, parse_utc_epoch, utc_now_iso
from music_mix_rerank.skip_rate_debiaser.contracts import ChannelCalibrationAnchor
from music_mix_rerank.skip_rate_debiaser.contracts import SkipDebiasPolicy


class ChannelCalibrationService:
    """Publishes reviewed channel calibration versions with idempotent receipts and slot conservation."""

    def __init__(
        self,
        db: PlaylistDatabase,
        policy: ChannelCalibrationPolicy,
        debias_policy: SkipDebiasPolicy,
    ) -> None:
        self.db = db
        self.policy = policy
        self.debias_policy = debias_policy

    @classmethod
    def from_policy_dict(
        cls,
        db: PlaylistDatabase,
        policy_config: Mapping[str, Any],
    ) -> "ChannelCalibrationService":
        section = policy_config.get("channel_calibration", {})
        debias_section = policy_config.get("skip_debiaser", {})
        return cls(
            db=db,
            policy=ChannelCalibrationPolicy.from_dict(dict(section)),
            debias_policy=SkipDebiasPolicy.from_dict(dict(debias_section)),
        )

    def publish_batch(self, batch: ChannelFeedbackBatch) -> CalibrationPublishReceipt:
        """Publish a sealed feedback batch into a new calibration version.

        Idempotent on ``batch_id``: retries and concurrent publishers of the same batch replay
        the stored receipt without advancing the version or rewriting slot ledger rows.
        """
        digest = batch.digest()
        with self.db.immediate_transaction() as conn:
            existing_batch = conn.execute(
                "SELECT feedback_digest FROM calibration_batches WHERE batch_id = ?",
                (batch.batch_id,),
            ).fetchone()
            if existing_batch is not None:
                if str(existing_batch["feedback_digest"]) != digest:
                    raise BatchConflictError(
                        f"batch_id {batch.batch_id} already published with a different feedback digest"
                    )
                stored = load_receipt_by_batch(conn, batch.batch_id)
                if stored is None:  # pragma: no cover - defensive, batch implies publication
                    raise BatchConflictError(f"batch_id {batch.batch_id} sealed without a publication record")
                return replace(stored, idempotent_replay=True)

            reviews, quarantined, anchors = review_batch_evidence(batch, self.policy, self.debias_policy)
            version = next_calibration_version(conn)
            movements = compute_slot_movements(reviews, self.policy)

            effective = tuple(sorted(r.channel for r in reviews if r.verdict == VERDICT_EFFECTIVE))
            ineffective = tuple(
                sorted((r for r in reviews if r.verdict != VERDICT_EFFECTIVE), key=lambda r: r.channel)
            )
            released_now = sum(m.released_slots for m in movements)
            pool_after = allocatable_pool_total(conn) + released_now
            receipt = CalibrationPublishReceipt(
                batch_id=batch.batch_id,
                calibration_version=version,
                idempotent_replay=False,
                effective_channels=effective,
                ineffective_channels=ineffective,
                reviews=tuple(sorted(reviews, key=lambda r: r.channel)),
                quarantined=tuple(quarantined),
                slot_summary=build_slot_summary(movements, pool_after),
                published_at=utc_now_iso(),
            )
            persist_publication(
                conn=conn,
                batch=batch,
                digest=digest,
                version=version,
                reviews=reviews,
                quarantined=quarantined,
                anchors=anchors,
                movements=movements,
                receipt=receipt,
            )
            return receipt

    def publish_batch_dict(self, raw: Mapping[str, Any]) -> CalibrationPublishReceipt:
        """Adapter accepting a raw JSON batch payload."""
        return self.publish_batch(ChannelFeedbackBatch.from_dict(dict(raw)))

    def submit_late_samples(
        self,
        batch_id: str,
        samples: Sequence[ChannelFeedbackSample],
    ) -> list[QuarantinedSample]:
        """Quarantine samples delivered after a batch sealed/published; never mutates published state."""
        quarantined: list[QuarantinedSample] = []
        now_iso = utc_now_iso()
        with self.db.immediate_transaction() as conn:
            batch_row = conn.execute(
                "SELECT sealed_ts FROM calibration_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            sealed_epoch = parse_utc_epoch(str(batch_row["sealed_ts"])) if batch_row else None
            for sample in samples:
                if batch_row is None:
                    reason = REASON_UNKNOWN_BATCH
                elif sealed_epoch is not None and parse_utc_epoch(sample.observed_ts) > sealed_epoch:
                    reason = REASON_LATE_ARRIVAL
                else:
                    reason = REASON_BATCH_ALREADY_SEALED
                item = QuarantinedSample(batch_id, sample.channel, sample.track_id, reason, sample.observed_ts)
                conn.execute(
                    """
                    INSERT INTO calibration_quarantine (batch_id, channel, track_id, reason, observed_ts, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (item.batch_id, item.channel, item.track_id, item.reason, item.observed_ts, now_iso),
                )
                quarantined.append(item)
        return quarantined

    def active_publication(self) -> ActiveCalibrationView | None:
        """Return the latest published calibration scope the next playlist must reference."""
        conn = self.db.connect()
        try:
            receipt = load_latest_receipt(conn)
            if receipt is None:
                return None
            pool = allocatable_pool_total(conn)
        finally:
            conn.close()
        return ActiveCalibrationView(
            calibration_version=receipt.calibration_version,
            batch_id=receipt.batch_id,
            effective_channels=receipt.effective_channels,
            ineffective_channels=tuple(r.channel for r in receipt.ineffective_channels),
            allocatable_pool=pool,
            published_at=receipt.published_at,
        )

    def active_anchors(self) -> dict[str, ChannelCalibrationAnchor]:
        """Load the currently effective per-channel calibration anchors for the rerank pipeline."""
        conn = self.db.connect()
        try:
            return load_active_anchors(conn)
        finally:
            conn.close()

    def receipt_for(self, batch_id: str) -> CalibrationPublishReceipt | None:
        conn = self.db.connect()
        try:
            return load_receipt_by_batch(conn, batch_id)
        finally:
            conn.close()

    def pool_status(self) -> dict[str, Any]:
        """Cumulative conserved uplift slot pool: provisional == reserved + released."""
        conn = self.db.connect()
        try:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(provisional_slots), 0) AS provisional,
                       COALESCE(SUM(reserved_slots), 0) AS reserved,
                       COALESCE(SUM(released_slots), 0) AS released
                FROM calibration_slot_ledger
                """
            ).fetchone()
        finally:
            conn.close()
        provisional = int(row["provisional"])
        reserved = int(row["reserved"])
        released = int(row["released"])
        return {
            "provisional_total": provisional,
            "reserved_total": reserved,
            "released_total": released,
            "allocatable_pool": released,
            "conserved": provisional == reserved + released,
        }

    def quarantine_list(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        conn = self.db.connect()
        try:
            if batch_id is None:
                rows = conn.execute(
                    """
                    SELECT batch_id, channel, track_id, reason, observed_ts, recorded_at
                    FROM calibration_quarantine ORDER BY quarantine_id ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT batch_id, channel, track_id, reason, observed_ts, recorded_at
                    FROM calibration_quarantine WHERE batch_id = ? ORDER BY quarantine_id ASC
                    """,
                    (batch_id,),
                ).fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]
