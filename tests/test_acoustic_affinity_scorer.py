"""Unit tests for M1 acoustic_affinity_scorer covering , , and ."""

from __future__ import annotations

import math
import unittest

from music_mix_rerank.acoustic_affinity_scorer import (
    AcousticAffinityPolicy,
    AcousticAffinityService,
    TrackAcousticInput,
)
from music_mix_rerank.acoustic_affinity_scorer.affinity_engine import (
    stable_logsumexp,
    stable_temperature_softmax,
)
from music_mix_rerank.core.playlist_db import load_mix_policy


class TestAcousticAffinityScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.policy_dict = load_mix_policy()
        self.service = AcousticAffinityService.from_policy_dict(self.policy_dict)
        self.profile = dict(self.policy_dict["acoustic_affinity"]["corpus_mean"])

    def _valid_track(
        self,
        track_id: str = "trk_ok",
        head_logits: tuple[float, ...] = (2.2, 1.8, 1.1),
        features: dict[str, float] | None = None,
    ) -> TrackAcousticInput:
        base = dict(self.profile)
        if features:
            base.update(features)
        return TrackAcousticInput(track_id=track_id, acoustic_features=base, head_logits=head_logits)

    def test_logsumexp_extreme_logits_stability(self) -> None:
        """LogSumExp and softmax remain finite on extreme +/-420 and +900 logits."""
        lse_pos = stable_logsumexp([420.0, 419.5, -420.0])
        self.assertTrue(math.isfinite(lse_pos))
        self.assertGreater(lse_pos, 420.0)

        probs = stable_temperature_softmax([900.0, 898.65, -750.0], temperature=1.35)
        self.assertEqual(len(probs), 3)
        self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=11)

        extreme_track = self._valid_track("trk_extreme", head_logits=(420.0, 419.2, -420.0))
        report = self.service.score_batch([extreme_track], self.profile)
        self.assertIn("trk_extreme", report.accepted_ids)
        rec = report.score_map()["trk_extreme"]
        self.assertTrue(math.isfinite(rec.calibrated_affinity))
        self.assertGreaterEqual(rec.calibrated_affinity, 0.0)
        self.assertLessEqual(rec.calibrated_affinity, 1.0)

    def test_temperature_calibration_sharpness(self) -> None:
        """Higher temperature softens confidence peaks while preserving probability simplex."""
        logits = (3.5, 1.0, 0.2)
        sharp = stable_temperature_softmax(logits, temperature=0.8)
        smooth = stable_temperature_softmax(logits, temperature=2.2)
        self.assertGreater(sharp[0], smooth[0])
        self.assertAlmostEqual(sum(sharp), 1.0, places=11)
        self.assertAlmostEqual(sum(smooth), 1.0, places=11)

    def test_ood_noise_track_rejection(self) -> None:
        """Out-of-distribution acoustic noise track is rejected with zero affinity."""
        normal = self._valid_track("trk_music")
        ood_noise = TrackAcousticInput(
            track_id="trk_static_ood",
            acoustic_features={
                "tempo_bpm": 360.0,
                "energy": 2.9,
                "valence": -1.7,
                "acousticness": 3.5,
                "loudness_db": 26.0,
                "danceability": -1.4,
            },
            head_logits=(6.5, 6.1, 5.9),
        )
        report = self.service.score_batch([normal, ood_noise], self.profile)
        self.assertIn("trk_music", report.accepted_ids)
        self.assertIn("trk_static_ood", report.rejected_ood_ids)
        ood_rec = report.score_map()["trk_static_ood"]
        self.assertTrue(ood_rec.is_ood)
        self.assertEqual(ood_rec.calibrated_affinity, 0.0)
        self.assertEqual(ood_rec.rejection_reason, "acoustic_ood_distance_exceeded")

    def test_non_finite_feature_and_logit_guard(self) -> None:
        """NaN or Inf acoustic features and logits are quarantined as OOD instead of raising."""
        bad_feat = self._valid_track("trk_nan_feat", features={"tempo_bpm": float("nan")})
        bad_logit = self._valid_track("trk_inf_logit", head_logits=(1.0, float("inf"), 0.5))
        report = self.service.score_batch([bad_feat, bad_logit], self.profile)
        self.assertEqual(len(report.accepted_ids), 0)
        self.assertEqual(set(report.rejected_ood_ids), {"trk_nan_feat", "trk_inf_logit"})
        self.assertEqual(report.score_map()["trk_nan_feat"].rejection_reason, "missing_or_non_finite_features")
        self.assertEqual(report.score_map()["trk_inf_logit"].rejection_reason, "non_finite_logits")

    def test_batch_invariance_single_vs_padded(self) -> None:
        """Track affinity score is bit-identical between batch=1 and padded batch=6."""
        target = self._valid_track("trk_probe", head_logits=(2.8, 1.9, 1.2))
        diag = self.service.check_batch_invariance(target, self.profile, padded_batch_size=6)
        self.assertTrue(diag["is_invariant"])
        self.assertEqual(diag["padding_skipped"], 5)
        self.assertLessEqual(diag["max_abs_diff"], 1e-12)

    def test_batch_invariance_with_diverse_real_peers(self) -> None:
        """Adding unrelated real tracks to the same mini-batch does not perturb target score."""
        target = self._valid_track("trk_anchor", head_logits=(2.1, 2.0, 1.3))
        solo = self.service.score_batch([target], self.profile).score_map()["trk_anchor"]

        peers = [
            target,
            self._valid_track("trk_peer_1", head_logits=(50.0, -30.0, 10.0), features={"tempo_bpm": 145.0}),
            self._valid_track("trk_peer_2", head_logits=(-12.0, 4.0, 3.0), features={"tempo_bpm": 82.0}),
            self._valid_track("trk_peer_3", head_logits=(0.1, 0.2, 0.3), features={"energy": 0.92}),
        ]
        batched = self.service.score_batch(peers, self.profile).score_map()["trk_anchor"]
        self.assertAlmostEqual(solo.calibrated_affinity, batched.calibrated_affinity, places=12)
        self.assertAlmostEqual(solo.ood_distance, batched.ood_distance, places=12)

    def test_invalid_policy_temperature_rejected(self) -> None:
        """Policy contract rejects non-positive temperature."""
        bad_cfg = dict(self.policy_dict["acoustic_affinity"])
        bad_cfg["temperature"] = 0.0
        with self.assertRaises(ValueError):
            AcousticAffinityPolicy.from_dict(bad_cfg)


if __name__ == "__main__":
    unittest.main()
