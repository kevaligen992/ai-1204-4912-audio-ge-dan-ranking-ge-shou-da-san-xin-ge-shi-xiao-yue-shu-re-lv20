"""Unit tests for M8 channel_calibration_registry: scoped publication receipts, idempotency,
late-sample quarantine, uplift slot pool conservation, and next-playlist scope reference."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from music_mix_rerank.api import dispatch
from music_mix_rerank.channel_calibration_registry import (
    BatchConflictError,
    ChannelCalibrationService,
    ChannelFeedbackBatch,
    ChannelFeedbackSample,
)
from music_mix_rerank.cli import run_playlist_pipeline, seed_workspace_state
from music_mix_rerank.core.playlist_db import PlaylistDatabase, load_mix_policy
from music_mix_rerank.skip_rate_debiaser import (
    ChannelCalibrationAnchor,
    SkipRateDebiasService,
    TrackExposureFeedback,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


def _sample(track_id: str, channel: str, position: int, skip: float, engagement: float, ts: str) -> dict:
    return {
        "track_id": track_id,
        "channel": channel,
        "historical_position": position,
        "raw_skip_rate": skip,
        "channel_engagement_raw": engagement,
        "observed_ts": ts,
    }


def _batch_payload() -> dict:
    with (DATA_DIR / "channel_feedback_batch.json").open("r", encoding="utf-8") as handle:
        return json.load(handle)


class TestChannelCalibrationRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_calibration_4912_")
        self.db_path = Path(self.tmp.name) / "calibration.sqlite3"
        self.policy = load_mix_policy()
        self.db = PlaylistDatabase(self.db_path)
        self.service = ChannelCalibrationService.from_policy_dict(self.db, self.policy)
        self.batch = ChannelFeedbackBatch.from_dict(_batch_payload())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_publish_receipt_scopes_effective_and_ineffective_channels(self) -> None:
        """Receipt names the effective scope and the non-effective channels with reviewable evidence."""
        receipt = self.service.publish_batch(self.batch)
        self.assertEqual(receipt.calibration_version, 1)
        self.assertFalse(receipt.idempotent_replay)
        self.assertEqual(
            set(receipt.effective_channels),
            {"mobile_feed", "desktop_hifi", "partner_300x"},
        )
        ineffective = {item.channel: item.verdict for item in receipt.ineffective_channels}
        self.assertEqual(ineffective, {"car_audio": "INSUFFICIENT_EVIDENCE", "smart_tv": "INSUFFICIENT_EVIDENCE"})
        # Every channel carries an auditable evidence hash and sample accounting
        self.assertEqual(len(receipt.reviews), 5)
        for review in receipt.reviews:
            self.assertEqual(len(review.evidence_hash), 64)
            self.assertEqual(
                review.total_samples,
                review.valid_samples + review.late_samples + review.invalid_samples,
            )
        # Late in-batch sample is quarantined, not folded into evidence
        self.assertEqual(len(receipt.quarantined), 1)
        self.assertEqual(receipt.quarantined[0].reason, "LATE_ARRIVAL")
        self.assertEqual(receipt.quarantined[0].channel, "partner_300x")

    def test_idempotent_retry_does_not_advance_version_or_slots(self) -> None:
        """Republishing the same batch replays the receipt without version or ledger growth."""
        first = self.service.publish_batch(self.batch)
        second = self.service.publish_batch(self.batch)
        self.assertTrue(second.idempotent_replay)
        self.assertEqual(second.calibration_version, first.calibration_version)
        self.assertEqual(second.slot_summary.allocatable_pool, first.slot_summary.allocatable_pool)

        conn = self.db.connect()
        try:
            versions = conn.execute("SELECT COUNT(*) AS c FROM calibration_publications").fetchone()
            ledger_rows = conn.execute("SELECT COUNT(*) AS c FROM calibration_slot_ledger").fetchone()
        finally:
            conn.close()
        self.assertEqual(int(versions["c"]), 1)
        self.assertEqual(int(ledger_rows["c"]), 5)  # one row per channel, not doubled

    def test_concurrent_publish_of_same_batch_yields_single_version(self) -> None:
        """Concurrent publishers of one batch converge on one version; distinct batches advance by one."""
        results: list[int] = []
        errors: list[Exception] = []

        def _publish() -> None:
            svc = ChannelCalibrationService.from_policy_dict(PlaylistDatabase(self.db_path), self.policy)
            try:
                results.append(svc.publish_batch(self.batch).calibration_version)
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(exc)

        threads = [threading.Thread(target=_publish) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        self.assertEqual(sorted(results), [1, 1, 1, 1])

        # A different batch afterwards advances exactly one version
        follow_up = ChannelFeedbackBatch.from_dict(
            {
                "batch_id": "cfb_2026_12_w50",
                "sealed_ts": "2026-12-06T00:00:00Z",
                "samples": [
                    _sample("trk_001", "mobile_feed", 1, 0.10, 0.90, "2026-12-05T10:00:00Z"),
                    _sample("trk_003", "mobile_feed", 2, 0.12, 0.85, "2026-12-05T10:05:00Z"),
                    _sample("trk_009", "mobile_feed", 3, 0.14, 0.80, "2026-12-05T10:10:00Z"),
                ],
            }
        )
        second_receipt = self.service.publish_batch(follow_up)
        self.assertEqual(second_receipt.calibration_version, 2)

    def test_conflicting_redelivery_rejected_without_version_advance(self) -> None:
        """Same batch_id with a different payload is a conflict, never a new version."""
        self.service.publish_batch(self.batch)
        tampered = ChannelFeedbackBatch.from_dict(
            {
                "batch_id": self.batch.batch_id,
                "sealed_ts": self.batch.sealed_ts,
                "samples": [
                    _sample("trk_001", "mobile_feed", 1, 0.01, 0.99, "2026-12-04T09:00:00Z"),
                    _sample("trk_003", "mobile_feed", 2, 0.02, 0.98, "2026-12-04T09:05:00Z"),
                    _sample("trk_009", "mobile_feed", 3, 0.03, 0.97, "2026-12-04T09:10:00Z"),
                ],
            }
        )
        with self.assertRaises(BatchConflictError):
            self.service.publish_batch(tampered)
        active = self.service.active_publication()
        self.assertIsNotNone(active)
        self.assertEqual(active.calibration_version, 1)

    def test_ineffective_channel_slots_return_to_allocatable_pool(self) -> None:
        """Reserved uplift slots of non-effective channels are released back, conserved, and persisted."""
        receipt = self.service.publish_batch(self.batch)
        summary = receipt.slot_summary
        self.assertTrue(summary.conserved)
        self.assertEqual(summary.provisional_total, summary.reserved_total + summary.released_total)
        movements = {m.channel: m for m in summary.by_channel}
        self.assertEqual(movements["car_audio"].released_slots, movements["car_audio"].provisional_slots)
        self.assertEqual(movements["smart_tv"].released_slots, movements["smart_tv"].provisional_slots)
        self.assertEqual(movements["mobile_feed"].reserved_slots, movements["mobile_feed"].provisional_slots)
        self.assertEqual(summary.allocatable_pool, summary.released_total)

        # Pool accounting survives a service reload (WAL persistence)
        reloaded = ChannelCalibrationService.from_policy_dict(PlaylistDatabase(self.db_path), self.policy)
        pool = reloaded.pool_status()
        self.assertTrue(pool["conserved"])
        self.assertEqual(pool["allocatable_pool"], summary.released_total)

    def test_late_samples_never_rewrite_published_slate_quota_or_ledger(self) -> None:
        """Late arrivals are quarantined; published track order, deducted quota, and ledger stay intact."""
        self.service.publish_batch(self.batch)
        seeded = seed_workspace_state(self.db, self.policy, DATA_DIR, overwrite_quota=True)
        request = {
            "request_id": "req_late_guard",
            "listener_id": "usr_7781",
            "request_ts": "2026-12-04T10:00:00Z",
            "target_mood": "calm_night",
            "slate_size": 8,
            "blocked_artists": ["art_muted_star"],
            "listener_acoustic_profile": dict(self.policy["acoustic_affinity"]["corpus_mean"]),
        }
        run = run_playlist_pipeline(
            request_payload=request,
            tracks=seeded["tracks"],
            schedule_id=seeded["schedule_id"],
            db=self.db,
            policy=self.policy,
            snapshot_dir=Path(self.tmp.name) / "snapshots",
            catalog_version=seeded["catalog_version"],
            calibration_svc=self.service,
        )
        slate_id = run["commit_receipt"]["slate_id"]

        conn = self.db.connect()
        try:
            items_before = conn.execute(
                "SELECT position, track_id FROM slate_items WHERE slate_id = ? ORDER BY position", (slate_id,)
            ).fetchall()
            budgets_before = conn.execute(
                "SELECT tier_id, consumed_budget, remaining_budget, budget_version FROM indie_quota_budgets ORDER BY tier_id"
            ).fetchall()
            ledger_before = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(consumed_slots), 0) AS s FROM indie_quota_ledger"
            ).fetchone()
        finally:
            conn.close()
        items_snapshot = [(int(r["position"]), str(r["track_id"])) for r in items_before]
        budgets_snapshot = [
            (str(r["tier_id"]), int(r["consumed_budget"]), int(r["remaining_budget"]), int(r["budget_version"]))
            for r in budgets_before
        ]

        late = [
            ChannelFeedbackSample.from_dict(item)
            for item in _batch_payload()["late_arrivals_after_publish"]
        ]
        quarantined = self.service.submit_late_samples(self.batch.batch_id, late)
        self.assertEqual(len(quarantined), 2)
        self.assertTrue(all(item.reason == "LATE_ARRIVAL" for item in quarantined))

        conn = self.db.connect()
        try:
            items_after = conn.execute(
                "SELECT position, track_id FROM slate_items WHERE slate_id = ? ORDER BY position", (slate_id,)
            ).fetchall()
            budgets_after = conn.execute(
                "SELECT tier_id, consumed_budget, remaining_budget, budget_version FROM indie_quota_budgets ORDER BY tier_id"
            ).fetchall()
            ledger_after = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(consumed_slots), 0) AS s FROM indie_quota_ledger"
            ).fetchone()
            quarantine_rows = conn.execute(
                "SELECT COUNT(*) AS c FROM calibration_quarantine WHERE batch_id = ?",
                (self.batch.batch_id,),
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(
            items_snapshot,
            [(int(r["position"]), str(r["track_id"])) for r in items_after],
            "published track order must not be rewritten by late samples",
        )
        self.assertEqual(
            budgets_snapshot,
            [
                (str(r["tier_id"]), int(r["consumed_budget"]), int(r["remaining_budget"]), int(r["budget_version"]))
                for r in budgets_after
            ],
            "deducted quota must not be rewritten by late samples",
        )
        self.assertEqual(int(ledger_before["c"]), int(ledger_after["c"]))
        self.assertEqual(int(ledger_before["s"]), int(ledger_after["s"]))
        # 1 in-batch late sample + 2 post-publish late arrivals are all quarantined
        self.assertEqual(int(quarantine_rows["c"]), 3)

    def test_next_playlist_references_only_published_scope(self) -> None:
        """The next rerank applies published anchors and ignores unverified in-batch channel feedback."""
        receipt = self.service.publish_batch(self.batch)
        anchors = self.service.active_anchors()
        self.assertEqual(set(anchors), set(receipt.effective_channels))

        debias_svc = SkipRateDebiasService.from_policy_dict(self.policy)
        # car_audio (ineffective) delivers inflated unverified feedback for the next rerank
        inflated = [
            TrackExposureFeedback("trk_004", "car_audio", 1, 0.01, 9999.0),
            TrackExposureFeedback("trk_001", "mobile_feed", 4, 0.14, 0.84),
        ]
        scoped = debias_svc.debias_batch(inflated, anchors=anchors, strict_scope=True)
        scoped_map = scoped.signal_map()
        # Out-of-scope channel falls back to neutral calibration instead of its unverified spike
        self.assertAlmostEqual(scoped_map["trk_004"].channel_quantile, 0.5, places=12)
        # In-scope channel uses the published anchor knots, not the single in-batch value
        self.assertAlmostEqual(scoped_map["trk_001"].channel_quantile, 1.0, places=12)
        self.assertEqual(anchors["mobile_feed"].knots, (0.78, 0.79, 0.81, 0.84))

        unscoped = debias_svc.debias_batch(inflated)
        self.assertAlmostEqual(unscoped.signal_map()["trk_004"].channel_quantile, 0.5, places=12)
        # Without strict scope the raw 9999 spike would dominate its own channel cohort
        self.assertNotEqual(
            scoped_map["trk_004"].calibrated_preference,
            unscoped.signal_map()["trk_004"].calibrated_preference,
        )

    def test_pipeline_commit_records_calibration_version(self) -> None:
        """A rerank after publication journals the referenced calibration version for audit replay."""
        self.service.publish_batch(self.batch)
        seeded = seed_workspace_state(self.db, self.policy, DATA_DIR, overwrite_quota=True)
        run = run_playlist_pipeline(
            request_payload={
                "request_id": "req_scoped_rerank",
                "listener_id": "usr_7781",
                "request_ts": "2026-12-04T10:00:00Z",
                "target_mood": "calm_night",
                "slate_size": 8,
                "blocked_artists": ["art_muted_star"],
                "listener_acoustic_profile": dict(self.policy["acoustic_affinity"]["corpus_mean"]),
            },
            tracks=seeded["tracks"],
            schedule_id=seeded["schedule_id"],
            db=self.db,
            policy=self.policy,
            snapshot_dir=Path(self.tmp.name) / "snapshots",
            catalog_version=seeded["catalog_version"],
            calibration_svc=self.service,
        )
        self.assertEqual(run["commit_receipt"]["calibration_version"], 1)
        self.assertEqual(run["calibration_scope"]["calibration_version"], 1)
        self.assertTrue(run["calibration_scope"]["strict_scope"])
        self.assertTrue(run["reconciliation"]["all_checks_passed"])

        from music_mix_rerank.artist_spacing_guard import ArtistSpacingService
        from music_mix_rerank.indie_track_uplifter import IndieQuotaService
        from music_mix_rerank.playlist_slate_journal import PlaylistSlateJournalService

        journal_svc = PlaylistSlateJournalService(
            db=self.db,
            spacing_service=ArtistSpacingService.from_policy_dict(self.db, self.policy),
            quota_service=IndieQuotaService.from_policy_dict(self.db, self.policy),
        )
        replay = journal_svc.replay_slate(run["commit_receipt"]["slate_id"])
        self.assertIsNotNone(replay)
        self.assertEqual(replay.calibration_version, 1)

    def test_http_dispatch_calibration_routes(self) -> None:
        """HTTP dispatch publishes batches, quarantines late samples, and exposes the active scope."""
        status_pub, body_pub = dispatch(
            "POST",
            "/api/v1/calibration/publish",
            _batch_payload(),
            db_path=self.db_path,
        )
        self.assertEqual(status_pub, 200)
        self.assertEqual(body_pub["calibration_version"], 1)
        self.assertIn("mobile_feed", body_pub["effective_channels"])
        self.assertEqual(
            {item["channel"] for item in body_pub["ineffective_channels"]},
            {"car_audio", "smart_tv"},
        )

        status_replay, body_replay = dispatch(
            "POST",
            "/api/v1/calibration/publish",
            _batch_payload(),
            db_path=self.db_path,
        )
        self.assertEqual(status_replay, 200)
        self.assertTrue(body_replay["idempotent_replay"])
        self.assertEqual(body_replay["calibration_version"], 1)

        status_late, body_late = dispatch(
            "POST",
            "/api/v1/calibration/late-samples",
            {
                "batch_id": "cfb_2026_12_w49",
                "samples": [_sample("trk_008", "smart_tv", 2, 0.09, 0.95, "2026-12-05T08:00:00Z")],
            },
            db_path=self.db_path,
        )
        self.assertEqual(status_late, 200)
        self.assertEqual(body_late["quarantined_count"], 1)

        status_active, body_active = dispatch("GET", "/api/v1/calibration/active", db_path=self.db_path)
        self.assertEqual(status_active, 200)
        self.assertEqual(body_active["active_publication"]["calibration_version"], 1)
        self.assertTrue(body_active["pool_status"]["conserved"])
        self.assertEqual(body_active["pool_status"]["allocatable_pool"], 4)
        self.assertGreaterEqual(len(body_active["quarantine"]), 2)

        status_rerank, body_rerank = dispatch(
            "POST",
            "/api/v1/rerank",
            {
                "request_id": "http_scoped_rerank",
                "listener_id": "usr_7781",
                "request_ts": "2026-12-04T10:00:00Z",
                "slate_size": 6,
            },
            db_path=self.db_path,
        )
        self.assertEqual(status_rerank, 200)
        self.assertEqual(body_rerank["commit_receipt"]["calibration_version"], 1)

    def test_anchor_free_debias_behavior_unchanged(self) -> None:
        """Without anchors, M2 self-calibrates exactly as before (backward compatibility)."""
        debias_svc = SkipRateDebiasService.from_policy_dict(self.policy)
        records = [
            TrackExposureFeedback("a1", "mobile_base", 1, 0.15, 0.40),
            TrackExposureFeedback("a2", "mobile_base", 3, 0.20, 0.70),
            TrackExposureFeedback("a3", "mobile_base", 6, 0.25, 0.95),
        ]
        legacy = debias_svc.debias_batch(records)
        explicit_none = debias_svc.debias_batch(records, anchors=None)
        self.assertEqual(
            [s.calibrated_preference for s in legacy.signals],
            [s.calibrated_preference for s in explicit_none.signals],
        )
        # Anchored calibration uses the anchor knots rather than the batch itself
        anchor = ChannelCalibrationAnchor(channel="mobile_base", knots=(0.40, 0.70, 0.95), snips_baseline=0.8, version=3)
        anchored = debias_svc.debias_batch(records, anchors={"mobile_base": anchor})
        self.assertAlmostEqual(anchored.channel_summaries[0].snips_completion, 0.8, places=12)


if __name__ == "__main__":
    unittest.main()
