"""Data contracts for release recency decay and half-open copyright playability."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RecencyPolicy:
    """Half-life decay curve parameters and catalog freshness bounds."""

    half_life_days: float
    fresh_boost_cap: float
    catalog_floor: float
    new_release_horizon_days: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RecencyPolicy":
        half_life = float(raw["half_life_days"])
        if half_life <= 0.0:
            raise ValueError("half_life_days must be strictly positive")
        return cls(
            half_life_days=half_life,
            fresh_boost_cap=max(0.0, float(raw["fresh_boost_cap"])),
            catalog_floor=max(0.0, min(1.0, float(raw["catalog_floor"]))),
            new_release_horizon_days=max(1.0, float(raw["new_release_horizon_days"])),
        )


@dataclass(frozen=True)
class TrackReleaseWindow:
    """Release timestamp and half-open copyright license interval [valid_from, valid_until)."""

    track_id: str
    artist_id: str
    release_ts: str
    valid_from: str
    valid_until: str
    catalog_version: str = "cat-default"

    @classmethod
    def from_dict(cls, raw: dict[str, Any], catalog_version: str = "cat-default") -> "TrackReleaseWindow":
        return cls(
            track_id=str(raw["track_id"]),
            artist_id=str(raw["artist_id"]),
            release_ts=str(raw["release_ts"]),
            valid_from=str(raw["valid_from"]),
            valid_until=str(raw["valid_until"]),
            catalog_version=str(raw.get("catalog_version", catalog_version)),
        )


@dataclass(frozen=True)
class RecencyTrackResult:
    """Playability verdict and freshness boost for one track at query_ts."""

    track_id: str
    is_playable: bool
    is_new_release: bool
    age_days: float
    decay_factor: float
    recency_boost: float
    status_reason: str
    catalog_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "is_playable": self.is_playable,
            "is_new_release": self.is_new_release,
            "age_days": round(self.age_days, 4),
            "decay_factor": round(self.decay_factor, 6),
            "recency_boost": round(self.recency_boost, 6),
            "status_reason": self.status_reason,
            "catalog_version": self.catalog_version,
        }


@dataclass(frozen=True)
class RecencyBatchReport:
    """Aggregated release playability evaluation for a candidate track set."""

    query_ts: str
    catalog_version: str
    results: tuple[RecencyTrackResult, ...] = field(default_factory=tuple)
    playable_ids: tuple[str, ...] = field(default_factory=tuple)
    ineligible_ids: tuple[str, ...] = field(default_factory=tuple)
    new_release_ids: tuple[str, ...] = field(default_factory=tuple)

    def result_map(self) -> dict[str, RecencyTrackResult]:
        return {item.track_id: item for item in self.results}

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_ts": self.query_ts,
            "catalog_version": self.catalog_version,
            "playable_count": len(self.playable_ids),
            "ineligible_count": len(self.ineligible_ids),
            "new_release_count": len(self.new_release_ids),
            "playable_ids": list(self.playable_ids),
            "ineligible_ids": list(self.ineligible_ids),
            "new_release_ids": list(self.new_release_ids),
            "results": [item.to_dict() for item in self.results],
        }
