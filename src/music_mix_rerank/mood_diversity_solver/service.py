"""Service facade fusing M1..M4 and M6 signals into a mood-coherent, artist-spaced playlist slate."""

from __future__ import annotations

from typing import Any, Collection, Mapping, Sequence

from music_mix_rerank.acoustic_affinity_scorer.contracts import AffinityBatchReport
from music_mix_rerank.artist_spacing_guard.contracts import SpacingBatchReport
from music_mix_rerank.indie_track_uplifter.contracts import QuotaReservation
from music_mix_rerank.mood_diversity_solver.contracts import (
    MoodDiversityPolicy,
    SlateCandidateEnvelope,
    SlateEvaluationSummary,
    SolvedPlaylistSlate,
)
from music_mix_rerank.mood_diversity_solver.slate_optimizer import (
    aggregate_safe_cohort_metrics,
    optimize_playlist_sequence,
    safe_map_at_k,
    safe_ndcg_at_k,
    safe_recall_at_k,
    verify_slate_artist_gap,
)
from music_mix_rerank.release_recency_curve.contracts import RecencyBatchReport
from music_mix_rerank.skip_rate_debiaser.contracts import DebiasReport


class MoodDiversitySolverService:
    """Combines upstream scoring, debiasing, recency, spacing, and quota signals to build the final slate."""

    def __init__(self, policy: MoodDiversityPolicy) -> None:
        self.policy = policy

    @classmethod
    def from_policy_dict(cls, policy_config: Mapping[str, Any]) -> "MoodDiversitySolverService":
        section = policy_config.get("mood_diversity", policy_config)
        spacing_cfg = policy_config.get("artist_spacing", {})
        hard_gap = int(spacing_cfg.get("hard_min_gap", 2))
        return cls(MoodDiversityPolicy.from_dict(dict(section), hard_artist_gap=hard_gap))

    def solve_playlist(
        self,
        request_id: str,
        listener_id: str,
        target_mood: str,
        raw_tracks: Sequence[Mapping[str, Any]],
        affinity_report: AffinityBatchReport,
        debias_report: DebiasReport,
        recency_report: RecencyBatchReport,
        spacing_report: SpacingBatchReport,
        quota_reservation: QuotaReservation,
        slate_size: int | None = None,
        positive_labels: Collection[str] = (),
    ) -> SolvedPlaylistSlate:
        """Filter ineligible tracks, run constrained sliding-window reranking, and compute safe metrics."""
        affinity_map = affinity_report.score_map()
        debias_map = debias_report.signal_map()
        recency_map = recency_report.result_map()
        spacing_map = spacing_report.decision_map()

        envelopes: list[SlateCandidateEnvelope] = []
        filtered_reasons: dict[str, str] = {}

        for raw in raw_tracks:
            track_id = str(raw["track_id"])
            aff = affinity_map.get(track_id)
            rec = recency_map.get(track_id)
            spc = spacing_map.get(track_id)
            deb = debias_map.get(track_id)

            if aff is None or aff.is_ood:
                filtered_reasons[track_id] = aff.rejection_reason if aff else "missing_affinity"
                continue
            if rec is None or not rec.is_playable:
                filtered_reasons[track_id] = rec.status_reason if rec else "missing_release_window"
                continue
            if spc is None or not spc.allowed:
                filtered_reasons[track_id] = spc.winning_rule if spc else "missing_spacing_verdict"
                continue

            features = raw.get("acoustic_features", {})
            envelopes.append(
                SlateCandidateEnvelope(
                    track_id=track_id,
                    title=str(raw.get("title", track_id)),
                    artist_id=str(raw["artist_id"]),
                    genre=str(raw.get("genre", "unknown")),
                    mood=str(raw.get("mood", "neutral")),
                    is_indie=bool(raw.get("is_indie", False)),
                    indie_tier=str(raw.get("indie_tier", "catalog")),
                    tempo_bpm=float(features.get("tempo_bpm", 110.0)),
                    energy=float(features.get("energy", 0.55)),
                    valence=float(features.get("valence", 0.50)),
                    calibrated_affinity=aff.calibrated_affinity,
                    debiased_preference=deb.calibrated_preference if deb else 0.5,
                    recency_boost=rec.recency_boost,
                    spacing_penalty=spc.spacing_penalty,
                    spacing_rule=spc.winning_rule,
                    is_new_release=rec.is_new_release,
                )
            )

        desired_len = slate_size if slate_size is not None else self.policy.default_slate_size
        solved_items, fulfilled_quota, evaluation = optimize_playlist_sequence(
            candidates=envelopes,
            target_mood=target_mood,
            slate_size=desired_len,
            reserved_indie_slots=quota_reservation.slots_by_tier,
            policy=self.policy,
            positive_labels=positive_labels,
        )
        gap_ok = verify_slate_artist_gap(solved_items, self.policy.hard_artist_gap)

        return SolvedPlaylistSlate(
            request_id=request_id,
            listener_id=listener_id,
            target_mood=target_mood,
            items=tuple(solved_items),
            filtered_out_reasons=filtered_reasons,
            indie_slots_reserved=dict(quota_reservation.slots_by_tier),
            indie_slots_fulfilled=fulfilled_quota,
            artist_min_gap_satisfied=gap_ok,
            evaluation=evaluation,
        )

    def evaluate_ranking_slice(
        self,
        ranked_ids: Sequence[str],
        positive_labels: Collection[str],
        k: int | None = None,
    ) -> dict[str, Any]:
        """Directly evaluate a ranked slice using empty-positive safe metrics."""
        cutoff = len(ranked_ids) if k is None else max(0, int(k))
        ndcg = safe_ndcg_at_k(ranked_ids, positive_labels, cutoff)
        recall = safe_recall_at_k(ranked_ids, positive_labels, cutoff)
        ap = safe_map_at_k(ranked_ids, positive_labels, cutoff)
        cohort = aggregate_safe_cohort_metrics([ndcg, recall, ap])
        return {
            "ndcg_at_k": ndcg.to_dict(),
            "recall_at_k": recall.to_dict(),
            "map_at_k": ap.to_dict(),
            "cohort_summary": cohort,
        }
