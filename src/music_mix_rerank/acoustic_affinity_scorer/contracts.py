"""Data contracts for acoustic affinity scoring and OOD track rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AcousticAffinityPolicy:
    """Frozen corpus statistics and calibration thresholds for acoustic scoring."""

    temperature: float
    ood_distance_threshold: float
    ood_energy_threshold: float
    feature_names: tuple[str, ...]
    corpus_mean: dict[str, float]
    corpus_std: dict[str, float]
    head_weights: tuple[float, ...]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AcousticAffinityPolicy":
        feature_names = tuple(str(name) for name in raw["feature_names"])
        corpus_mean = {str(k): float(v) for k, v in raw["corpus_mean"].items()}
        corpus_std = {str(k): max(float(v), 1e-6) for k, v in raw["corpus_std"].items()}
        head_weights = tuple(float(w) for w in raw["head_weights"])
        temperature = float(raw["temperature"])
        if temperature <= 0.0:
            raise ValueError("Calibration temperature must be strictly positive")
        return cls(
            temperature=temperature,
            ood_distance_threshold=float(raw["ood_distance_threshold"]),
            ood_energy_threshold=float(raw["ood_energy_threshold"]),
            feature_names=feature_names,
            corpus_mean=corpus_mean,
            corpus_std=corpus_std,
            head_weights=head_weights,
        )


@dataclass(frozen=True)
class TrackAcousticInput:
    """Single candidate track acoustic vector and raw multi-head logits."""

    track_id: str
    acoustic_features: dict[str, float]
    head_logits: tuple[float, ...]
    is_padding: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TrackAcousticInput":
        return cls(
            track_id=str(raw["track_id"]),
            acoustic_features={str(k): float(v) for k, v in raw.get("acoustic_features", {}).items()},
            head_logits=tuple(float(v) for v in raw.get("head_logits", (0.0, 0.0, 0.0))),
            is_padding=bool(raw.get("is_padding", False)),
        )


@dataclass(frozen=True)
class AffinityScoreRecord:
    """Calibrated affinity output for one candidate track."""

    track_id: str
    calibrated_affinity: float
    profile_similarity: float
    head_probabilities: tuple[float, ...]
    energy_score: float
    ood_distance: float
    is_ood: bool
    rejection_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "calibrated_affinity": round(self.calibrated_affinity, 8),
            "profile_similarity": round(self.profile_similarity, 8),
            "head_probabilities": [round(p, 8) for p in self.head_probabilities],
            "energy_score": round(self.energy_score, 8),
            "ood_distance": round(self.ood_distance, 8),
            "is_ood": self.is_ood,
            "rejection_reason": self.rejection_reason,
        }


@dataclass(frozen=True)
class AffinityBatchReport:
    """Batch scoring output separating accepted tracks from OOD rejections."""

    records: tuple[AffinityScoreRecord, ...] = field(default_factory=tuple)
    accepted_ids: tuple[str, ...] = field(default_factory=tuple)
    rejected_ood_ids: tuple[str, ...] = field(default_factory=tuple)
    padding_skipped: int = 0
    temperature: float = 1.0

    def score_map(self) -> dict[str, AffinityScoreRecord]:
        return {rec.track_id: rec for rec in self.records}

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "padding_skipped": self.padding_skipped,
            "accepted_count": len(self.accepted_ids),
            "rejected_ood_count": len(self.rejected_ood_ids),
            "accepted_ids": list(self.accepted_ids),
            "rejected_ood_ids": list(self.rejected_ood_ids),
            "records": [rec.to_dict() for rec in self.records],
        }
