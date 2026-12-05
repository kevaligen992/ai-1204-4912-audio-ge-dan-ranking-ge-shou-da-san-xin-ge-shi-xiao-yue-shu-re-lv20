"""Unit tests for M3 release_recency_curve covering  half-open windows and SQLite WAL persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from music_mix_rerank.core.playlist_db import PlaylistDatabase, load_mix_policy
from music_mix_rerank.release_recency_curve import (
    RecencyPolicy,
    ReleaseRecencyService,
    TrackReleaseWindow,
)
from music_mix_rerank.release_recency_curve.recency_engine import (
    verify_adjacent_partition_exclusivity,
)


class TestReleaseRecencyCurve(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_recency_")
        self.db = PlaylistDatabase(Path(self.tmp.name) / "recency.sqlite3")
        self.policy_dict = load_mix_policy()
        self.service = ReleaseRecencyService.from_policy_dict(self.db, self.policy_dict)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_half_open_valid_from_inclusive_valid_until_exclusive(self) -> None:
        """[valid_from, valid_until) includes exact start and strictly excludes exact end."""
        win = TrackReleaseWindow(
            track_id="trk_bound",
            artist_id="art_1",
            release_ts="2026-12-01T00:00:00Z",
            valid_from="2026-12-01T00:00:00Z",
            valid_until="2026-12-04T10:00:00Z",
            catalog_version="cat-test",
        )
        at_start = self.service.evaluate_tracks("2026-12-01T00:00:00Z", windows=[win]).result_map()["trk_bound"]
        before_end = self.service.evaluate_tracks("2026-12-04T09:59:59Z", windows=[win]).result_map()["trk_bound"]
        at_end = self.service.evaluate_tracks("2026-12-04T10:00:00Z", windows=[win]).result_map()["trk_bound"]

        self.assertTrue(at_start.is_playable)
        self.assertTrue(before_end.is_playable)
        self.assertFalse(at_end.is_playable)
        self.assertEqual(at_end.status_reason, "copyright_expired")
        self.assertEqual(at_end.recency_boost, 0.0)

    def test_adjacent_license_segments_exclusive_at_handoff(self) -> None:
        """Adjacent windows [t0, t1) and [t1, t2) never double-match at handoff timestamp t1."""
        w1 = TrackReleaseWindow(
            track_id="trk_seg_1",
            artist_id="art_1",
            release_ts="2026-11-01T00:00:00Z",
            valid_from="2026-11-01T00:00:00Z",
            valid_until="2026-12-04T10:00:00Z",
        )
        w2 = TrackReleaseWindow(
            track_id="trk_seg_2",
            artist_id="art_1",
            release_ts="2026-11-01T00:00:00Z",
            valid_from="2026-12-04T10:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
        )
        check = verify_adjacent_partition_exclusivity([w1, w2], "2026-12-04T10:00:00Z")
        self.assertTrue(check["exclusive_boundary_ok"])
        self.assertEqual(check["matched_track_ids"], ["trk_seg_2"])

    def test_exponential_half_life_decay_monotonicity(self) -> None:
        """Fresh releases decay smoothly with half-life and never fall below catalog floor."""
        win_fresh = TrackReleaseWindow("trk_new", "a1", "2026-12-04T10:00:00Z", "2026-12-04T00:00:00Z", "2027-01-01T00:00:00Z")
        win_half = TrackReleaseWindow("trk_21d", "a2", "2026-11-13T10:00:00Z", "2026-11-13T00:00:00Z", "2027-01-01T00:00:00Z")
        win_old = TrackReleaseWindow("trk_old", "a3", "2020-01-01T00:00:00Z", "2020-01-01T00:00:00Z", "2027-01-01T00:00:00Z")

        report = self.service.evaluate_tracks("2026-12-04T10:00:00Z", windows=[win_fresh, win_half, win_old])
        rmap = report.result_map()
        self.assertAlmostEqual(rmap["trk_new"].decay_factor, 1.0, places=5)
        self.assertAlmostEqual(rmap["trk_21d"].decay_factor, 0.5, places=4)
        self.assertAlmostEqual(rmap["trk_old"].decay_factor, self.service.policy.catalog_floor, places=5)
        self.assertTrue(rmap["trk_new"].is_new_release)
        self.assertFalse(rmap["trk_old"].is_new_release)

    def test_pre_release_and_invalid_bounds_rejected(self) -> None:
        """Pre-release tracks and inverted window bounds are marked ineligible."""
        pre_rel = TrackReleaseWindow("trk_pre", "a1", "2026-12-10T00:00:00Z", "2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z")
        bad_win = TrackReleaseWindow("trk_inv", "a2", "2026-11-01T00:00:00Z", "2026-12-05T00:00:00Z", "2026-12-05T00:00:00Z")
        report = self.service.evaluate_tracks("2026-12-04T10:00:00Z", windows=[pre_rel, bad_win])
        rmap = report.result_map()
        self.assertEqual(rmap["trk_pre"].status_reason, "pre_release")
        self.assertEqual(rmap["trk_inv"].status_reason, "invalid_window_bounds")
        self.assertEqual(len(report.playable_ids), 0)

    def test_sqlite_wal_persistence_and_upsert(self) -> None:
        """Release windows persist to SQLite WAL and update cleanly on catalog version bump."""
        self.assertEqual(self.db.journal_mode(), "wal")
        w1 = TrackReleaseWindow("trk_db_1", "a1", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z", "v1")
        self.service.sync_release_windows([w1])
        loaded = self.service.load_windows(["trk_db_1"])
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].catalog_version, "v1")

        w1_v2 = TrackReleaseWindow("trk_db_1", "a1", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z", "2026-12-04T10:00:00Z", "v2")
        self.service.sync_release_windows([w1_v2])
        report = self.service.evaluate_tracks("2026-12-04T10:00:00Z", track_ids=["trk_db_1"])
        self.assertEqual(report.catalog_version, "v2")
        self.assertIn("trk_db_1", report.ineligible_ids)

    def test_invalid_half_life_policy_raises(self) -> None:
        """Non-positive half_life_days fails contract validation."""
        bad_cfg = dict(self.policy_dict["release_recency"])
        bad_cfg["half_life_days"] = -5.0
        with self.assertRaises(ValueError):
            RecencyPolicy.from_dict(bad_cfg)


if __name__ == "__main__":
    unittest.main()
