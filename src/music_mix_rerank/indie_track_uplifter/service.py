"""SQLite WAL-backed service for indie quota allocation, decrement, and conservation audit."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from music_mix_rerank.core.playlist_db import PlaylistDatabase, utc_now_iso
from music_mix_rerank.indie_track_uplifter.contracts import (
    IndieQuotaPolicy,
    IndieTierBudget,
    QuotaConservationStatus,
    QuotaReservation,
)
from music_mix_rerank.indie_track_uplifter.quota_allocator import (
    build_quota_reservation,
    compute_target_indie_slots,
)
from music_mix_rerank.release_recency_curve.contracts import RecencyBatchReport


class IndieQuotaService:
    """Manages persistent indie quota budgets in SQLite WAL with exact Hamilton allocation."""

    def __init__(self, db: PlaylistDatabase, policy: IndieQuotaPolicy) -> None:
        self.db = db
        self.policy = policy

    @classmethod
    def from_policy_dict(
        cls,
        db: PlaylistDatabase,
        policy_config: Mapping[str, Any],
    ) -> "IndieQuotaService":
        section = policy_config.get("indie_uplifter", policy_config)
        return cls(db=db, policy=IndieQuotaPolicy.from_dict(dict(section)))

    def seed_schedule(self, schedule_payload: Mapping[str, Any], overwrite: bool = False) -> int:
        """Initialize or refresh indie quota tier budgets in SQLite WAL."""
        schedule_id = str(schedule_payload["schedule_id"])
        budget_version = int(schedule_payload.get("budget_version", 1))
        tiers = schedule_payload.get("tiers", [])
        now_iso = utc_now_iso()
        written = 0

        with self.db.transaction() as conn:
            for item in tiers:
                tier_id = str(item["tier_id"])
                weight = float(item["weight"])
                initial_budget = max(0, int(item["initial_budget"]))
                existing = conn.execute(
                    "SELECT 1 FROM indie_quota_budgets WHERE schedule_id = ? AND tier_id = ?",
                    (schedule_id, tier_id),
                ).fetchone()
                if existing is not None and not overwrite:
                    continue
                conn.execute(
                    """
                    INSERT INTO indie_quota_budgets (
                        schedule_id, tier_id, weight, initial_budget,
                        consumed_budget, remaining_budget, budget_version, updated_at
                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                    ON CONFLICT(schedule_id, tier_id) DO UPDATE SET
                        weight = excluded.weight,
                        initial_budget = excluded.initial_budget,
                        consumed_budget = 0,
                        remaining_budget = excluded.remaining_budget,
                        budget_version = excluded.budget_version,
                        updated_at = excluded.updated_at
                    """,
                    (schedule_id, tier_id, weight, initial_budget, initial_budget, budget_version, now_iso),
                )
                written += 1
        return written

    def load_budgets(self, schedule_id: str) -> list[IndieTierBudget]:
        """Load current persisted tier budgets for a schedule."""
        conn = self.db.connect()
        try:
            rows = conn.execute(
                """
                SELECT schedule_id, tier_id, weight, initial_budget,
                       consumed_budget, remaining_budget, budget_version
                FROM indie_quota_budgets
                WHERE schedule_id = ?
                ORDER BY tier_id ASC
                """,
                (schedule_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            IndieTierBudget(
                schedule_id=str(row["schedule_id"]),
                tier_id=str(row["tier_id"]),
                weight=float(row["weight"]),
                initial_budget=int(row["initial_budget"]),
                consumed_budget=int(row["consumed_budget"]),
                remaining_budget=int(row["remaining_budget"]),
                budget_version=int(row["budget_version"]),
            )
            for row in rows
        ]

    def reserve_for_slate(
        self,
        schedule_id: str,
        slate_size: int,
        recency_report: RecencyBatchReport | None = None,
        candidate_tiers: Sequence[tuple[str, str, bool]] | None = None,
        override_total_slots: int | None = None,
    ) -> QuotaReservation:
        """Compute Largest-Remainder quota reservation restricted to active playable indie candidates."""
        budgets = self.load_budgets(schedule_id)
        requested = (
            max(0, int(override_total_slots))
            if override_total_slots is not None
            else compute_target_indie_slots(
                slate_size=slate_size,
                default_ratio=self.policy.default_indie_ratio,
                min_guaranteed=self.policy.min_guaranteed_slots,
            )
        )

        available_by_tier: dict[str, int] | None = None
        if candidate_tiers is not None:
            playable_set = set(recency_report.playable_ids) if recency_report is not None else None
            available_by_tier = {}
            for track_id, tier_id, is_indie in candidate_tiers:
                if not is_indie:
                    continue
                if playable_set is not None and track_id not in playable_set:
                    continue
                available_by_tier[tier_id] = available_by_tier.get(tier_id, 0) + 1

        return build_quota_reservation(
            schedule_id=schedule_id,
            budgets=budgets,
            requested_total_slots=requested,
            available_counts_by_tier=available_by_tier,
        )

    def commit_consumption(
        self,
        schedule_id: str,
        slate_id: str,
        allocated_by_tier: Mapping[str, int],
        consumed_by_tier: Mapping[str, int],
    ) -> QuotaConservationStatus:
        """Atomically decrement remaining indie quota in SQLite WAL and log ledger rows."""
        now_iso = utc_now_iso()
        with self.db.transaction() as conn:
            tiers_seen = sorted(set(allocated_by_tier.keys()) | set(consumed_by_tier.keys()))
            for tier_id in tiers_seen:
                consumed = max(0, int(consumed_by_tier.get(tier_id, 0)))
                allocated = max(0, int(allocated_by_tier.get(tier_id, 0)))
                row = conn.execute(
                    """
                    SELECT initial_budget, consumed_budget, remaining_budget, budget_version
                    FROM indie_quota_budgets
                    WHERE schedule_id = ? AND tier_id = ?
                    """,
                    (schedule_id, tier_id),
                ).fetchone()
                if row is None:
                    continue
                remaining = int(row["remaining_budget"])
                if consumed > remaining:
                    raise ValueError(
                        f"Indie quota overdraft for tier {tier_id}: requested {consumed} > remaining {remaining}"
                    )
                new_consumed = int(row["consumed_budget"]) + consumed
                new_remaining = remaining - consumed
                new_version = int(row["budget_version"]) + 1
                conn.execute(
                    """
                    UPDATE indie_quota_budgets
                    SET consumed_budget = ?, remaining_budget = ?, budget_version = ?, updated_at = ?
                    WHERE schedule_id = ? AND tier_id = ?
                    """,
                    (new_consumed, new_remaining, new_version, now_iso, schedule_id, tier_id),
                )
                conn.execute(
                    """
                    INSERT INTO indie_quota_ledger (
                        schedule_id, slate_id, tier_id, allocated_slots,
                        consumed_slots, budget_version, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (schedule_id, slate_id, tier_id, allocated, consumed, new_version, now_iso),
                )
        return self.audit_conservation(schedule_id)

    def audit_conservation(self, schedule_id: str) -> QuotaConservationStatus:
        """Verify exact conservation initial == consumed + remaining and ledger agreement."""
        budgets = self.load_budgets(schedule_id)
        conn = self.db.connect()
        try:
            ledger_row = conn.execute(
                "SELECT COALESCE(SUM(consumed_slots), 0) AS ledger_sum FROM indie_quota_ledger WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            ledger_sum = int(ledger_row["ledger_sum"]) if ledger_row else 0
        finally:
            conn.close()

        total_initial = sum(b.initial_budget for b in budgets)
        total_consumed = sum(b.consumed_budget for b in budgets)
        total_remaining = sum(b.remaining_budget for b in budgets)
        tier_ok = all(
            (b.initial_budget == b.consumed_budget + b.remaining_budget) and b.remaining_budget >= 0
            for b in budgets
        )
        conserved = tier_ok and (total_initial == total_consumed + total_remaining) and (total_consumed == ledger_sum)
        version = max((b.budget_version for b in budgets), default=0)

        return QuotaConservationStatus(
            schedule_id=schedule_id,
            budget_version=version,
            total_initial=total_initial,
            total_consumed=total_consumed,
            total_remaining=total_remaining,
            ledger_consumed_sum=ledger_sum,
            conserved=conserved,
            tiers=tuple(budgets),
        )
