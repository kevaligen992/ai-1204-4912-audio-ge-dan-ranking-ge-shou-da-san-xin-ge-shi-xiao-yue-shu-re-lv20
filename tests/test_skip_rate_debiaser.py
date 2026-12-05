"""Unit tests for M2 skip_rate_debiaser covering  IPS debiasing and 300x channel calibration."""

from __future__ import annotations

import unittest

from music_mix_rerank.core.playlist_db import load_mix_policy
from music_mix_rerank.skip_rate_debiaser import (
    SkipDebiasPolicy,
    SkipRateDebiasService,
    TrackExposureFeedback,
)
from music_mix_rerank.skip_rate_debiaser.ips_calibrator import (
    clipped_ips_weight,
    empirical_quantile_rank,
    position_propensity,
)


class TestSkipRateDebiaser(unittest.TestCase):
    def setUp(self) -> None:
        self.policy_dict = load_mix_policy()
        self.service = SkipRateDebiasService.from_policy_dict(self.policy_dict)
        self.policy = self.service.policy

    def test_position_propensity_monotone_and_clipped(self) -> None:
        """Examination propensity decreases with rank and respects floor & max IPS weight."""
        p1 = position_propensity(1, self.policy)
        p4 = position_propensity(4, self.policy)
        p500 = position_propensity(500, self.policy)
        self.assertAlmostEqual(p1, 1.0, places=6)
        self.assertGreater(p1, p4)
        self.assertEqual(p500, self.policy.propensity_floor)
        self.assertLessEqual(clipped_ips_weight(p500, self.policy), self.policy.max_ips_weight)

    def test_ips_compensates_deeper_display_position(self) -> None:
        """Given equal skip rate and raw engagement, deeper historical position receives higher debiased completion."""
        records = [
            TrackExposureFeedback("trk_top", "mobile_feed", 1, 0.15, 0.80),
            TrackExposureFeedback("trk_deep", "mobile_feed", 8, 0.15, 0.80),
        ]
        report = self.service.debias_batch(records)
        sig_map = report.signal_map()
        self.assertGreater(sig_map["trk_deep"].ips_weight, sig_map["trk_top"].ips_weight)
        self.assertGreater(sig_map["trk_deep"].debiased_completion, sig_map["trk_top"].debiased_completion)

    def test_heterogeneous_300x_channel_scale_jump_neutralized(self) -> None:
        """A 300x raw engagement scale jump across channels produces identical calibrated quantiles."""
        records = [
            TrackExposureFeedback("a1", "mobile_base", 1, 0.15, 0.40),
            TrackExposureFeedback("a2", "mobile_base", 3, 0.20, 0.70),
            TrackExposureFeedback("a3", "mobile_base", 6, 0.25, 0.95),
            TrackExposureFeedback("b1", "partner_300x", 1, 0.15, 120.0),
            TrackExposureFeedback("b2", "partner_300x", 3, 0.20, 210.0),
            TrackExposureFeedback("b3", "partner_300x", 6, 0.25, 285.0),
        ]
        diag = self.service.verify_scale_jump_invariance(records, "mobile_base", "partner_300x")
        self.assertTrue(diag["scale_jump_neutralized"])
        self.assertEqual(diag["compared_pairs"], 3)
        self.assertLessEqual(diag["max_quantile_diff"], 1e-12)

        report = self.service.debias_batch(records)
        smap = report.signal_map()
        for a_id, b_id in (("a1", "b1"), ("a2", "b2"), ("a3", "b3")):
            self.assertAlmostEqual(
                smap[a_id].calibrated_preference,
                smap[b_id].calibrated_preference,
                places=10,
            )

    def test_tie_safe_empirical_quantile_and_constant_channel(self) -> None:
        """Constant or tied channel values map cleanly to mid-rank quantiles without division by zero."""
        self.assertEqual(empirical_quantile_rank(5.0, [5.0, 5.0, 5.0]), 0.5)
        self.assertEqual(empirical_quantile_rank(10.0, [1.0, 10.0, 10.0, 20.0]), 0.5)
        self.assertEqual(empirical_quantile_rank(1.0, [1.0]), 0.5)

    def test_non_finite_skip_and_empty_batch_handling(self) -> None:
        """Empty batches and NaN skip rates are handled safely without crashes."""
        empty_report = self.service.debias_batch([])
        self.assertEqual(len(empty_report.signals), 0)
        nan_rec = TrackExposureFeedback("trk_nan", "mobile_feed", 2, float("nan"), 0.5)
        report = self.service.debias_batch([nan_rec])
        sig = report.signal_map()["trk_nan"]
        self.assertGreaterEqual(sig.calibrated_preference, 0.0)
        self.assertLessEqual(sig.calibrated_preference, 1.0)

    def test_invalid_policy_bounds_rejected(self) -> None:
        """Invalid propensity floor or blend_alpha triggers ValueError."""
        bad = dict(self.policy_dict["skip_debiaser"])
        bad["propensity_floor"] = 0.0
        with self.assertRaises(ValueError):
            SkipDebiasPolicy.from_dict(bad)


if __name__ == "__main__":
    unittest.main()
