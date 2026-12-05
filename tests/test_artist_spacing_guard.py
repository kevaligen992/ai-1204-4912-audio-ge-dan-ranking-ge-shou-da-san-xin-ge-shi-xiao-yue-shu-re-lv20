"""Unit tests for M4 artist_spacing_guard covering  rule priority arbitration and WAL exposure window."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_mix_rerank.artist_spacing_guard import (
    ArtistExposureRecord,
    ArtistSpacingPolicy,
    ArtistSpacingService,
    SpacingCandidateInput,
)
from music_mix_rerank.core.playlist_db import PlaylistDatabase, load_mix_policy


class TestArtistSpacingGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_spacing_")
        self.db = PlaylistDatabase(Path(self.tmp.name) / "spacing.sqlite3")
        self.policy_dict = load_mix_policy()
        self.service = ArtistSpacingService.from_policy_dict(self.db, self.policy_dict)
        self.service.seed_exposures(
            [
                ArtistExposureRecord("usr_1", "art_soft", "t_p1", 10, "2026-12-04T09:30:00Z"),
                ArtistExposureRecord("usr_1", "art_mid", "t_p2", 11, "2026-12-04T09:35:00Z"),
                ArtistExposureRecord("usr_1", "art_hard", "t_p3", 12, "2026-12-04T09:40:00Z"),
                ArtistExposureRecord("usr_1", "art_last", "t_p4", 13, "2026-12-04T09:45:00Z"),
            ]
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_blocked_artist_beats_featured_protect(self) -> None:
        """BLOCKED_ARTIST (priority 100) strictly overrides FEATURED_PROTECT (priority 60)."""
        cand = SpacingCandidateInput("trk_vip_block", "art_muted", featured_pick=True)
        report = self.service.evaluate_candidates("usr_1", [cand], blocked_artists={"art_muted"})
        dec = report.decision_map()["trk_vip_block"]
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.winning_rule, "BLOCKED_ARTIST")
        self.assertEqual(dec.winning_priority, 100)
        rule_codes = [t.rule_code for t in dec.triggered_rules]
        self.assertIn("FEATURED_PROTECT", rule_codes)
        self.assertEqual(rule_codes[0], "BLOCKED_ARTIST")

    def test_hard_adjacency_beats_featured_protect(self) -> None:
        """HARD_ADJACENCY_GUARD (priority 80) blocks recently played artist even if featured."""
        cand = SpacingCandidateInput("trk_recent", "art_last", featured_pick=True)
        report = self.service.evaluate_candidates("usr_1", [cand], blocked_artists=set())
        dec = report.decision_map()["trk_recent"]
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.winning_rule, "HARD_ADJACENCY_GUARD")
        self.assertEqual(dec.slots_since_last_play, 1)

    def test_featured_protect_waives_soft_spacing_penalty(self) -> None:
        """FEATURED_PROTECT (60) overrides SOFT_SPACING_PENALTY (40) outside hard_min_gap."""
        regular = SpacingCandidateInput("trk_reg", "art_soft", featured_pick=False)
        featured = SpacingCandidateInput("trk_feat", "art_soft", featured_pick=True)
        report = self.service.evaluate_candidates("usr_1", [regular, featured], blocked_artists=set())
        reg_dec = report.decision_map()["trk_reg"]
        feat_dec = report.decision_map()["trk_feat"]

        self.assertTrue(reg_dec.allowed)
        self.assertEqual(reg_dec.winning_rule, "SOFT_SPACING_PENALTY")
        self.assertGreater(reg_dec.spacing_penalty, 0.0)

        self.assertTrue(feat_dec.allowed)
        self.assertEqual(feat_dec.winning_rule, "FEATURED_PROTECT")
        self.assertEqual(feat_dec.spacing_penalty, 0.0)

    def test_arbitration_order_invariance(self) -> None:
        """Shuffling rule evaluation order yields identical winning rule and trace."""
        cand = SpacingCandidateInput("trk_multi", "art_hard", featured_pick=True)
        order_a = ("PASS_CLEAN", "SOFT_SPACING_PENALTY", "FEATURED_PROTECT", "HARD_ADJACENCY_GUARD", "BLOCKED_ARTIST")
        order_b = ("BLOCKED_ARTIST", "HARD_ADJACENCY_GUARD", "FEATURED_PROTECT", "SOFT_SPACING_PENALTY", "PASS_CLEAN")

        res_a = self.service.evaluate_candidates("usr_1", [cand], {"art_hard"}, rule_order=order_a).decision_map()["trk_multi"]
        res_b = self.service.evaluate_candidates("usr_1", [cand], {"art_hard"}, rule_order=order_b).decision_map()["trk_multi"]
        self.assertEqual(res_a, res_b)
        self.assertEqual(res_a.winning_rule, "BLOCKED_ARTIST")

    def test_committed_exposures_update_next_request_window(self) -> None:
        """Recording committed slate exposures in SQLite WAL advances slot_seq and enforces cooldown on next call."""
        fresh = SpacingCandidateInput("trk_fresh", "art_brand_new", featured_pick=False)
        before = self.service.evaluate_candidates("usr_1", [fresh], blocked_artists=set()).decision_map()["trk_fresh"]
        self.assertTrue(before.allowed)
        self.assertEqual(before.winning_rule, "PASS_CLEAN")

        written = self.service.record_committed_slate_exposures(
            listener_id="usr_1",
            slate_id="slate_test_01",
            played_items=[("art_brand_new", "trk_fresh")],
            played_at="2026-12-04T10:00:00Z",
        )
        self.assertEqual(written, 1)

        after = self.service.evaluate_candidates("usr_1", [fresh], blocked_artists=set()).decision_map()["trk_fresh"]
        self.assertFalse(after.allowed)
        self.assertEqual(after.winning_rule, "HARD_ADJACENCY_GUARD")
        self.assertEqual(after.slots_since_last_play, 1)

    def test_missing_rule_priority_in_policy_raises(self) -> None:
        """Policy contract rejects incomplete priority tables."""
        bad = dict(self.policy_dict["artist_spacing"])
        bad["rule_priorities"] = {"BLOCKED_ARTIST": 100}
        with self.assertRaises(ValueError):
            ArtistSpacingPolicy.from_dict(bad)


if __name__ == "__main__":
    unittest.main()
