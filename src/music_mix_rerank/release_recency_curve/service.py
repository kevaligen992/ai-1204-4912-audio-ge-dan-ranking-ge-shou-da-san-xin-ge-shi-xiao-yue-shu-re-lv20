"""SQLite WAL-backed service for release schedule persistence and playability evaluation."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from music_mix_rerank.core.playlist_db import PlaylistDatabase, utc_now_iso
from music_mix_rerank.release_recency_curve.contracts import (
    RecencyBatchReport,
    RecencyPolicy,
    RecencyTrackResult,
    TrackReleaseWindow,
)
from music_mix_rerank.release_recency_curve.recency_engine import evaluate_release_window


class ReleaseRecencyService:
    """Manages persistent track release windows in SQLite WAL and scores recency freshness."""

    def __init__(self, db: PlaylistDatabase, policy: RecencyPolicy) -> None:
        self.db = db
        self.policy = policy

    @classmethod
    def from_policy_dict(
        cls,
        db: PlaylistDatabase,
        policy_config: Mapping[str, Any],
    ) -> "ReleaseRecencyService":
        section = policy_config.get("release_recency", policy_config)
        return cls(db=db, policy=RecencyPolicy.from_dict(dict(section)))

    def sync_release_windows(
        self,
        windows: Sequence[TrackReleaseWindow],
        catalog_version: str | None = None,
    ) -> int:
        """Upsert track release and copyright playability windows into SQLite WAL."""
        now_iso = utc_now_iso()
        with self.db.transaction() as conn:
            for item in windows:
                version = catalog_version or item.catalog_version
                conn.execute(
                    """
                    INSERT INTO release_windows (
                        track_id, artist_id, release_ts, valid_from, valid_until, catalog_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(track_id) DO UPDATE SET
                        artist_id = excluded.artist_id,
                        release_ts = excluded.release_ts,
                        valid_from = excluded.valid_from,
                        valid_until = excluded.valid_until,
                        catalog_version = excluded.catalog_version,
                        updated_at = excluded.updated_at
                    """,
                    (
                        item.track_id,
                        item.artist_id,
                        item.release_ts,
                        item.valid_from,
                        item.valid_until,
                        version,
                        now_iso,
                    ),
                )
        return len(windows)

    def load_windows(self, track_ids: Sequence[str] | None = None) -> list[TrackReleaseWindow]:
        """Fetch persisted release windows from SQLite WAL."""
        conn = self.db.connect()
        try:
            if track_ids:
                placeholders = ",".join("?" for _ in track_ids)
                rows = conn.execute(
                    f"""
                    SELECT track_id, artist_id, release_ts, valid_from, valid_until, catalog_version
                    FROM release_windows
                    WHERE track_id IN ({placeholders})
                    ORDER BY track_id ASC
                    """,
                    tuple(track_ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT track_id, artist_id, release_ts, valid_from, valid_until, catalog_version
                    FROM release_windows
                    ORDER BY track_id ASC
                    """
                ).fetchall()
        finally:
            conn.close()
        return [
            TrackReleaseWindow(
                track_id=str(row["track_id"]),
                artist_id=str(row["artist_id"]),
                release_ts=str(row["release_ts"]),
                valid_from=str(row["valid_from"]),
                valid_until=str(row["valid_until"]),
                catalog_version=str(row["catalog_version"]),
            )
            for row in rows
        ]

    def evaluate_tracks(
        self,
        query_ts: str,
        windows: Sequence[TrackReleaseWindow] | None = None,
        track_ids: Sequence[str] | None = None,
    ) -> RecencyBatchReport:
        """Evaluate playability and recency curves at query_ts from persisted or supplied windows."""
        active_windows = list(windows) if windows is not None else self.load_windows(track_ids)
        results: list[RecencyTrackResult] = []
        playable: list[str] = []
        ineligible: list[str] = []
        new_releases: list[str] = []
        catalog_version = active_windows[0].catalog_version if active_windows else "cat-empty"

        for win in active_windows:
            evaluated = evaluate_release_window(win, query_ts, self.policy)
            results.append(evaluated)
            if evaluated.is_playable:
                playable.append(evaluated.track_id)
                if evaluated.is_new_release:
                    new_releases.append(evaluated.track_id)
            else:
                ineligible.append(evaluated.track_id)

        return RecencyBatchReport(
            query_ts=query_ts,
            catalog_version=catalog_version,
            results=tuple(results),
            playable_ids=tuple(playable),
            ineligible_ids=tuple(ineligible),
            new_release_ids=tuple(new_releases),
        )
