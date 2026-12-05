"""Unit tests for M5 mood_diversity_solver covering sliding-window coherence and  empty-positive metrics."""

from __future__ import annotations

import math
import unittest

from music_mix_rerank.core.playlist_db import load_mix_policy
from music_mix_rerank.mood_diversity_solver import (
    MoodDiversitySolverService,
    SlateCandidateEnvelope,
)
from music_mix_rerank.mood_diversity_solver.slate_optimizer import (
    aggregate_safe_cohort_metrics,
    optimize_playlist_sequence,
    safe_map_at_k,
    safe_ndcg_at_k,
    safe_recall_at_k,
    verify_slate_artist_gap,
)


class TestMoodDiversitySolver(unittest.TestCase):
    def setUp(self) -> None:
        self.policy_dict = load_mix_policy()
        self.service = MoodDiversitySolverService.from_policy_dict(self.policy_dict)
        self.policy = self.service.policy

    def _envelope(
        self,
        track_id: str,
        artist_id: str,
        genre: str,
        mood: str,
        tempo_bpm: float,
        affinity: float = 0.80,
        is_indie: bool = False,
        indie_tier: str = "catalog",
    ) -> SlateCandidateEnvelope:
        return SlateCandidateEnvelope(
            track_id=track_id,
            title=track_id,
            artist_id=artist_id,
            genre=genre,
            mood=mood,
            is_indie=is_indie,
            indie_tier=indie_tier,
            tempo_bpm=tempo_bpm,
            energy=0.55,
            valence=0.52,
            calibrated_affinity=affinity,
            debiased_preference=0.75,
            recency_boost=0.15,
            spacing_penalty=0.0,
            spacing_rule="PASS_CLEAN",
            is_new_release=is_indie,
        )

    def test_empty_positive_labels_safe_metrics(self) -> None:
        """Empty ground-truth positive set returns status=EMPTY_POSITIVES and value=None without ZeroDivisionError or NaN."""
        ranked = ["trk_1", "trk_2", "trk_3"]
        ndcg = safe_ndcg_at_k(ranked, [], 3)
        recall = safe_recall_at_k(ranked, [], 3)
        ap = safe_map_at_k(ranked, [], 3)

        for metric in (ndcg, recall, ap):
            self.assertIsNone(metric.value)
            self.assertFalse(metric.evaluable)
            self.assertEqual(metric.status, "EMPTY_POSITIVES")
            self.assertEqual(metric.denominator, 0.0)

    def test_empty_slate_safe_metrics(self) -> None:
        """Empty eligible slate returns status=EMPTY_SLATE without crashing."""
        diag = self.service.evaluate_ranking_slice([], ["trk_1", "trk_2"], k=5)
        self.assertEqual(diag["ndcg_at_k"]["status"], "EMPTY_SLATE")
        self.assertIsNone(diag["ndcg_at_k"]["value"])
        self.assertEqual(diag["cohort_summary"]["evaluable_count"], 0)
        self.assertEqual(diag["cohort_summary"]["skipped_count"], 3)

    def test_cohort_aggregation_excludes_non_evaluable_slices(self) -> None:
        """Cohort mean excludes EMPTY_POSITIVES slices instead of diluting average with zeros."""
        m_ok_1 = safe_ndcg_at_k(["t1", "t2"], ["t1"], 2)
        m_empty = safe_ndcg_at_k(["t1", "t2"], [], 2)
        m_ok_2 = safe_ndcg_at_k(["t2", "t1"], ["t2"], 2)

        agg = aggregate_safe_cohort_metrics([m_ok_1, m_empty, m_ok_2])
        self.assertEqual(agg["status"], "OK")
        self.assertEqual(agg["evaluable_count"], 2)
        self.assertEqual(agg["skipped_count"], 1)
        self.assertAlmostEqual(float(agg["mean"]), 1.0, places=5)

    def test_in_slate_hard_artist_spacing_enforced(self) -> None:
        """Solver never places the same artist within hard_artist_gap slots inside the solved slate."""
        candidates = [
            self._envelope("t1", "art_a", "synth_pop", "calm_night", 108.0, affinity=0.95),
            self._envelope("t2", "art_a", "synth_pop", "calm_night", 109.0, affinity=0.94),
            self._envelope("t3", "art_b", "indie_folk", "calm_night", 105.0, affinity=0.72),
            self._envelope("t4", "art_c", "neo_soul", "calm_night", 103.0, affinity=0.71),
            self._envelope("t5", "art_d", "dream_pop", "calm_night", 106.0, affinity=0.70),
        ]
        items, _, _ = optimize_playlist_sequence(
            candidates=candidates,
            target_mood="calm_night",
            slate_size=5,
            reserved_indie_slots={},
            policy=self.policy,
            positive_labels=["t1", "t3"],
        )
        self.assertTrue(verify_slate_artist_gap(items, self.policy.hard_artist_gap))
        self.assertEqual(len(items), 5)

    def test_indie_quota_slots_honored_during_slate_optimization(self) -> None:
        """Solver fulfills reserved indie tier slots even when catalog tracks have slightly higher base affinity."""
        candidates = [
            self._envelope("cat_1", "a1", "neo_soul", "calm_night", 106.0, affinity=0.88, is_indie=False),
            self._envelope("cat_2", "a2", "alt_rock", "calm_night", 108.0, affinity=0.87, is_indie=False),
            self._envelope("cat_3", "a3", "city_pop", "calm_night", 107.0, affinity=0.86, is_indie=False),
            self._envelope("ind_1", "a4", "indie_folk", "calm_night", 105.0, affinity=0.72, is_indie=True, indie_tier="debut_indie"),
            self._envelope("ind_2", "a5", "dream_pop", "calm_night", 104.0, affinity=0.71, is_indie=True, indie_tier="rising_indie"),
        ]
        items, fulfilled, eval_summary = optimize_playlist_sequence(
            candidates=candidates,
            target_mood="calm_night",
            slate_size=4,
            reserved_indie_slots={"debut_indie": 1, "rising_indie": 1},
            policy=self.policy,
            positive_labels=["cat_1", "ind_1"],
        )
        self.assertEqual(fulfilled["debut_indie"], 1)
        self.assertEqual(fulfilled["rising_indie"], 1)
        self.assertTrue(eval_summary.ndcg_at_k.evaluable)
        self.assertTrue(math.isfinite(eval_summary.mean_transition_coherence))

    def test_mood_coherence_avoids_jarring_tempo_jump(self) -> None:
        """When relevance ties, solver selects the smooth-tempo neighbor over a +70 BPM jump."""
        candidates = [
            self._envelope("anchor", "a1", "synth_pop", "calm_night", 100.0, affinity=0.95),
            self._envelope("smooth", "a2", "dream_pop", "calm_night", 104.0, affinity=0.80),
            self._envelope("jarring", "a3", "electronic", "upbeat_drive", 172.0, affinity=0.80),
        ]
        items, _, _ = optimize_playlist_sequence(
            candidates=candidates,
            target_mood="calm_night",
            slate_size=2,
            reserved_indie_slots={},
            policy=self.policy,
        )
        self.assertEqual([item.track_id for item in items], ["anchor", "smooth"])


if __name__ == "__main__":
    unittest.main()
