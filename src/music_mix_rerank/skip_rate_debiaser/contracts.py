"""Data contracts for position-bias IPS debiasing and cross-channel quantile calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SkipDebiasPolicy:
    """Parameters governing position propensity clipping and channel score blending."""

    position_gamma: float
    propensity_floor: float
    max_ips_weight: float
    smoothing_prior: float
    blend_alpha: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SkipDebiasPolicy":
        gamma = float(raw["position_gamma"])
        floor = float(raw["propensity_floor"])
        max_w = float(raw["max_ips_weight"])
        alpha = float(raw["blend_alpha"])
        if not (0.0 < floor <= 1.0):
            raise ValueError("propensity_floor must be within (0, 1]")
        if max_w < 1.0:
            raise ValueError("max_ips_weight must be >= 1.0")
        if not (0.0 <= alpha <= 1.0):
            raise ValueError("blend_alpha must be within [0, 1]")
        return cls(
            position_gamma=max(0.0, gamma),
            propensity_floor=floor,
            max_ips_weight=max_w,
            smoothing_prior=float(raw.get("smoothing_prior", 0.5)),
            blend_alpha=alpha,
        )


@dataclass(frozen=True)
class ChannelCalibrationAnchor:
    """Externally published per-channel calibration parameters (quantile knots + SNIPS baseline).

    Produced by a versioned calibration publication; the rerank pipeline applies the anchor
    instead of re-deriving calibration from unverified in-batch feedback.
    """

    channel: str
    knots: tuple[float, ...]
    snips_baseline: float
    version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "knots": [round(k, 6) for k in self.knots],
            "snips_baseline": round(self.snips_baseline, 6),
            "version": self.version,
        }


@dataclass(frozen=True)
class TrackExposureFeedback:
    """Observed skip and channel engagement feedback at historical display position."""

    track_id: str
    channel: str
    historical_position: int
    raw_skip_rate: float
    channel_engagement_raw: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TrackExposureFeedback":
        return cls(
            track_id=str(raw["track_id"]),
            channel=str(raw.get("channel", "default")),
            historical_position=max(1, int(raw.get("historical_position", 1))),
            raw_skip_rate=float(raw.get("raw_skip_rate", 0.2)),
            channel_engagement_raw=float(raw.get("channel_engagement_raw", 0.5)),
        )


@dataclass(frozen=True)
class DebiasedTrackSignal:
    """Per-track IPS-debiased completion signal and quantile-calibrated channel score."""

    track_id: str
    channel: str
    historical_position: int
    propensity: float
    ips_weight: float
    debiased_completion: float
    channel_quantile: float
    calibrated_preference: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "channel": self.channel,
            "historical_position": self.historical_position,
            "propensity": round(self.propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "debiased_completion": round(self.debiased_completion, 6),
            "channel_quantile": round(self.channel_quantile, 6),
            "calibrated_preference": round(self.calibrated_preference, 6),
        }


@dataclass(frozen=True)
class ChannelCalibrationSummary:
    """Diagnostic summary of raw scale range and SNIPS completion per channel."""

    channel: str
    sample_count: int
    raw_min: float
    raw_max: float
    snips_completion: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "sample_count": self.sample_count,
            "raw_min": round(self.raw_min, 6),
            "raw_max": round(self.raw_max, 6),
            "snips_completion": round(self.snips_completion, 6),
        }


@dataclass(frozen=True)
class DebiasReport:
    """Output bundle containing calibrated track signals and channel summaries."""

    signals: tuple[DebiasedTrackSignal, ...] = field(default_factory=tuple)
    channel_summaries: tuple[ChannelCalibrationSummary, ...] = field(default_factory=tuple)

    def signal_map(self) -> dict[str, DebiasedTrackSignal]:
        return {sig.track_id: sig for sig in self.signals}

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_count": len(self.signals),
            "channel_summaries": [item.to_dict() for item in self.channel_summaries],
            "signals": [item.to_dict() for item in self.signals],
        }
