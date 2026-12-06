"""Evidence review, slot movement accounting, and WAL persistence for calibration publications."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from typing import Any, Sequence

from music_mix_rerank.channel_calibration_registry.contracts import (
    REASON_INVALID_EVIDENCE,
    REASON_LATE_ARRIVAL,
    VERDICT_EFFECTIVE,
    VERDICT_INSUFFICIENT_EVIDENCE,
    VERDICT_NO_VALID_SAMPLES,
    CalibrationPublishReceipt,
    ChannelCalibrationPolicy,
    ChannelEvidenceReview,
    ChannelFeedbackBatch,
    ChannelFeedbackSample,
    ChannelSlotMovement,
    QuarantinedSample,
    SupportSlotSummary,
)
from music_mix_rerank.core.playlist_db import parse_utc_epoch, utc_now_iso
from music_mix_rerank.skip_rate_debiaser.contracts import (
    ChannelCalibrationAnchor,
    TrackExposureFeedback,
)
from music_mix_rerank.skip_rate_debiaser.ips_calibrator import compute_snips_baseline


def _sample_is_valid(sample: ChannelFeedbackSample) -> bool:
    """A verifiable sample needs finite signals and a usable observation timestamp."""
    if not sample.observed_ts:
        return False
    try:
        parse_utc_epoch(sample.observed_ts)
    except ValueError:
        return False
    return math.isfinite(sample.raw_skip_rate) and math.isfinite(sample.channel_engagement_raw)


def _evidence_hash(channel: str, valid_samples: Sequence[ChannelFeedbackSample]) -> str:
    canonical = [s.canonical() for s in sorted(valid_samples, key=lambda s: (s.track_id, s.observed_ts))]
    payload = {"channel": channel, "samples": canonical}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def review_batch_evidence(
    batch: ChannelFeedbackBatch,
    policy: ChannelCalibrationPolicy,
    debias_policy: Any,
) -> tuple[list[ChannelEvidenceReview], list[QuarantinedSample], dict[str, ChannelCalibrationAnchor]]:
    """Partition batch samples per channel into valid evidence, late arrivals, and invalid records.

    Channels with at least ``min_samples_per_channel`` valid on-time samples earn a new
    calibration anchor; the rest keep their previously published calibration.
    """
    sealed_epoch = parse_utc_epoch(batch.sealed_ts)
    by_channel: dict[str, list[ChannelFeedbackSample]] = {}
    for sample in batch.samples:
        by_channel.setdefault(sample.channel, []).append(sample)

    reviews: list[ChannelEvidenceReview] = []
    quarantined: list[QuarantinedSample] = []
    anchors: dict[str, ChannelCalibrationAnchor] = {}

    for channel in sorted(by_channel):
        samples = by_channel[channel]
        valid: list[ChannelFeedbackSample] = []
        late_count = 0
        invalid_count = 0
        for sample in samples:
            if not _sample_is_valid(sample):
                invalid_count += 1
                quarantined.append(
                    QuarantinedSample(batch.batch_id, channel, sample.track_id, REASON_INVALID_EVIDENCE, sample.observed_ts)
                )
                continue
            if parse_utc_epoch(sample.observed_ts) > sealed_epoch:
                late_count += 1
                quarantined.append(
                    QuarantinedSample(batch.batch_id, channel, sample.track_id, REASON_LATE_ARRIVAL, sample.observed_ts)
                )
                continue
            valid.append(sample)

        if len(valid) >= policy.min_samples_per_channel:
            verdict = VERDICT_EFFECTIVE
        elif valid:
            verdict = VERDICT_INSUFFICIENT_EVIDENCE
        else:
            verdict = VERDICT_NO_VALID_SAMPLES

        reviews.append(
            ChannelEvidenceReview(
                channel=channel,
                total_samples=len(samples),
                valid_samples=len(valid),
                late_samples=late_count,
                invalid_samples=invalid_count,
                evidence_hash=_evidence_hash(channel, valid),
                verdict=verdict,
            )
        )

        if verdict == VERDICT_EFFECTIVE:
            feedback = [
                TrackExposureFeedback(
                    track_id=s.track_id,
                    channel=channel,
                    historical_position=s.historical_position,
                    raw_skip_rate=s.raw_skip_rate,
                    channel_engagement_raw=s.channel_engagement_raw,
                )
                for s in valid
            ]
            anchors[channel] = ChannelCalibrationAnchor(
                channel=channel,
                knots=tuple(sorted(s.channel_engagement_raw for s in valid)),
                snips_baseline=compute_snips_baseline(feedback, debias_policy),
                version=0,  # assigned at publication time
            )

    return reviews, quarantined, anchors


def compute_slot_movements(
    reviews: Sequence[ChannelEvidenceReview],
    policy: ChannelCalibrationPolicy,
) -> list[ChannelSlotMovement]:
    """Reserve provisional uplift slots per channel; non-effective channels release theirs to the pool."""
    movements: list[ChannelSlotMovement] = []
    for review in reviews:
        provisional = policy.uplift_slots_per_channel
        if review.verdict == VERDICT_EFFECTIVE:
            movements.append(ChannelSlotMovement(review.channel, provisional, provisional, 0))
        else:
            movements.append(ChannelSlotMovement(review.channel, provisional, 0, provisional))
    return movements


def build_slot_summary(
    movements: Sequence[ChannelSlotMovement],
    allocatable_pool: int,
) -> SupportSlotSummary:
    provisional = sum(m.provisional_slots for m in movements)
    reserved = sum(m.reserved_slots for m in movements)
    released = sum(m.released_slots for m in movements)
    return SupportSlotSummary(
        provisional_total=provisional,
        reserved_total=reserved,
        released_total=released,
        allocatable_pool=allocatable_pool,
        by_channel=tuple(movements),
    )


def next_calibration_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(calibration_version), 0) AS v FROM calibration_publications").fetchone()
    return int(row["v"]) + 1


def allocatable_pool_total(conn: sqlite3.Connection) -> int:
    """Cumulative uplift slots released back to the allocatable pool across all publications."""
    row = conn.execute(
        "SELECT COALESCE(SUM(released_slots), 0) AS released FROM calibration_slot_ledger"
    ).fetchone()
    return int(row["released"])


def persist_publication(
    conn: sqlite3.Connection,
    batch: ChannelFeedbackBatch,
    digest: str,
    version: int,
    reviews: Sequence[ChannelEvidenceReview],
    quarantined: Sequence[QuarantinedSample],
    anchors: dict[str, ChannelCalibrationAnchor],
    movements: Sequence[ChannelSlotMovement],
    receipt: CalibrationPublishReceipt,
) -> None:
    """Write batch, publication, channel states, quarantine, and slot ledger rows atomically."""
    now_iso = utc_now_iso()
    conn.execute(
        """
        INSERT INTO calibration_batches (batch_id, feedback_digest, status, sample_count, sealed_ts, received_at)
        VALUES (?, ?, 'PUBLISHED', ?, ?, ?)
        """,
        (batch.batch_id, digest, len(batch.samples), batch.sealed_ts, now_iso),
    )
    effective = sorted(r.channel for r in reviews if r.verdict == VERDICT_EFFECTIVE)
    ineffective = sorted(r.channel for r in reviews if r.verdict != VERDICT_EFFECTIVE)
    conn.execute(
        """
        INSERT INTO calibration_publications (
            calibration_version, batch_id, effective_channels, ineffective_channels,
            slot_summary, receipt_json, published_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            version,
            batch.batch_id,
            json.dumps(effective),
            json.dumps(ineffective),
            json.dumps(receipt.slot_summary.to_dict(), sort_keys=True),
            json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
            now_iso,
        ),
    )
    for channel in effective:
        anchor = anchors[channel]
        artifact = {"knots": list(anchor.knots), "snips_baseline": anchor.snips_baseline}
        review = next(r for r in reviews if r.channel == channel)
        conn.execute(
            """
            INSERT INTO calibration_channel_states (
                channel, active_version, sample_count, evidence_hash, artifact_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel) DO UPDATE SET
                active_version = excluded.active_version,
                sample_count = excluded.sample_count,
                evidence_hash = excluded.evidence_hash,
                artifact_json = excluded.artifact_json,
                updated_at = excluded.updated_at
            """,
            (channel, version, review.valid_samples, review.evidence_hash, json.dumps(artifact), now_iso),
        )
    for item in quarantined:
        conn.execute(
            """
            INSERT INTO calibration_quarantine (batch_id, channel, track_id, reason, observed_ts, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (item.batch_id, item.channel, item.track_id, item.reason, item.observed_ts, now_iso),
        )
    for movement in movements:
        conn.execute(
            """
            INSERT INTO calibration_slot_ledger (
                calibration_version, channel, provisional_slots, reserved_slots, released_slots, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                version,
                movement.channel,
                movement.provisional_slots,
                movement.reserved_slots,
                movement.released_slots,
                now_iso,
            ),
        )


def load_receipt_by_batch(conn: sqlite3.Connection, batch_id: str) -> CalibrationPublishReceipt | None:
    row = conn.execute(
        "SELECT receipt_json FROM calibration_publications WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    if row is None:
        return None
    return receipt_from_dict(json.loads(str(row["receipt_json"])))


def load_latest_receipt(conn: sqlite3.Connection) -> CalibrationPublishReceipt | None:
    row = conn.execute(
        "SELECT receipt_json FROM calibration_publications ORDER BY calibration_version DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return receipt_from_dict(json.loads(str(row["receipt_json"])))


def load_active_anchors(conn: sqlite3.Connection) -> dict[str, ChannelCalibrationAnchor]:
    """Load each channel's currently effective published calibration anchor."""
    rows = conn.execute(
        "SELECT channel, active_version, artifact_json FROM calibration_channel_states"
    ).fetchall()
    anchors: dict[str, ChannelCalibrationAnchor] = {}
    for row in rows:
        artifact = json.loads(str(row["artifact_json"]))
        anchors[str(row["channel"])] = ChannelCalibrationAnchor(
            channel=str(row["channel"]),
            knots=tuple(float(k) for k in artifact.get("knots", [])),
            snips_baseline=float(artifact.get("snips_baseline", 0.5)),
            version=int(row["active_version"]),
        )
    return anchors


def receipt_from_dict(raw: dict[str, Any]) -> CalibrationPublishReceipt:
    reviews = tuple(ChannelEvidenceReview(**item) for item in raw.get("reviews", []))
    ineffective = tuple(ChannelEvidenceReview(**item) for item in raw.get("ineffective_channels", []))
    quarantined = tuple(QuarantinedSample(**item) for item in raw.get("quarantined", []))
    slot_raw = raw.get("slot_summary", {})
    movements = tuple(ChannelSlotMovement(**item) for item in slot_raw.get("by_channel", []))
    summary = SupportSlotSummary(
        provisional_total=int(slot_raw.get("provisional_total", 0)),
        reserved_total=int(slot_raw.get("reserved_total", 0)),
        released_total=int(slot_raw.get("released_total", 0)),
        allocatable_pool=int(slot_raw.get("allocatable_pool", 0)),
        by_channel=movements,
    )
    return CalibrationPublishReceipt(
        batch_id=str(raw["batch_id"]),
        calibration_version=int(raw["calibration_version"]),
        idempotent_replay=bool(raw.get("idempotent_replay", False)),
        effective_channels=tuple(str(c) for c in raw.get("effective_channels", [])),
        ineffective_channels=ineffective,
        reviews=reviews,
        quarantined=quarantined,
        slot_summary=summary,
        published_at=str(raw.get("published_at", "")),
    )
