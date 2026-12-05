"""Data contracts for Largest-Remainder indie track quota allocation and budget conservation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class IndieQuotaPolicy:
    """Target ratios and bounds for guaranteed indie track slots per playlist."""

    default_indie_ratio: float
    min_guaranteed_slots: int
    max_tier_share: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "IndieQuotaPolicy":
        ratio = max(0.0, min(1.0, float(raw["default_indie_ratio"])))
        return cls(
            default_indie_ratio=ratio,
            min_guaranteed_slots=max(0, int(raw["min_guaranteed_slots"])),
            max_tier_share=max(0.1, min(1.0, float(raw.get("max_tier_share", 1.0)))),
        )


@dataclass(frozen=True)
class IndieTierBudget:
    """Persistent budget state for one indie artist tier."""

    schedule_id: str
    tier_id: str
    weight: float
    initial_budget: int
    consumed_budget: int
    remaining_budget: int
    budget_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "tier_id": self.tier_id,
            "weight": round(self.weight, 6),
            "initial_budget": self.initial_budget,
            "consumed_budget": self.consumed_budget,
            "remaining_budget": self.remaining_budget,
            "budget_version": self.budget_version,
        }


@dataclass(frozen=True)
class QuotaReservation:
    """Exact integer slot reservation across indie tiers for a playlist slate."""

    schedule_id: str
    budget_version: int
    requested_total_slots: int
    allocated_total_slots: int
    slots_by_tier: dict[str, int] = field(default_factory=dict)
    remainders_by_tier: dict[str, str] = field(default_factory=dict)
    conservation_exact: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "budget_version": self.budget_version,
            "requested_total_slots": self.requested_total_slots,
            "allocated_total_slots": self.allocated_total_slots,
            "slots_by_tier": dict(self.slots_by_tier),
            "remainders_by_tier": dict(self.remainders_by_tier),
            "conservation_exact": self.conservation_exact,
        }


@dataclass(frozen=True)
class QuotaConservationStatus:
    """Ledger conservation audit verifying initial == consumed + remaining across all tiers."""

    schedule_id: str
    budget_version: int
    total_initial: int
    total_consumed: int
    total_remaining: int
    ledger_consumed_sum: int
    conserved: bool
    tiers: tuple[IndieTierBudget, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "budget_version": self.budget_version,
            "total_initial": self.total_initial,
            "total_consumed": self.total_consumed,
            "total_remaining": self.total_remaining,
            "ledger_consumed_sum": self.ledger_consumed_sum,
            "conserved": self.conserved,
            "tiers": [tier.to_dict() for tier in self.tiers],
        }
