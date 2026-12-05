"""Unit tests for M6 indie_track_uplifter covering  Largest-Remainder conservation and WAL decrement."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_mix_rerank.core.playlist_db import PlaylistDatabase, load_mix_policy
from music_mix_rerank.indie_track_uplifter import IndieQuotaService
from music_mix_rerank.indie_track_uplifter.quota_allocator import allocate_largest_remainder


class TestIndieTrackUplifter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_quota_")
        self.db = PlaylistDatabase(Path(self.tmp.name) / "quota.sqlite3")
        self.policy_dict = load_mix_policy()
        self.service = IndieQuotaService.from_policy_dict(self.db, self.policy_dict)
        self.schedule = {
            "schedule_id": "indie_test_wk1",
            "budget_version": 1,
            "tiers": [
                {"tier_id": "debut_indie", "weight": 0.41, "initial_budget": 12},
                {"tier_id": "rising_indie", "weight": 0.36, "initial_budget": 11},
                {"tier_id": "regional_indie", "weight": 0.23, "initial_budget": 7},
            ],
        }
        self.service.seed_schedule(self.schedule, overwrite=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_largest_remainder_exact_sum_conservation(self) -> None:
        """Decimal Hamilton Largest-Remainder preserves exact integer sum across prime totals."""
        weights = {"debut_indie": 0.41, "rising_indie": 0.36, "regional_indie": 0.23}
        for total in (1, 3, 5, 7, 10, 17, 29):
            alloc, _ = allocate_largest_remainder(total_slots=total, weights_by_tier=weights)
            self.assertEqual(sum(alloc.values()), total)
        # For total=10: exact quotas 4.1, 3.6, 2.3 -> floors 4,3,2 (sum 9), largest remainder 0.6 -> rising_indie gets +1
        alloc_10, _ = allocate_largest_remainder(10, weights)
        self.assertEqual(alloc_10, {"debut_indie": 4, "rising_indie": 4, "regional_indie": 2})

    def test_capped_tier_redistribution_preserves_conservation(self) -> None:
        """When one tier hits its supply/budget cap, leftover slots redistribute conserving total."""
        weights = {"debut_indie": 0.60, "rising_indie": 0.25, "regional_indie": 0.15}
        caps = {"debut_indie": 2, "rising_indie": 5, "regional_indie": 5}
        alloc, _ = allocate_largest_remainder(total_slots=8, weights_by_tier=weights, caps_by_tier=caps)
        self.assertEqual(sum(alloc.values()), 8)
        self.assertEqual(alloc["debut_indie"], 2)
        self.assertLessEqual(alloc["rising_indie"], 5)
        self.assertLessEqual(alloc["regional_indie"], 5)

    def test_deterministic_tie_breaking_on_equal_remainders(self) -> None:
        """Equal weights and equal remainders break ties deterministically by tier_id."""
        weights = {"tier_c": 1.0, "tier_a": 1.0, "tier_b": 1.0}
        alloc_1, _ = allocate_largest_remainder(5, weights)
        alloc_2, _ = allocate_largest_remainder(5, {"tier_b": 1.0, "tier_c": 1.0, "tier_a": 1.0})
        self.assertEqual(alloc_1, alloc_2)
        self.assertEqual(alloc_1, {"tier_a": 2, "tier_b": 2, "tier_c": 1})

    def test_wal_quota_decrement_and_conservation_audit(self) -> None:
        """Committing consumption decrements WAL remaining_budget and maintains initial == consumed + remaining."""
        reservation = self.service.reserve_for_slate("indie_test_wk1", slate_size=8, override_total_slots=5)
        self.assertTrue(reservation.conservation_exact)
        self.assertEqual(reservation.allocated_total_slots, 5)

        status = self.service.commit_consumption(
            schedule_id="indie_test_wk1",
            slate_id="slate_001",
            allocated_by_tier=reservation.slots_by_tier,
            consumed_by_tier=reservation.slots_by_tier,
        )
        self.assertTrue(status.conserved)
        self.assertEqual(status.total_initial, 30)
        self.assertEqual(status.total_consumed, 5)
        self.assertEqual(status.total_remaining, 25)
        self.assertEqual(status.ledger_consumed_sum, 5)
        self.assertEqual(status.budget_version, 2)

    def test_quota_overdraft_raises_and_rolls_back(self) -> None:
        """Attempting to consume more than remaining_budget raises ValueError without corrupting WAL."""
        with self.assertRaises(ValueError):
            self.service.commit_consumption(
                schedule_id="indie_test_wk1",
                slate_id="slate_bad",
                allocated_by_tier={"regional_indie": 9},
                consumed_by_tier={"regional_indie": 9},
            )
        audit = self.service.audit_conservation("indie_test_wk1")
        self.assertTrue(audit.conserved)
        self.assertEqual(audit.total_consumed, 0)
        self.assertEqual(audit.total_remaining, 30)

    def test_zero_supply_returns_zero_reservation(self) -> None:
        """When zero playable indie candidates exist, reservation allocates 0 slots cleanly."""
        res = self.service.reserve_for_slate(
            schedule_id="indie_test_wk1",
            slate_size=8,
            candidate_tiers=[("trk_cat", "catalog", False)],
        )
        self.assertEqual(res.allocated_total_slots, 0)
        self.assertTrue(res.conservation_exact)


if __name__ == "__main__":
    unittest.main()
