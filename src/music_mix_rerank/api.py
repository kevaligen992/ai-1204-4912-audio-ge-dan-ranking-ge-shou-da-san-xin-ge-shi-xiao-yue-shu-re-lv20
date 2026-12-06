"""Stdlib ThreadingHTTPServer HTTP API and pure dispatch router for music_mix_rerank."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from music_mix_rerank import __version__
from music_mix_rerank.acoustic_affinity_scorer import AcousticAffinityService
from music_mix_rerank.artist_spacing_guard import ArtistSpacingService
from music_mix_rerank.channel_calibration_registry import (
    ChannelCalibrationService,
    ChannelFeedbackSample,
)
from music_mix_rerank.cli import (
    resolve_data_dir,
    run_calibration_scenario,
    run_degraded_scenario,
    run_demo_scenario,
    run_playlist_pipeline,
    seed_workspace_state,
)
from music_mix_rerank.core.playlist_db import (
    DEFAULT_POLICY_PATH,
    PlaylistDatabase,
    load_mix_policy,
)
from music_mix_rerank.indie_track_uplifter import IndieQuotaService
from music_mix_rerank.playlist_slate_journal import PlaylistSlateJournalService
from music_mix_rerank.skip_rate_debiaser import SkipRateDebiasService

ROUTE_TABLE: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service health and SQLite WAL readiness probe"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "GET", "path": "/api/v1/demo", "summary": "Run full demo rerank workflow"},
    {"method": "GET", "path": "/api/v1/degraded", "summary": "Run degraded stress batch verifying all TRAP safeguards"},
    {"method": "GET", "path": "/api/v1/calibration/demo", "summary": "Run calibration publish, idempotent replay, and scoped rerank demo"},
    {"method": "POST", "path": "/api/v1/rerank", "summary": "Execute M1..M7 reranking and persist committed playlist"},
    {"method": "POST", "path": "/api/v1/score/affinity", "summary": "Run M1 acoustic affinity scoring and OOD filtering"},
    {"method": "POST", "path": "/api/v1/debias/skip", "summary": "Run M2 IPS debiasing and channel quantile calibration"},
    {"method": "GET", "path": "/api/v1/quota/status", "summary": "Inspect M6 indie quota budgets and conservation"},
    {"method": "POST", "path": "/api/v1/quota/allocate", "summary": "Compute M6 Largest-Remainder slot allocation"},
    {"method": "GET", "path": "/api/v1/journal/reconcile", "summary": "Run M7 journal conservation audit and recent list"},
    {"method": "POST", "path": "/api/v1/calibration/publish", "summary": "Publish a sealed channel feedback batch with idempotent receipt"},
    {"method": "POST", "path": "/api/v1/calibration/late-samples", "summary": "Quarantine late-arriving channel samples without mutating published state"},
    {"method": "GET", "path": "/api/v1/calibration/active", "summary": "Inspect the active calibration scope and uplift slot pool"},
)


def _default_db_path(db_path: str | Path | None) -> Path:
    if db_path is not None:
        return Path(db_path)
    return Path(os.environ.get("MUSIC_MIX_DB_PATH", "./runtime/music_mix.sqlite3"))


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    db_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP request dispatcher enabling direct unit testing without opening sockets."""
    verb = method.upper()
    parsed = urlparse(path)
    route = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    body = payload if isinstance(payload, dict) else {}

    policy = load_mix_policy(policy_path or DEFAULT_POLICY_PATH)
    source_dir = resolve_data_dir(data_dir)
    active_db_path = _default_db_path(db_path)

    try:
        if verb == "GET" and route == "/healthz":
            db = PlaylistDatabase(active_db_path)
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "music_mix_rerank",
                "version": __version__,
                "db_mode": db.journal_mode(),
                "policy_version": policy.get("policy_version", "unknown"),
            }

        if verb == "GET" and route == "/routes":
            return HTTPStatus.OK, {
                "service": "music_mix_rerank",
                "route_count": len(ROUTE_TABLE),
                "routes": list(ROUTE_TABLE),
            }

        if verb == "GET" and route == "/api/v1/demo":
            return HTTPStatus.OK, run_demo_scenario(
                db_path=None,
                data_dir=source_dir,
                policy_path=policy_path,
            )

        if verb == "GET" and route == "/api/v1/degraded":
            return HTTPStatus.OK, run_degraded_scenario(
                db_path=None,
                data_dir=source_dir,
                policy_path=policy_path,
            )

        if verb == "GET" and route == "/api/v1/calibration/demo":
            return HTTPStatus.OK, run_calibration_scenario(
                db_path=None,
                data_dir=source_dir,
                policy_path=policy_path,
            )

        if verb == "POST" and route == "/api/v1/calibration/publish":
            db = PlaylistDatabase(active_db_path)
            calibration_svc = ChannelCalibrationService.from_policy_dict(db, policy)
            receipt = calibration_svc.publish_batch_dict(body)
            return HTTPStatus.OK, receipt.to_dict()

        if verb == "POST" and route == "/api/v1/calibration/late-samples":
            db = PlaylistDatabase(active_db_path)
            calibration_svc = ChannelCalibrationService.from_policy_dict(db, policy)
            batch_id = str(body.get("batch_id", ""))
            samples = [ChannelFeedbackSample.from_dict(dict(item)) for item in body.get("samples", [])]
            quarantined = calibration_svc.submit_late_samples(batch_id, samples)
            return HTTPStatus.OK, {
                "batch_id": batch_id,
                "quarantined_count": len(quarantined),
                "quarantined": [item.to_dict() for item in quarantined],
            }

        if verb == "GET" and route == "/api/v1/calibration/active":
            db = PlaylistDatabase(active_db_path)
            calibration_svc = ChannelCalibrationService.from_policy_dict(db, policy)
            active = calibration_svc.active_publication()
            return HTTPStatus.OK, {
                "active_publication": active.to_dict() if active else None,
                "pool_status": calibration_svc.pool_status(),
                "quarantine": calibration_svc.quarantine_list(),
            }

        if verb == "POST" and route == "/api/v1/score/affinity":
            tracks = body.get("tracks", [])
            profile = body.get("listener_acoustic_profile", policy["acoustic_affinity"]["corpus_mean"])
            svc = AcousticAffinityService.from_policy_dict(policy)
            report = svc.score_raw_dicts(tracks, profile)
            return HTTPStatus.OK, report.to_dict()

        if verb == "POST" and route == "/api/v1/debias/skip":
            records = body.get("records", [])
            svc = SkipRateDebiasService.from_policy_dict(policy)
            report = svc.debias_raw_dicts(records)
            return HTTPStatus.OK, report.to_dict()

        if verb == "GET" and route == "/api/v1/quota/status":
            db = PlaylistDatabase(active_db_path)
            seeded = seed_workspace_state(db, policy, source_dir, overwrite_quota=False)
            schedule_id = query.get("schedule_id", [seeded["schedule_id"]])[0]
            quota_svc = IndieQuotaService.from_policy_dict(db, policy)
            return HTTPStatus.OK, quota_svc.audit_conservation(schedule_id).to_dict()

        if verb == "POST" and route == "/api/v1/quota/allocate":
            db = PlaylistDatabase(active_db_path)
            seeded = seed_workspace_state(db, policy, source_dir, overwrite_quota=False)
            schedule_id = str(body.get("schedule_id", seeded["schedule_id"]))
            total_slots = int(body.get("total_slots", 5))
            quota_svc = IndieQuotaService.from_policy_dict(db, policy)
            reservation = quota_svc.reserve_for_slate(
                schedule_id=schedule_id,
                slate_size=total_slots,
                override_total_slots=total_slots,
            )
            return HTTPStatus.OK, reservation.to_dict()

        if verb == "POST" and route == "/api/v1/rerank":
            db = PlaylistDatabase(active_db_path)
            seeded = seed_workspace_state(db, policy, source_dir, overwrite_quota=False)
            tracks = body.get("tracks") or seeded["tracks"]
            schedule_id = str(body.get("schedule_id", seeded["schedule_id"]))
            calibration_svc = ChannelCalibrationService.from_policy_dict(db, policy)
            req_payload = {
                "request_id": body.get("request_id", "api_rerank"),
                "listener_id": body.get("listener_id", "usr_7781"),
                "request_ts": body.get("request_ts", "2026-12-04T10:00:00Z"),
                "target_mood": body.get("target_mood", "calm_night"),
                "slate_size": int(body.get("slate_size", 8)),
                "blocked_artists": body.get("blocked_artists", ["art_muted_star"]),
                "listener_acoustic_profile": body.get(
                    "listener_acoustic_profile",
                    policy["acoustic_affinity"]["corpus_mean"],
                ),
                "positive_labels": body.get("positive_labels", []),
            }
            result = run_playlist_pipeline(
                request_payload=req_payload,
                tracks=tracks,
                schedule_id=schedule_id,
                db=db,
                policy=policy,
                snapshot_dir=active_db_path.parent / "snapshots",
                catalog_version=seeded["catalog_version"],
                calibration_svc=calibration_svc,
            )
            return HTTPStatus.OK, result

        if verb == "GET" and route == "/api/v1/journal/reconcile":
            db = PlaylistDatabase(active_db_path)
            seeded = seed_workspace_state(db, policy, source_dir, overwrite_quota=False)
            schedule_id = query.get("schedule_id", [seeded["schedule_id"]])[0]
            slate_id = query.get("slate_id", [None])[0]
            spacing_svc = ArtistSpacingService.from_policy_dict(db, policy)
            quota_svc = IndieQuotaService.from_policy_dict(db, policy)
            journal_svc = PlaylistSlateJournalService(
                db=db,
                spacing_service=spacing_svc,
                quota_service=quota_svc,
            )
            reconcile = journal_svc.reconcile(schedule_id)
            replay = journal_svc.replay_slate(slate_id) if slate_id else None
            return HTTPStatus.OK, {
                "reconciliation": reconcile.to_dict(),
                "recent_slates": journal_svc.list_recent_slates(limit=10),
                "replay": replay.to_dict() if replay else None,
            }

        return HTTPStatus.NOT_FOUND, {"error": "route_not_found", "method": verb, "path": route}
    except (ValueError, KeyError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "detail": str(exc)}


class MusicMixRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler backed by pure dispatch()."""

    db_path: Path | None = None
    data_dir: Path | None = None
    policy_path: Path | None = None

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object")
        return data

    def do_GET(self) -> None:
        status, body = dispatch(
            "GET",
            self.path,
            None,
            db_path=self.db_path,
            data_dir=self.data_dir,
            policy_path=self.policy_path,
        )
        self._send_json(status, body)

    def do_POST(self) -> None:
        try:
            payload = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json", "detail": str(exc)})
            return
        status, body = dispatch(
            "POST",
            self.path,
            payload,
            db_path=self.db_path,
            data_dir=self.data_dir,
            policy_path=self.policy_path,
        )
        self._send_json(status, body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a configured ThreadingHTTPServer for music_mix_rerank."""
    handler_cls = type(
        "ConfiguredMusicMixHandler",
        (MusicMixRequestHandler,),
        {
            "db_path": Path(db_path) if db_path else None,
            "data_dir": Path(data_dir) if data_dir else None,
            "policy_path": Path(policy_path) if policy_path else None,
        },
    )
    return ThreadingHTTPServer((host, port), handler_cls)


def main() -> None:
    host = os.environ.get("MUSIC_MIX_HOST", "0.0.0.0")
    port = int(os.environ.get("MUSIC_MIX_PORT", "8000"))
    server = create_server(host=host, port=port)
    print(f"music_mix_rerank API listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
