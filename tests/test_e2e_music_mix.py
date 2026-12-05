"""End-to-end integration tests for full M1..M7 pipeline, CLI commands, and HTTP API dispatch."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from music_mix_rerank.api import dispatch
from music_mix_rerank.cli import main as cli_main, run_degraded_scenario, run_demo_scenario


class TestEndToEndMusicMix(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_e2e_4912_")
        self.db_path = Path(self.tmp.name) / "e2e.sqlite3"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_demo_pipeline_end_to_end_and_state_propagation(self) -> None:
        """Full demo runs two sequential listener requests with WAL persistence, spacing, and quota conservation."""
        result = run_demo_scenario(db_path=self.db_path)
        self.assertEqual(result["mode"], "demo")
        self.assertEqual(result["db_journal_mode"], "wal")
        self.assertEqual(result["runs_completed"], 2)

        first = result["runs"][0]
        second = result["runs"][1]
        self.assertTrue(first["solved_slate"]["artist_min_gap_satisfied"])
        self.assertTrue(first["reconciliation"]["all_checks_passed"])
        self.assertTrue(second["reconciliation"]["all_checks_passed"])
        # Blocked artist and expired track must not enter final slate
        first_tracks = {item["track_id"] for item in first["solved_slate"]["items"]}
        self.assertNotIn("trk_008", first_tracks)
        self.assertNotIn("trk_010", first_tracks)
        # Budget version advances across committed slates
        self.assertGreater(
            second["commit_receipt"]["budget_version"],
            first["commit_receipt"]["budget_version"],
        )

    def test_degraded_stress_batch_passes_all_guards(self) -> None:
        """Degraded batch verifies extreme logits, OOD rejection, 300x scale jump, half-open expiry, and empty positives."""
        report = run_degraded_scenario(db_path=self.db_path)
        self.assertEqual(report["mode"], "degraded")
        self.assertTrue(report["all_degraded_guards_ok"])
        self.assertTrue(report["batch_invariance"]["is_invariant"])
        self.assertTrue(report["channel_scale_jump_300x"]["scale_jump_neutralized"])
        self.assertEqual(report["empty_positive_metrics"]["ndcg_at_k"]["status"], "EMPTY_POSITIVES")
        self.assertEqual(report["empty_slate_metrics"]["ndcg_at_k"]["status"], "EMPTY_SLATE")

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        """CLI subcommands demo, degraded, quota, and journal execute cleanly and emit valid JSON."""
        for cmd in (["demo"], ["degraded"], ["--db", str(self.db_path), "quota"], ["--db", str(self.db_path), "journal"]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(cmd)
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertIsInstance(payload, dict)

    def test_http_dispatch_healthz_routes_and_rerank(self) -> None:
        """HTTP dispatch serves /healthz, /routes, /api/v1/rerank, and /api/v1/journal/reconcile."""
        status_h, body_h = dispatch("GET", "/healthz", db_path=self.db_path)
        self.assertEqual(status_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["db_mode"], "wal")

        status_r, body_r = dispatch("GET", "/routes", db_path=self.db_path)
        self.assertEqual(status_r, 200)
        self.assertGreaterEqual(body_r["route_count"], 8)

        status_p, body_p = dispatch(
            "POST",
            "/api/v1/rerank",
            {
                "request_id": "http_req_1",
                "listener_id": "usr_7781",
                "request_ts": "2026-12-04T10:00:00Z",
                "target_mood": "calm_night",
                "slate_size": 6,
                "blocked_artists": ["art_muted_star"],
                "positive_labels": ["trk_001", "trk_002", "trk_005"],
            },
            db_path=self.db_path,
        )
        self.assertEqual(status_p, 200)
        self.assertTrue(body_p["reconciliation"]["all_checks_passed"])
        slate_id = body_p["commit_receipt"]["slate_id"]

        status_j, body_j = dispatch(
            "GET",
            f"/api/v1/journal/reconcile?slate_id={slate_id}",
            db_path=self.db_path,
        )
        self.assertEqual(status_j, 200)
        self.assertTrue(body_j["reconciliation"]["all_checks_passed"])
        self.assertEqual(body_j["replay"]["slate_id"], slate_id)

    def test_http_dispatch_quota_allocate_and_not_found(self) -> None:
        """HTTP dispatch handles quota allocation, status, and 404 for unknown routes."""
        st_alloc, body_alloc = dispatch(
            "POST",
            "/api/v1/quota/allocate",
            {"total_slots": 7},
            db_path=self.db_path,
        )
        self.assertEqual(st_alloc, 200)
        self.assertTrue(body_alloc["conservation_exact"])
        self.assertEqual(body_alloc["allocated_total_slots"], 7)

        st_404, body_404 = dispatch("GET", "/api/v1/unknown", db_path=self.db_path)
        self.assertEqual(st_404, 404)
        self.assertEqual(body_404["error"], "route_not_found")


if __name__ == "__main__":
    unittest.main()
