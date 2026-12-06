"""CLI entry point and pipeline orchestrator for music_mix_rerank."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from music_mix_rerank.acoustic_affinity_scorer import (
    AcousticAffinityService,
    TrackAcousticInput,
)
from music_mix_rerank.artist_spacing_guard import (
    ArtistExposureRecord,
    ArtistSpacingService,
    SpacingCandidateInput,
)
from music_mix_rerank.channel_calibration_registry import (
    ChannelCalibrationService,
    ChannelFeedbackBatch,
    ChannelFeedbackSample,
)
from music_mix_rerank.core.playlist_db import (
    DEFAULT_DATA_DIR,
    DEFAULT_POLICY_PATH,
    PlaylistDatabase,
    load_mix_policy,
)
from music_mix_rerank.indie_track_uplifter import IndieQuotaService
from music_mix_rerank.mood_diversity_solver import MoodDiversitySolverService
from music_mix_rerank.playlist_slate_journal import PlaylistSlateJournalService
from music_mix_rerank.release_recency_curve import (
    ReleaseRecencyService,
    TrackReleaseWindow,
)
from music_mix_rerank.skip_rate_debiaser import (
    SkipRateDebiasService,
    TrackExposureFeedback,
)


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def resolve_data_dir(data_dir: str | Path | None = None) -> Path:
    if data_dir:
        return Path(data_dir)
    return Path(os.environ.get("MUSIC_MIX_DATA_DIR", DEFAULT_DATA_DIR))


def seed_workspace_state(
    db: PlaylistDatabase,
    policy: Mapping[str, Any],
    data_dir: Path,
    overwrite_quota: bool = False,
) -> dict[str, Any]:
    """Load sample catalog, exposure history, and indie quota schedule into SQLite WAL."""
    tracks_doc = _load_json(data_dir / "candidate_tracks.json")
    history_doc = _load_json(data_dir / "artist_exposure_history.json")
    quota_doc = _load_json(data_dir / "indie_quota_schedule.json")

    catalog_version = str(tracks_doc.get("catalog_version", "cat-v1"))
    recency_svc = ReleaseRecencyService.from_policy_dict(db, policy)
    windows = [
        TrackReleaseWindow.from_dict(item, catalog_version=catalog_version)
        for item in tracks_doc.get("tracks", [])
    ]
    recency_svc.sync_release_windows(windows, catalog_version=catalog_version)

    spacing_svc = ArtistSpacingService.from_policy_dict(db, policy)
    exposures = [ArtistExposureRecord.from_dict(item) for item in history_doc.get("exposures", [])]
    spacing_svc.seed_exposures(exposures)

    quota_svc = IndieQuotaService.from_policy_dict(db, policy)
    quota_svc.seed_schedule(quota_doc, overwrite=overwrite_quota)

    return {
        "catalog_version": catalog_version,
        "schedule_id": str(quota_doc["schedule_id"]),
        "tracks": tracks_doc.get("tracks", []),
        "quota_schedule": quota_doc,
    }


def run_playlist_pipeline(
    request_payload: Mapping[str, Any],
    tracks: list[dict[str, Any]],
    schedule_id: str,
    db: PlaylistDatabase,
    policy: Mapping[str, Any],
    snapshot_dir: str | Path | None = None,
    catalog_version: str = "cat-v1",
    calibration_svc: ChannelCalibrationService | None = None,
) -> dict[str, Any]:
    """Execute full M1..M7 pipeline for one listener playlist rerank request.

    When ``calibration_svc`` has an active publication, M2 consumes only the published
    per-channel calibration anchors (strict scope); the committed slate records the
    referenced ``calibration_version`` for audit replay.
    """
    affinity_svc = AcousticAffinityService.from_policy_dict(policy)
    debias_svc = SkipRateDebiasService.from_policy_dict(policy)
    recency_svc = ReleaseRecencyService.from_policy_dict(db, policy)
    spacing_svc = ArtistSpacingService.from_policy_dict(db, policy)
    quota_svc = IndieQuotaService.from_policy_dict(db, policy)
    solver_svc = MoodDiversitySolverService.from_policy_dict(policy)
    journal_svc = PlaylistSlateJournalService(
        db=db,
        spacing_service=spacing_svc,
        quota_service=quota_svc,
        snapshot_dir=snapshot_dir,
    )

    request_id = str(request_payload.get("request_id", "req_custom"))
    listener_id = str(request_payload["listener_id"])
    request_ts = str(request_payload["request_ts"])
    target_mood = str(request_payload.get("target_mood", "calm_night"))
    slate_size = int(request_payload.get("slate_size", policy["mood_diversity"]["default_slate_size"]))
    blocked_artists = list(request_payload.get("blocked_artists", []))
    listener_profile = dict(request_payload.get("listener_acoustic_profile", {}))
    positive_labels = list(request_payload.get("positive_labels", []))

    windows = [TrackReleaseWindow.from_dict(item, catalog_version=catalog_version) for item in tracks]
    recency_svc.sync_release_windows(windows, catalog_version=catalog_version)

    calibration_scope: dict[str, Any] = {"calibration_version": 0, "strict_scope": False, "effective_channels": []}
    anchors = None
    strict_scope = False
    if calibration_svc is not None:
        publication = calibration_svc.active_publication()
        if publication is not None:
            anchors = calibration_svc.active_anchors()
            strict_scope = True
            calibration_scope = {
                "calibration_version": publication.calibration_version,
                "strict_scope": True,
                "effective_channels": list(publication.effective_channels),
                "ineffective_channels": list(publication.ineffective_channels),
                "allocatable_pool": publication.allocatable_pool,
            }

    affinity_report = affinity_svc.score_raw_dicts(tracks, listener_profile)
    debias_report = debias_svc.debias_raw_dicts(tracks, anchors=anchors, strict_scope=strict_scope)
    recency_report = recency_svc.evaluate_tracks(query_ts=request_ts, windows=windows)

    spacing_candidates = [
        SpacingCandidateInput(
            track_id=str(item["track_id"]),
            artist_id=str(item["artist_id"]),
            featured_pick=bool(item.get("featured_pick", False)),
        )
        for item in tracks
    ]
    spacing_report = spacing_svc.evaluate_candidates(
        listener_id=listener_id,
        candidates=spacing_candidates,
        blocked_artists=blocked_artists,
    )

    eligible_tiers = [
        (str(item["track_id"]), str(item.get("indie_tier", "catalog")), bool(item.get("is_indie", False)))
        for item in tracks
        if str(item["track_id"]) in set(affinity_report.accepted_ids)
        and str(item["track_id"]) in set(spacing_report.allowed_ids)
    ]
    quota_reservation = quota_svc.reserve_for_slate(
        schedule_id=schedule_id,
        slate_size=slate_size,
        recency_report=recency_report,
        candidate_tiers=eligible_tiers,
    )

    solved_slate = solver_svc.solve_playlist(
        request_id=request_id,
        listener_id=listener_id,
        target_mood=target_mood,
        raw_tracks=tracks,
        affinity_report=affinity_report,
        debias_report=debias_report,
        recency_report=recency_report,
        spacing_report=spacing_report,
        quota_reservation=quota_reservation,
        slate_size=slate_size,
        positive_labels=positive_labels,
    )

    commit_receipt = journal_svc.commit_slate(
        slate=solved_slate,
        request_ts=request_ts,
        catalog_version=recency_report.catalog_version,
        spacing_policy_version=spacing_report.policy_version,
        quota_reservation=quota_reservation,
        calibration_version=int(calibration_scope["calibration_version"]),
    )
    reconciliation = journal_svc.reconcile(schedule_id=schedule_id)

    return {
        "request_id": request_id,
        "listener_id": listener_id,
        "request_ts": request_ts,
        "calibration_scope": calibration_scope,
        "affinity_summary": {
            "accepted": len(affinity_report.accepted_ids),
            "rejected_ood": list(affinity_report.rejected_ood_ids),
        },
        "recency_summary": {
            "playable": len(recency_report.playable_ids),
            "ineligible": list(recency_report.ineligible_ids),
            "new_releases": list(recency_report.new_release_ids),
        },
        "spacing_summary": {
            "allowed": len(spacing_report.allowed_ids),
            "blocked_or_deferred": list(spacing_report.blocked_or_deferred_ids),
            "latest_slot_seq_before": spacing_report.latest_slot_seq,
        },
        "quota_reservation": quota_reservation.to_dict(),
        "solved_slate": solved_slate.to_dict(),
        "commit_receipt": commit_receipt.to_dict(),
        "reconciliation": reconciliation.to_dict(),
    }


def run_demo_scenario(
    db_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run two sequential normal listener requests demonstrating cross-module WAL state propagation."""
    policy = load_mix_policy(policy_path or DEFAULT_POLICY_PATH)
    source_dir = resolve_data_dir(data_dir)
    requests_doc = _load_json(source_dir / "listener_requests.json")

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="music_mix_demo_")
        active_db = Path(temp_ctx.name) / "demo.sqlite3"
        snapshot_dir = Path(temp_ctx.name) / "snapshots"
    else:
        active_db = Path(db_path)
        snapshot_dir = active_db.parent / "snapshots"

    try:
        db = PlaylistDatabase(active_db)
        seeded = seed_workspace_state(db, policy, source_dir, overwrite_quota=True)
        runs = []
        for req in requests_doc.get("requests", []):
            runs.append(
                run_playlist_pipeline(
                    request_payload=req,
                    tracks=seeded["tracks"],
                    schedule_id=seeded["schedule_id"],
                    db=db,
                    policy=policy,
                    snapshot_dir=snapshot_dir,
                    catalog_version=seeded["catalog_version"],
                )
            )
        return {
            "mode": "demo",
            "db_journal_mode": db.journal_mode(),
            "schedule_id": seeded["schedule_id"],
            "runs_completed": len(runs),
            "runs": runs,
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def run_degraded_scenario(
    db_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run degraded stress suite validating all extreme edge cases and TRAP safeguards."""
    policy = load_mix_policy(policy_path or DEFAULT_POLICY_PATH)
    source_dir = resolve_data_dir(data_dir)
    batch = _load_json(source_dir / "degraded_mix_batch.json")

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="music_mix_degraded_")
        active_db = Path(temp_ctx.name) / "degraded.sqlite3"
    else:
        active_db = Path(db_path)

    try:
        db = PlaylistDatabase(active_db)
        affinity_svc = AcousticAffinityService.from_policy_dict(policy)
        debias_svc = SkipRateDebiasService.from_policy_dict(policy)
        recency_svc = ReleaseRecencyService.from_policy_dict(db, policy)
        solver_svc = MoodDiversitySolverService.from_policy_dict(policy)

        neutral_profile = dict(policy["acoustic_affinity"]["corpus_mean"])
        extreme_tracks = [TrackAcousticInput.from_dict(item) for item in batch["extreme_logit_tracks"]]
        affinity_report = affinity_svc.score_batch(extreme_tracks, neutral_profile)

        probe_id = str(batch["batch_invariance_probe"]["target_track_id"])
        probe_size = int(batch["batch_invariance_probe"]["padded_batch_size"])
        probe_track = next(item for item in extreme_tracks if item.track_id == probe_id)
        invariance_check = affinity_svc.check_batch_invariance(
            target=probe_track,
            listener_profile=neutral_profile,
            padded_batch_size=probe_size,
        )

        channel_records = [
            TrackExposureFeedback.from_dict(item) for item in batch["channel_scale_jump_records"]
        ]
        scale_jump_check = debias_svc.verify_scale_jump_invariance(
            records=channel_records,
            base_channel="mobile_base",
            scaled_channel="partner_300x",
        )

        boundary_win = TrackReleaseWindow.from_dict(batch["expired_boundary_track"])
        recency_svc.sync_release_windows([boundary_win], catalog_version="cat-degraded")
        boundary_eval = recency_svc.evaluate_tracks(
            query_ts=str(batch["request_ts"]),
            windows=[boundary_win],
        )

        empty_slice = batch["empty_positive_slice"]
        empty_pos_metrics = solver_svc.evaluate_ranking_slice(
            ranked_ids=list(empty_slice["slate_track_ids"]),
            positive_labels=list(empty_slice["positive_labels"]),
        )
        empty_slate_metrics = solver_svc.evaluate_ranking_slice(ranked_ids=[], positive_labels=["trk_001"])

        return {
            "mode": "degraded",
            "scenario_id": batch["scenario_id"],
            "extreme_logits_and_ood": affinity_report.to_dict(),
            "batch_invariance": invariance_check,
            "channel_scale_jump_300x": scale_jump_check,
            "expired_half_open_boundary": boundary_eval.to_dict(),
            "empty_positive_metrics": empty_pos_metrics,
            "empty_slate_metrics": empty_slate_metrics,
            "all_degraded_guards_ok": (
                "deg_logit_pos" in affinity_report.accepted_ids
                and "deg_ood_noise" in affinity_report.rejected_ood_ids
                and bool(invariance_check["is_invariant"])
                and bool(scale_jump_check["scale_jump_neutralized"])
                and len(boundary_eval.playable_ids) == 0
                and empty_pos_metrics["ndcg_at_k"]["status"] == "EMPTY_POSITIVES"
                and empty_slate_metrics["ndcg_at_k"]["status"] == "EMPTY_SLATE"
            ),
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def run_calibration_scenario(
    db_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> dict[str, Any]:
    """Publish a channel feedback batch, prove idempotent replay and late-sample quarantine,
    then rerank the next playlist strictly against the published calibration scope."""
    policy = load_mix_policy(policy_path or DEFAULT_POLICY_PATH)
    source_dir = resolve_data_dir(data_dir)
    batch_doc = _load_json(source_dir / "channel_feedback_batch.json")

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="music_mix_calibration_")
        active_db = Path(temp_ctx.name) / "calibration.sqlite3"
        snapshot_dir = Path(temp_ctx.name) / "snapshots"
    else:
        active_db = Path(db_path)
        snapshot_dir = active_db.parent / "snapshots"

    try:
        db = PlaylistDatabase(active_db)
        seeded = seed_workspace_state(db, policy, source_dir, overwrite_quota=True)
        calibration_svc = ChannelCalibrationService.from_policy_dict(db, policy)

        batch = ChannelFeedbackBatch.from_dict(dict(batch_doc))
        receipt = calibration_svc.publish_batch(batch)
        replay = calibration_svc.publish_batch(batch)

        late_samples = [
            ChannelFeedbackSample.from_dict(dict(item)) for item in batch_doc.get("late_arrivals_after_publish", [])
        ]
        quarantined = calibration_svc.submit_late_samples(batch.batch_id, late_samples)

        requests_doc = _load_json(source_dir / "listener_requests.json")
        first_request = dict(requests_doc.get("requests", [{}])[0])
        pipeline_run = run_playlist_pipeline(
            request_payload=first_request,
            tracks=seeded["tracks"],
            schedule_id=seeded["schedule_id"],
            db=db,
            policy=policy,
            snapshot_dir=snapshot_dir,
            catalog_version=seeded["catalog_version"],
            calibration_svc=calibration_svc,
        )

        active = calibration_svc.active_publication()
        return {
            "mode": "calibration",
            "db_journal_mode": db.journal_mode(),
            "publish_receipt": receipt.to_dict(),
            "idempotent_replay": {
                "calibration_version": replay.calibration_version,
                "idempotent_replay": replay.idempotent_replay,
                "version_unchanged": replay.calibration_version == receipt.calibration_version,
            },
            "late_samples_quarantined": [item.to_dict() for item in quarantined],
            "pool_status": calibration_svc.pool_status(),
            "active_publication": active.to_dict() if active else None,
            "next_playlist": {
                "calibration_scope": pipeline_run["calibration_scope"],
                "commit_receipt": pipeline_run["commit_receipt"],
                "reconciliation_ok": pipeline_run["reconciliation"]["all_checks_passed"],
            },
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="music_mix_rerank",
        description="Audio playlist reranking CLI with artist spacing, recency curves, and quota conservation.",
    )
    parser.add_argument("--db", default=None, help="Path to SQLite WAL database file")
    parser.add_argument("--data-dir", default=None, help="Directory containing sample JSON datasets")
    parser.add_argument("--policy", default=None, help="Path to music_mix_policy.json")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run normal playlist reranking demo across sample requests")
    sub.add_parser("degraded", help="Run degraded stress batch verifying all TRAP safeguards")
    sub.add_parser("calibration", help="Publish channel feedback calibration and rerank against its scope")

    rerank_p = sub.add_parser("rerank", help="Run reranking for a specific listener")
    rerank_p.add_argument("--listener", default="usr_7781", help="Listener ID")
    rerank_p.add_argument("--request-ts", default="2026-12-04T10:00:00Z", help="UTC ISO-8601 query timestamp")
    rerank_p.add_argument("--target-mood", default="calm_night", help="Target listening mood")
    rerank_p.add_argument("--slate-size", type=int, default=8, help="Desired playlist length")
    rerank_p.add_argument("--blocked-artist", action="append", default=[], help="Blocked artist ID (repeatable)")

    quota_p = sub.add_parser("quota", help="Inspect indie quota conservation and test slot allocation")
    quota_p.add_argument("--schedule", default="indie_q4_week49", help="Indie quota schedule ID")
    quota_p.add_argument("--total-slots", type=int, default=7, help="Integer indie slots to test-allocate")

    journal_p = sub.add_parser("journal", help="Inspect journaled slates and run conservation reconciliation")
    journal_p.add_argument("--schedule", default="indie_q4_week49", help="Indie quota schedule ID")
    journal_p.add_argument("--slate-id", default=None, help="Optional specific slate ID to replay")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    policy = load_mix_policy(args.policy or DEFAULT_POLICY_PATH)
    data_dir = resolve_data_dir(args.data_dir)

    if args.command == "demo":
        result = run_demo_scenario(db_path=args.db, data_dir=data_dir, policy_path=args.policy)
    elif args.command == "degraded":
        result = run_degraded_scenario(db_path=args.db, data_dir=data_dir, policy_path=args.policy)
    elif args.command == "calibration":
        result = run_calibration_scenario(db_path=args.db, data_dir=data_dir, policy_path=args.policy)
    elif args.command == "rerank":
        db_target = Path(args.db) if args.db else Path(os.environ.get("MUSIC_MIX_DB_PATH", "./runtime/music_mix.sqlite3"))
        db = PlaylistDatabase(db_target)
        seeded = seed_workspace_state(db, policy, data_dir, overwrite_quota=False)
        calibration_svc = ChannelCalibrationService.from_policy_dict(db, policy)
        req_payload = {
            "request_id": f"cli_{args.listener}_{args.request_ts}",
            "listener_id": args.listener,
            "request_ts": args.request_ts,
            "target_mood": args.target_mood,
            "slate_size": args.slate_size,
            "blocked_artists": args.blocked_artist or ["art_muted_star"],
            "listener_acoustic_profile": dict(policy["acoustic_affinity"]["corpus_mean"]),
        }
        result = run_playlist_pipeline(
            request_payload=req_payload,
            tracks=seeded["tracks"],
            schedule_id=seeded["schedule_id"],
            db=db,
            policy=policy,
            snapshot_dir=db_target.parent / "snapshots",
            catalog_version=seeded["catalog_version"],
            calibration_svc=calibration_svc,
        )
    elif args.command == "quota":
        db_target = Path(args.db) if args.db else Path(os.environ.get("MUSIC_MIX_DB_PATH", "./runtime/music_mix.sqlite3"))
        db = PlaylistDatabase(db_target)
        seed_workspace_state(db, policy, data_dir, overwrite_quota=False)
        quota_svc = IndieQuotaService.from_policy_dict(db, policy)
        reservation = quota_svc.reserve_for_slate(
            schedule_id=args.schedule,
            slate_size=args.total_slots,
            override_total_slots=args.total_slots,
        )
        audit = quota_svc.audit_conservation(args.schedule)
        result = {
            "mode": "quota",
            "reservation": reservation.to_dict(),
            "conservation": audit.to_dict(),
        }
    elif args.command == "journal":
        db_target = Path(args.db) if args.db else Path(os.environ.get("MUSIC_MIX_DB_PATH", "./runtime/music_mix.sqlite3"))
        db = PlaylistDatabase(db_target)
        seed_workspace_state(db, policy, data_dir, overwrite_quota=False)
        spacing_svc = ArtistSpacingService.from_policy_dict(db, policy)
        quota_svc = IndieQuotaService.from_policy_dict(db, policy)
        journal_svc = PlaylistSlateJournalService(db=db, spacing_service=spacing_svc, quota_service=quota_svc)
        reconciliation = journal_svc.reconcile(args.schedule)
        replay = journal_svc.replay_slate(args.slate_id) if args.slate_id else None
        result = {
            "mode": "journal",
            "reconciliation": reconciliation.to_dict(),
            "recent_slates": journal_svc.list_recent_slates(limit=10),
            "replay": replay.to_dict() if replay else None,
        }
    else:
        parser.error(f"Unsupported command: {args.command}")
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
