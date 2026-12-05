"""Unit tests for M7 playlist_slate_journal covering WAL commit, atomic JSON snapshots, and reconciliation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from music_mix_rerank.artist_spacing_guard import ArtistSpacingService
from music_mix_rerank.core.playlist_db import PlaylistDatabase, load_mix_policy
from music_mix_rerank.indie_track_uplifter import IndieQuotaService
from music_mix_rerank.mood_diversity_solver import (
    SolvedPlaylistItem,
    SolvedPlaylistSlate,
)
from music_mix_rerank.playlist_slate_journal import PlaylistSlateJournalService


class TestPlaylistSlateJournal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_journal_")
        self.root = Path(self.tmp.name)
        self.db = PlaylistDatabase(self.root / "journal.sqlite3")
        self.policy = load_mix_policy()
        self.spacing = ArtistSpacingService.from_policy_dict(self.db, self.policy)
        self.quota = IndieQuotaService.from_policy_dict(self.db, self.policy)
        self.quota.seed_schedule(
            {
                "schedule_id": "sch_journal",
                "budget_version": 1,
                "tiers": [
                    {"tier_id": "debut_indie", "weight": 0.5, "initial_budget": 10},
                    {"tier_id": "rising_indie", "weight": 0.5, "initial_budget": 10},
                ],
            },
            overwrite=True,
        )
        self.snapshot_dir = self.root / "snapshots"
        self.service = PlaylistSlateJournalService(
            db=self.db,
            spacing_service=self.spacing,
            quota_service=self.quota,
            snapshot_dir=self.snapshot_dir,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _sample_slate(self, request_id: str = "req_j1") -> SolvedPlaylistSlate:
        return SolvedPlaylistSlate(
            request_id=request_id,
            listener_id="usr_j1",
            target_mood="calm_night",
            items=(
                SolvedPlaylistItem(
                    position=1,
                    track_id="trk_a",
                    title="Track A",
                    artist_id="art_a",
                    genre="indie_folk",
                    mood="calm_night",
                    is_indie=True,
                    indie_tier="debut_indie",
                    is_new_release=True,
                    base_relevance=0.82,
                    coherence_score=0.90,
                    diversity_score=1.0,
                    final_score=0.92,
                    spacing_rule="PASS_CLEAN",
                    quota_filled=True,
                ),
                SolvedPlaylistItem(
                    position=2,
                    track_id="trk_b",
                    title="Track B",
                    artist_id="art_b",
                    genre="synth_pop",
                    mood="calm_night",
                    is_indie=True,
                    indie_tier="rising_indie",
                    is_new_release=True,
                    base_relevance=0.79,
                    coherence_score=0.86,
                    diversity_score=1.0,
                    final_score=0.88,
                    spacing_rule="PASS_CLEAN",
                    quota_filled=True,
                ),
                SolvedPlaylistItem(
                    position=3,
                    track_id="trk_c",
                    title="Track C",
                    artist_id="art_c",
                    genre="neo_soul",
                    mood="calm_night",
                    is_indie=False,
                    indie_tier="catalog",
                    is_new_release=False,
                    base_relevance=0.84,
                    coherence_score=0.84,
                    diversity_score=1.0,
                    final_score=0.85,
                    spacing_rule="PASS_CLEAN",
                    quota_filled=False,
                ),
            ),
            indie_slots_reserved={"debut_indie": 1, "rising_indie": 1},
            indie_slots_fulfilled={"debut_indie": 1, "rising_indie": 1},
        )

    def test_commit_persists_wal_and_propagates_exposures_and_quota(self) -> None:
        """Committing a slate updates slate_journal, slate_items, M4 exposures, and M6 budgets."""
        reservation = self.quota.reserve_for_slate("sch_journal", slate_size=3, override_total_slots=2)
        receipt = self.service.commit_slate(
            slate=self._sample_slate(),
            request_ts="2026-12-04T10:00:00Z",
            catalog_version="cat-v1",
            spacing_policy_version="spacing-v1",
            quota_reservation=reservation,
        )
        self.assertEqual(receipt.total_tracks, 3)
        self.assertEqual(receipt.indie_tracks, 2)
        self.assertEqual(receipt.exposures_recorded, 3)
        self.assertTrue(receipt.quota_conserved)
        self.assertEqual(receipt.budget_version, 2)

        exposures = self.spacing.load_recent_exposures("usr_j1")
        self.assertEqual([e.artist_id for e in exposures], ["art_a", "art_b", "art_c"])

    def test_atomic_json_snapshot_written_and_readable(self) -> None:
        """Atomic JSON snapshot contains full slate audit metadata without leftover temp files."""
        reservation = self.quota.reserve_for_slate("sch_journal", slate_size=3, override_total_slots=2)
        receipt = self.service.commit_slate(
            slate=self._sample_slate("req_snap"),
            request_ts="2026-12-04T10:05:00Z",
            catalog_version="cat-v2",
            spacing_policy_version="spacing-v1",
            quota_reservation=reservation,
        )
        self.assertIsNotNone(receipt.snapshot_path)
        snap_file = Path(str(receipt.snapshot_path))
        self.assertTrue(snap_file.is_file())
        parsed = json.loads(snap_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["slate_id"], receipt.slate_id)
        self.assertEqual(parsed["catalog_version"], "cat-v2")
        leftovers = list(self.snapshot_dir.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_replay_reconstructs_exact_committed_order(self) -> None:
        """Replaying a committed slate_id returns exact track order and versions."""
        reservation = self.quota.reserve_for_slate("sch_journal", slate_size=3, override_total_slots=2)
        receipt = self.service.commit_slate(
            slate=self._sample_slate("req_replay"),
            request_ts="2026-12-04T10:10:00Z",
            catalog_version="cat-v3",
            spacing_policy_version="spacing-v1",
            quota_reservation=reservation,
        )
        replay = self.service.replay_slate(receipt.slate_id)
        self.assertIsNotNone(replay)
        assert replay is not None
        self.assertEqual([item["track_id"] for item in replay.items], ["trk_a", "trk_b", "trk_c"])
        self.assertEqual(replay.catalog_version, "cat-v3")
        self.assertTrue(replay.reconciled)

    def test_reconcile_passes_across_multiple_sequential_commits(self) -> None:
        """Reconciliation confirms exact counts and quota conservation across multiple committed slates."""
        for idx in range(2):
            res = self.quota.reserve_for_slate("sch_journal", slate_size=3, override_total_slots=2)
            self.service.commit_slate(
                slate=self._sample_slate(f"req_multi_{idx}"),
                request_ts="2026-12-04T10:20:00Z",
                catalog_version="cat-v1",
                spacing_policy_version="spacing-v1",
                quota_reservation=res,
            )
        report = self.service.reconcile("sch_journal")
        self.assertTrue(report.all_checks_passed)
        self.assertEqual(report.slate_count, 2)
        self.assertEqual(report.item_count, 6)
        self.assertEqual(report.exposure_count, 6)
        self.assertEqual(report.quota_consumed, 4)
        self.assertEqual(report.quota_remaining, 16)

    def test_reconcile_detects_corrupted_item_count(self) -> None:
        """Reconciliation flags discrepancies if slate_items rows diverge from journal header."""
        res = self.quota.reserve_for_slate("sch_journal", slate_size=3, override_total_slots=2)
        receipt = self.service.commit_slate(
            slate=self._sample_slate("req_tamper"),
            request_ts="2026-12-04T10:30:00Z",
            catalog_version="cat-v1",
            spacing_policy_version="spacing-v1",
            quota_reservation=res,
        )
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM slate_items WHERE slate_id = ? AND position = 3", (receipt.slate_id,))

        report = self.service.reconcile("sch_journal")
        self.assertFalse(report.all_checks_passed)
        self.assertFalse(report.item_count_matches_journal)
        self.assertGreaterEqual(len(report.discrepancies), 1)

    def test_missing_slate_replay_returns_none_and_recent_list_orders_newest_first(self) -> None:
        """Querying unknown slate_id returns None while list_recent_slates returns newest first."""
        self.assertIsNone(self.service.replay_slate("slate_nonexistent"))
        res = self.quota.reserve_for_slate("sch_journal", slate_size=3, override_total_slots=2)
        r1 = self.service.commit_slate(self._sample_slate("req_1"), "2026-12-04T10:00:00Z", "c1", "s1", res)
        r2 = self.service.commit_slate(self._sample_slate("req_2"), "2026-12-04T10:05:00Z", "c1", "s1", res)
        recent = self.service.list_recent_slates(limit=5)
        self.assertEqual(recent[0]["slate_id"], r2.slate_id)
        self.assertEqual(recent[1]["slate_id"], r1.slate_id)


if __name__ == "__main__":
    unittest.main()
