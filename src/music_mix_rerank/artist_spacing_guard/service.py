"""SQLite WAL-backed service for artist exposure history and spacing rule arbitration."""

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from music_mix_rerank.artist_spacing_guard.contracts import (
    ArtistExposureRecord,
    ArtistSpacingPolicy,
    SpacingBatchReport,
    SpacingCandidateInput,
    SpacingDecision,
)
from music_mix_rerank.artist_spacing_guard.spacing_arbitrator import (
    build_artist_last_slot_index,
    evaluate_candidate_spacing,
)
from music_mix_rerank.core.playlist_db import PlaylistDatabase


class ArtistSpacingService:
    """Persists listener artist exposure windows in SQLite WAL and arbitrates spacing rules."""

    def __init__(self, db: PlaylistDatabase, policy: ArtistSpacingPolicy) -> None:
        self.db = db
        self.policy = policy

    @classmethod
    def from_policy_dict(
        cls,
        db: PlaylistDatabase,
        policy_config: Mapping[str, Any],
    ) -> "ArtistSpacingService":
        section = policy_config.get("artist_spacing", policy_config)
        version = str(policy_config.get("policy_version", "spacing-v1"))
        return cls(db=db, policy=ArtistSpacingPolicy.from_dict(dict(section), policy_version=version))

    def seed_exposures(self, records: Sequence[ArtistExposureRecord]) -> int:
        """Seed initial exposure history when the listener has no existing records yet."""
        if not records:
            return 0
        inserted = 0
        with self.db.transaction() as conn:
            for rec in records:
                existing = conn.execute(
                    """
                    SELECT 1 FROM artist_exposures
                    WHERE listener_id = ? AND slot_seq = ? AND track_id = ?
                    """,
                    (rec.listener_id, rec.slot_seq, rec.track_id),
                ).fetchone()
                if existing is not None:
                    continue
                conn.execute(
                    """
                    INSERT INTO artist_exposures (
                        listener_id, artist_id, track_id, slot_seq, played_at, slate_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.listener_id,
                        rec.artist_id,
                        rec.track_id,
                        rec.slot_seq,
                        rec.played_at,
                        rec.slate_id,
                    ),
                )
                inserted += 1
        return inserted

    def load_recent_exposures(
        self,
        listener_id: str,
        limit: int = 50,
    ) -> list[ArtistExposureRecord]:
        """Load recent artist play records ordered ascending by slot_seq."""
        conn = self.db.connect()
        try:
            rows = conn.execute(
                """
                SELECT listener_id, artist_id, track_id, slot_seq, played_at, slate_id
                FROM artist_exposures
                WHERE listener_id = ?
                ORDER BY slot_seq DESC
                LIMIT ?
                """,
                (listener_id, max(1, limit)),
            ).fetchall()
        finally:
            conn.close()
        parsed = [
            ArtistExposureRecord(
                listener_id=str(row["listener_id"]),
                artist_id=str(row["artist_id"]),
                track_id=str(row["track_id"]),
                slot_seq=int(row["slot_seq"]),
                played_at=str(row["played_at"]),
                slate_id=str(row["slate_id"]),
            )
            for row in rows
        ]
        parsed.reverse()
        return parsed

    def evaluate_candidates(
        self,
        listener_id: str,
        candidates: Sequence[SpacingCandidateInput],
        blocked_artists: Collection[str],
        rule_order: Sequence[str] | None = None,
    ) -> SpacingBatchReport:
        """Arbitrate spacing rules for all candidates against persisted WAL exposure history."""
        history = self.load_recent_exposures(listener_id)
        latest_seq, artist_last_slot = build_artist_last_slot_index(history)
        next_slot_seq = latest_seq + 1
        blocked_set = set(blocked_artists)

        decisions: list[SpacingDecision] = []
        allowed_ids: list[str] = []
        rejected_ids: list[str] = []

        for item in candidates:
            verdict = evaluate_candidate_spacing(
                candidate=item,
                blocked_artists=blocked_set,
                next_slot_seq=next_slot_seq,
                artist_last_slot=artist_last_slot,
                policy=self.policy,
                rule_order=rule_order,
            )
            decisions.append(verdict)
            if verdict.allowed:
                allowed_ids.append(verdict.track_id)
            else:
                rejected_ids.append(verdict.track_id)

        return SpacingBatchReport(
            listener_id=listener_id,
            policy_version=self.policy.policy_version,
            latest_slot_seq=latest_seq,
            decisions=tuple(decisions),
            allowed_ids=tuple(allowed_ids),
            blocked_or_deferred_ids=tuple(rejected_ids),
        )

    def record_committed_slate_exposures(
        self,
        listener_id: str,
        slate_id: str,
        played_items: Sequence[tuple[str, str]],
        played_at: str,
    ) -> int:
        """Append committed slate (artist_id, track_id) plays into SQLite WAL advancing slot_seq."""
        if not played_items:
            return 0
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(slot_seq), 0) AS max_seq FROM artist_exposures WHERE listener_id = ?",
                (listener_id,),
            ).fetchone()
            current_seq = int(row["max_seq"]) if row else 0
            for artist_id, track_id in played_items:
                current_seq += 1
                conn.execute(
                    """
                    INSERT INTO artist_exposures (
                        listener_id, artist_id, track_id, slot_seq, played_at, slate_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (listener_id, artist_id, track_id, current_seq, played_at, slate_id),
                )
        return len(played_items)
