"""Data contracts for artist exposure history and explicit priority rule arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ArtistSpacingPolicy:
    """Spacing thresholds and explicit rule precedence table."""

    hard_min_gap: int
    soft_window_slots: int
    soft_penalty_base: float
    soft_penalty_decay: float
    rule_priorities: dict[str, int]
    policy_version: str = "spacing-v1"

    @classmethod
    def from_dict(cls, raw: dict[str, Any], policy_version: str = "spacing-v1") -> "ArtistSpacingPolicy":
        hard_gap = max(0, int(raw["hard_min_gap"]))
        soft_window = max(hard_gap, int(raw["soft_window_slots"]))
        priorities = {str(k): int(v) for k, v in raw["rule_priorities"].items()}
        required_rules = (
            "BLOCKED_ARTIST",
            "HARD_ADJACENCY_GUARD",
            "FEATURED_PROTECT",
            "SOFT_SPACING_PENALTY",
            "PASS_CLEAN",
        )
        for rule in required_rules:
            if rule not in priorities:
                raise ValueError(f"Missing explicit rule priority for {rule}")
        return cls(
            hard_min_gap=hard_gap,
            soft_window_slots=soft_window,
            soft_penalty_base=max(0.0, float(raw["soft_penalty_base"])),
            soft_penalty_decay=max(0.0, min(1.0, float(raw["soft_penalty_decay"]))),
            rule_priorities=priorities,
            policy_version=str(raw.get("policy_version", policy_version)),
        )


@dataclass(frozen=True)
class ArtistExposureRecord:
    """Historical track play entry persisted in SQLite WAL."""

    listener_id: str
    artist_id: str
    track_id: str
    slot_seq: int
    played_at: str
    slate_id: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ArtistExposureRecord":
        return cls(
            listener_id=str(raw["listener_id"]),
            artist_id=str(raw["artist_id"]),
            track_id=str(raw["track_id"]),
            slot_seq=int(raw["slot_seq"]),
            played_at=str(raw["played_at"]),
            slate_id=str(raw.get("slate_id", "")),
        )


@dataclass(frozen=True)
class SpacingCandidateInput:
    """Candidate track metadata entering artist spacing arbitration."""

    track_id: str
    artist_id: str
    featured_pick: bool = False


@dataclass(frozen=True)
class RuleTrigger:
    """Single rule match carrying explicit numeric priority and proposed action."""

    rule_code: str
    priority: int
    allow: bool
    penalty: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_code": self.rule_code,
            "priority": self.priority,
            "allow": self.allow,
            "penalty": round(self.penalty, 6),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SpacingDecision:
    """Deterministic arbitration verdict for one candidate track."""

    track_id: str
    artist_id: str
    allowed: bool
    winning_rule: str
    winning_priority: int
    spacing_penalty: float
    slots_since_last_play: int | None
    triggered_rules: tuple[RuleTrigger, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "artist_id": self.artist_id,
            "allowed": self.allowed,
            "winning_rule": self.winning_rule,
            "winning_priority": self.winning_priority,
            "spacing_penalty": round(self.spacing_penalty, 6),
            "slots_since_last_play": self.slots_since_last_play,
            "triggered_rules": [item.to_dict() for item in self.triggered_rules],
        }


@dataclass(frozen=True)
class SpacingBatchReport:
    """Batch artist spacing arbitration output for a listener session."""

    listener_id: str
    policy_version: str
    latest_slot_seq: int
    decisions: tuple[SpacingDecision, ...] = field(default_factory=tuple)
    allowed_ids: tuple[str, ...] = field(default_factory=tuple)
    blocked_or_deferred_ids: tuple[str, ...] = field(default_factory=tuple)

    def decision_map(self) -> dict[str, SpacingDecision]:
        return {dec.track_id: dec for dec in self.decisions}

    def to_dict(self) -> dict[str, Any]:
        return {
            "listener_id": self.listener_id,
            "policy_version": self.policy_version,
            "latest_slot_seq": self.latest_slot_seq,
            "allowed_count": len(self.allowed_ids),
            "blocked_or_deferred_count": len(self.blocked_or_deferred_ids),
            "allowed_ids": list(self.allowed_ids),
            "blocked_or_deferred_ids": list(self.blocked_or_deferred_ids),
            "decisions": [item.to_dict() for item in self.decisions],
        }
