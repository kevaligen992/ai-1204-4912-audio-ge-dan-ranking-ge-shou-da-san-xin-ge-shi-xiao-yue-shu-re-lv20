"""Data contracts for versioned channel feedback calibration publication and receipts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

VERDICT_EFFECTIVE = "EFFECTIVE"
VERDICT_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
VERDICT_NO_VALID_SAMPLES = "NO_VALID_SAMPLES"

REASON_LATE_ARRIVAL = "LATE_ARRIVAL"
REASON_INVALID_EVIDENCE = "INVALID_EVIDENCE"
REASON_BATCH_ALREADY_SEALED = "BATCH_ALREADY_SEALED"
REASON_UNKNOWN_BATCH = "UNKNOWN_BATCH"


class BatchConflictError(ValueError):
    """Raised when a batch_id is republished with a different feedback digest."""


@dataclass(frozen=True)
class ChannelCalibrationPolicy:
    """Evidence review thresholds and per-channel uplift slot reservation sizing."""

    min_samples_per_channel: int
    uplift_slots_per_channel: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChannelCalibrationPolicy":
        return cls(
            min_samples_per_channel=max(1, int(raw.get("min_samples_per_channel", 3))),
            uplift_slots_per_channel=max(0, int(raw.get("uplift_slots_per_channel", 2))),
        )


@dataclass(frozen=True)
class ChannelFeedbackSample:
    """One observed channel feedback record carrying its own observation timestamp."""

    track_id: str
    channel: str
    historical_position: int
    raw_skip_rate: float
    channel_engagement_raw: float
    observed_ts: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChannelFeedbackSample":
        return cls(
            track_id=str(raw["track_id"]),
            channel=str(raw.get("channel", "default")),
            historical_position=max(1, int(raw.get("historical_position", 1))),
            raw_skip_rate=float(raw.get("raw_skip_rate", 0.2)),
            channel_engagement_raw=float(raw.get("channel_engagement_raw", 0.5)),
            observed_ts=str(raw.get("observed_ts", "")),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "channel": self.channel,
            "historical_position": self.historical_position,
            "raw_skip_rate": self.raw_skip_rate,
            "channel_engagement_raw": self.channel_engagement_raw,
            "observed_ts": self.observed_ts,
        }


@dataclass(frozen=True)
class ChannelFeedbackBatch:
    """A sealed delivery of channel feedback samples identified by an idempotent batch_id."""

    batch_id: str
    sealed_ts: str
    samples: tuple[ChannelFeedbackSample, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChannelFeedbackBatch":
        samples = tuple(
            ChannelFeedbackSample.from_dict(dict(item)) for item in raw.get("samples", [])
        )
        return cls(
            batch_id=str(raw["batch_id"]),
            sealed_ts=str(raw["sealed_ts"]),
            samples=samples,
        )

    def digest(self) -> str:
        """Deterministic content hash used to distinguish retries from conflicting redeliveries."""
        canonical = [s.canonical() for s in sorted(self.samples, key=lambda s: (s.channel, s.track_id, s.observed_ts))]
        payload = {"batch_id": self.batch_id, "sealed_ts": self.sealed_ts, "samples": canonical}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ChannelEvidenceReview:
    """Auditable per-channel evidence verdict behind a calibration publication."""

    channel: str
    total_samples: int
    valid_samples: int
    late_samples: int
    invalid_samples: int
    evidence_hash: str
    verdict: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "total_samples": self.total_samples,
            "valid_samples": self.valid_samples,
            "late_samples": self.late_samples,
            "invalid_samples": self.invalid_samples,
            "evidence_hash": self.evidence_hash,
            "verdict": self.verdict,
        }


@dataclass(frozen=True)
class QuarantinedSample:
    """A feedback sample excluded from calibration and barred from mutating published state."""

    batch_id: str
    channel: str
    track_id: str
    reason: str
    observed_ts: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "channel": self.channel,
            "track_id": self.track_id,
            "reason": self.reason,
            "observed_ts": self.observed_ts,
        }


@dataclass(frozen=True)
class ChannelSlotMovement:
    """Provisional uplift slot fate for one channel within a publication."""

    channel: str
    provisional_slots: int
    reserved_slots: int
    released_slots: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "provisional_slots": self.provisional_slots,
            "reserved_slots": self.reserved_slots,
            "released_slots": self.released_slots,
        }


@dataclass(frozen=True)
class SupportSlotSummary:
    """Conserved uplift slot accounting: provisional == reserved + released back to pool."""

    provisional_total: int
    reserved_total: int
    released_total: int
    allocatable_pool: int
    by_channel: tuple[ChannelSlotMovement, ...] = field(default_factory=tuple)

    @property
    def conserved(self) -> bool:
        return self.provisional_total == self.reserved_total + self.released_total

    def to_dict(self) -> dict[str, Any]:
        return {
            "provisional_total": self.provisional_total,
            "reserved_total": self.reserved_total,
            "released_total": self.released_total,
            "allocatable_pool": self.allocatable_pool,
            "conserved": self.conserved,
            "by_channel": [item.to_dict() for item in self.by_channel],
        }


@dataclass(frozen=True)
class CalibrationPublishReceipt:
    """Receipt returned by a calibration publication: effective scope + non-effective channels."""

    batch_id: str
    calibration_version: int
    idempotent_replay: bool
    effective_channels: tuple[str, ...]
    ineffective_channels: tuple[ChannelEvidenceReview, ...]
    reviews: tuple[ChannelEvidenceReview, ...]
    quarantined: tuple[QuarantinedSample, ...]
    slot_summary: SupportSlotSummary
    published_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "calibration_version": self.calibration_version,
            "idempotent_replay": self.idempotent_replay,
            "effective_channels": list(self.effective_channels),
            "ineffective_channels": [item.to_dict() for item in self.ineffective_channels],
            "reviews": [item.to_dict() for item in self.reviews],
            "quarantined": [item.to_dict() for item in self.quarantined],
            "slot_summary": self.slot_summary.to_dict(),
            "published_at": self.published_at,
        }


@dataclass(frozen=True)
class ActiveCalibrationView:
    """Latest published calibration scope that the next playlist rerank must reference."""

    calibration_version: int
    batch_id: str
    effective_channels: tuple[str, ...]
    ineffective_channels: tuple[str, ...]
    allocatable_pool: int
    published_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration_version": self.calibration_version,
            "batch_id": self.batch_id,
            "effective_channels": list(self.effective_channels),
            "ineffective_channels": list(self.ineffective_channels),
            "allocatable_pool": self.allocatable_pool,
            "published_at": self.published_at,
        }
