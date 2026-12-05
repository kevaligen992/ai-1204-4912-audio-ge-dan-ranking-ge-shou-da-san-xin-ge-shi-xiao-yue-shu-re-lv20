"""Data contracts for mood-coherent diversity reranking and empty-positive safe ranking metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class MoodDiversityPolicy:
    """Weights and window constraints governing playlist transition smoothness and diversity."""

    window_size: int
    relevance_weight: float
    coherence_weight: float
    diversity_weight: float
    max_tempo_jump_bpm: float
    same_genre_window_penalty: float
    default_slate_size: int
    hard_artist_gap: int = 2

    @classmethod
    def from_dict(cls, raw: dict[str, Any], hard_artist_gap: int = 2) -> "MoodDiversityPolicy":
        return cls(
            window_size=max(1, int(raw["window_size"])),
            relevance_weight=float(raw["relevance_weight"]),
            coherence_weight=float(raw["coherence_weight"]),
            diversity_weight=float(raw["diversity_weight"]),
            max_tempo_jump_bpm=max(10.0, float(raw["max_tempo_jump_bpm"])),
            same_genre_window_penalty=max(0.0, float(raw["same_genre_window_penalty"])),
            default_slate_size=max(1, int(raw["default_slate_size"])),
            hard_artist_gap=max(0, int(hard_artist_gap)),
        )


@dataclass(frozen=True)
class SlateCandidateEnvelope:
    """Unified candidate track envelope carrying upstream signals from M1..M4."""

    track_id: str
    title: str
    artist_id: str
    genre: str
    mood: str
    is_indie: bool
    indie_tier: str
    tempo_bpm: float
    energy: float
    valence: float
    calibrated_affinity: float
    debiased_preference: float
    recency_boost: float
    spacing_penalty: float
    spacing_rule: str
    is_new_release: bool

    @property
    def base_relevance(self) -> float:
        raw = (
            0.46 * self.calibrated_affinity
            + 0.34 * self.debiased_preference
            + self.recency_boost
            - self.spacing_penalty
        )
        return max(0.0, min(1.5, raw))


@dataclass(frozen=True)
class SafeMetric:
    """Empty-positive safe ranking metric payload avoiding ZeroDivisionError and NaN."""

    name: str
    value: float | None
    status: str
    evaluable: bool
    numerator: float
    denominator: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": None if self.value is None else round(self.value, 6),
            "status": self.status,
            "evaluable": self.evaluable,
            "numerator": round(self.numerator, 6),
            "denominator": round(self.denominator, 6),
        }


@dataclass(frozen=True)
class SolvedPlaylistItem:
    """Single positioned track in the final reranked playlist."""

    position: int
    track_id: str
    title: str
    artist_id: str
    genre: str
    mood: str
    is_indie: bool
    indie_tier: str
    is_new_release: bool
    base_relevance: float
    coherence_score: float
    diversity_score: float
    final_score: float
    spacing_rule: str
    quota_filled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "track_id": self.track_id,
            "title": self.title,
            "artist_id": self.artist_id,
            "genre": self.genre,
            "mood": self.mood,
            "is_indie": self.is_indie,
            "indie_tier": self.indie_tier,
            "is_new_release": self.is_new_release,
            "base_relevance": round(self.base_relevance, 6),
            "coherence_score": round(self.coherence_score, 6),
            "diversity_score": round(self.diversity_score, 6),
            "final_score": round(self.final_score, 6),
            "spacing_rule": self.spacing_rule,
            "quota_filled": self.quota_filled,
        }


@dataclass(frozen=True)
class SlateEvaluationSummary:
    """Safe offline/online ranking quality and diversity metrics for a solved slate."""

    ndcg_at_k: SafeMetric
    recall_at_k: SafeMetric
    map_at_k: SafeMetric
    intra_list_diversity: SafeMetric
    mean_transition_coherence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ndcg_at_k": self.ndcg_at_k.to_dict(),
            "recall_at_k": self.recall_at_k.to_dict(),
            "map_at_k": self.map_at_k.to_dict(),
            "intra_list_diversity": self.intra_list_diversity.to_dict(),
            "mean_transition_coherence": round(self.mean_transition_coherence, 6),
        }


@dataclass(frozen=True)
class SolvedPlaylistSlate:
    """Final reranked playback queue with quota fulfillment and safe metric diagnostics."""

    request_id: str
    listener_id: str
    target_mood: str
    items: tuple[SolvedPlaylistItem, ...] = field(default_factory=tuple)
    filtered_out_reasons: dict[str, str] = field(default_factory=dict)
    indie_slots_reserved: dict[str, int] = field(default_factory=dict)
    indie_slots_fulfilled: dict[str, int] = field(default_factory=dict)
    artist_min_gap_satisfied: bool = True
    evaluation: SlateEvaluationSummary | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "listener_id": self.listener_id,
            "target_mood": self.target_mood,
            "slate_length": len(self.items),
            "indie_count": sum(1 for item in self.items if item.is_indie),
            "artist_min_gap_satisfied": self.artist_min_gap_satisfied,
            "indie_slots_reserved": dict(self.indie_slots_reserved),
            "indie_slots_fulfilled": dict(self.indie_slots_fulfilled),
            "filtered_out_reasons": dict(self.filtered_out_reasons),
            "evaluation": self.evaluation.to_dict() if self.evaluation else None,
            "items": [item.to_dict() for item in self.items],
        }
