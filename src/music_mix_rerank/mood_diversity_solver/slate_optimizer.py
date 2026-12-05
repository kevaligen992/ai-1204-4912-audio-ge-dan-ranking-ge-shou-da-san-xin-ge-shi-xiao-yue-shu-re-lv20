"""Sliding-window mood coherence optimizer and empty-positive safe ranking metrics."""

from __future__ import annotations

import math
from typing import Collection, Mapping, Sequence

from music_mix_rerank.mood_diversity_solver.contracts import (
    MoodDiversityPolicy,
    SafeMetric,
    SlateCandidateEnvelope,
    SlateEvaluationSummary,
    SolvedPlaylistItem,
)


def compute_transition_coherence(
    candidate: SlateCandidateEnvelope,
    previous: SlateCandidateEnvelope | None,
    target_mood: str,
    policy: MoodDiversityPolicy,
) -> float:
    """Measure tempo, energy, valence, and mood transition smoothness in [0.0, 1.0]."""
    mood_bonus = 0.20 if candidate.mood == target_mood else 0.0
    if previous is None:
        return min(1.0, 0.72 + mood_bonus)

    tempo_delta = abs(candidate.tempo_bpm - previous.tempo_bpm)
    tempo_penalty = min(1.0, tempo_delta / policy.max_tempo_jump_bpm)
    energy_delta = abs(candidate.energy - previous.energy)
    valence_delta = abs(candidate.valence - previous.valence)
    acoustic_jump = 0.50 * tempo_penalty + 0.30 * min(1.0, energy_delta) + 0.20 * min(1.0, valence_delta)
    same_mood_bonus = 0.12 if candidate.mood == previous.mood else 0.0
    return max(0.0, min(1.0, 1.0 - acoustic_jump + same_mood_bonus))


def compute_window_diversity(
    candidate: SlateCandidateEnvelope,
    recent_window: Sequence[SlateCandidateEnvelope],
    policy: MoodDiversityPolicy,
) -> float:
    """Reward distinct genres and moods across the trailing sliding window."""
    if not recent_window:
        return 1.0
    genre_repeats = sum(1 for item in recent_window if item.genre == candidate.genre)
    artist_repeats = sum(1 for item in recent_window if item.artist_id == candidate.artist_id)
    window_len = max(1, len(recent_window))
    penalty = policy.same_genre_window_penalty * (genre_repeats / window_len) + 0.45 * (artist_repeats / window_len)
    return max(0.0, min(1.0, 1.0 - penalty))


def violates_in_slate_artist_gap(
    artist_id: str,
    selected: Sequence[SlateCandidateEnvelope],
    hard_gap: int,
) -> bool:
    """Check whether placing artist_id now violates hard minimum slot spacing inside the slate."""
    if hard_gap <= 0 or not selected:
        return False
    trailing = selected[-hard_gap:]
    return any(item.artist_id == artist_id for item in trailing)


def verify_slate_artist_gap(items: Sequence[SolvedPlaylistItem], hard_gap: int) -> bool:
    """Confirm every pair of identical artists in the final slate has > hard_gap distance."""
    if hard_gap <= 0:
        return True
    last_pos: dict[str, int] = {}
    for item in items:
        prev = last_pos.get(item.artist_id)
        if prev is not None and (item.position - prev) <= hard_gap:
            return False
        last_pos[item.artist_id] = item.position
    return True


def safe_ndcg_at_k(ranked_ids: Sequence[str], positive_ids: Collection[str], k: int) -> SafeMetric:
    """Compute NDCG@K safely without ZeroDivisionError or NaN on empty slate / empty positives."""
    cutoff = max(0, min(k, len(ranked_ids)))
    if cutoff == 0:
        return SafeMetric("ndcg_at_k", None, "EMPTY_SLATE", False, 0.0, 0.0)
    pos_set = set(positive_ids)
    if not pos_set:
        return SafeMetric("ndcg_at_k", None, "EMPTY_POSITIVES", False, 0.0, 0.0)

    dcg = 0.0
    for idx, track_id in enumerate(ranked_ids[:cutoff], start=1):
        if track_id in pos_set:
            dcg += 1.0 / math.log2(idx + 1.0)

    ideal_hits = min(cutoff, len(pos_set))
    idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
    if idcg <= 0.0:
        return SafeMetric("ndcg_at_k", None, "EMPTY_POSITIVES", False, dcg, 0.0)
    return SafeMetric("ndcg_at_k", dcg / idcg, "OK", True, dcg, idcg)


def safe_recall_at_k(ranked_ids: Sequence[str], positive_ids: Collection[str], k: int) -> SafeMetric:
    """Compute Recall@K safely on empty positives or empty slate."""
    cutoff = max(0, min(k, len(ranked_ids)))
    if cutoff == 0:
        return SafeMetric("recall_at_k", None, "EMPTY_SLATE", False, 0.0, 0.0)
    pos_set = set(positive_ids)
    if not pos_set:
        return SafeMetric("recall_at_k", None, "EMPTY_POSITIVES", False, 0.0, 0.0)
    hits = float(sum(1 for track_id in ranked_ids[:cutoff] if track_id in pos_set))
    denom = float(len(pos_set))
    return SafeMetric("recall_at_k", hits / denom, "OK", True, hits, denom)


def safe_map_at_k(ranked_ids: Sequence[str], positive_ids: Collection[str], k: int) -> SafeMetric:
    """Compute MAP@K safely without dividing by zero when positive_ids is empty."""
    cutoff = max(0, min(k, len(ranked_ids)))
    if cutoff == 0:
        return SafeMetric("map_at_k", None, "EMPTY_SLATE", False, 0.0, 0.0)
    pos_set = set(positive_ids)
    if not pos_set:
        return SafeMetric("map_at_k", None, "EMPTY_POSITIVES", False, 0.0, 0.0)

    hits = 0
    prec_sum = 0.0
    for idx, track_id in enumerate(ranked_ids[:cutoff], start=1):
        if track_id in pos_set:
            hits += 1
            prec_sum += hits / float(idx)
    denom = float(min(len(pos_set), cutoff))
    return SafeMetric("map_at_k", prec_sum / denom, "OK", True, prec_sum, denom)


def safe_intra_list_diversity(items: Sequence[SolvedPlaylistItem]) -> SafeMetric:
    """Compute pairwise genre/artist diversity over the final slate safely for 0 or 1 items."""
    count = len(items)
    if count == 0:
        return SafeMetric("intra_list_diversity", None, "EMPTY_SLATE", False, 0.0, 0.0)
    if count == 1:
        return SafeMetric("intra_list_diversity", 1.0, "SINGLE_ITEM", True, 1.0, 1.0)
    pairs = 0
    dissimilar = 0.0
    for i in range(count):
        for j in range(i + 1, count):
            pairs += 1
            genre_diff = 1.0 if items[i].genre != items[j].genre else 0.0
            artist_diff = 1.0 if items[i].artist_id != items[j].artist_id else 0.0
            dissimilar += 0.65 * genre_diff + 0.35 * artist_diff
    return SafeMetric("intra_list_diversity", dissimilar / float(pairs), "OK", True, dissimilar, float(pairs))


def aggregate_safe_cohort_metrics(metrics: Sequence[SafeMetric]) -> dict[str, object]:
    """Average only evaluable metrics while counting skipped empty-positive / empty-slate slices."""
    valid_vals = [m.value for m in metrics if m.evaluable and m.value is not None and math.isfinite(m.value)]
    skipped = len(metrics) - len(valid_vals)
    if not valid_vals:
        return {
            "mean": None,
            "evaluable_count": 0,
            "skipped_count": skipped,
            "status": "NO_EVALUABLE_SLICES",
        }
    return {
        "mean": round(sum(valid_vals) / len(valid_vals), 6),
        "evaluable_count": len(valid_vals),
        "skipped_count": skipped,
        "status": "OK",
    }


def optimize_playlist_sequence(
    candidates: Sequence[SlateCandidateEnvelope],
    target_mood: str,
    slate_size: int,
    reserved_indie_slots: Mapping[str, int],
    policy: MoodDiversityPolicy,
    positive_labels: Collection[str] = (),
) -> tuple[list[SolvedPlaylistItem], dict[str, int], SlateEvaluationSummary]:
    """Greedy sequential solver balancing relevance, mood coherence, diversity, artist spacing, and indie quotas."""
    pool = list(candidates)
    selected_envelopes: list[SlateCandidateEnvelope] = []
    solved_items: list[SolvedPlaylistItem] = []
    remaining_quota = {tier: max(0, int(cnt)) for tier, cnt in reserved_indie_slots.items()}
    fulfilled_quota = {tier: 0 for tier in remaining_quota}
    coherence_scores: list[float] = []

    target_count = max(0, min(slate_size, len(pool)))

    for pos in range(target_count):
        slots_left = target_count - pos
        total_unfulfilled_indie = sum(remaining_quota.values())

        feasible = [
            cand for cand in pool
            if not violates_in_slate_artist_gap(cand.artist_id, selected_envelopes, policy.hard_artist_gap)
        ]
        if not feasible:
            break

        # If remaining slots must be dedicated to fulfill reserved indie tiers, restrict to quota-bearing candidates
        quota_candidates = [
            cand for cand in feasible
            if cand.is_indie and remaining_quota.get(cand.indie_tier, 0) > 0
        ]
        must_fill_quota = bool(quota_candidates) and (total_unfulfilled_indie >= slots_left)
        scoring_pool = quota_candidates if must_fill_quota else feasible

        prev_env = selected_envelopes[-1] if selected_envelopes else None
        recent_window = selected_envelopes[-policy.window_size :]

        best_candidate: SlateCandidateEnvelope | None = None
        best_tuple: tuple[float, float, str] | None = None
        best_metrics = (0.0, 0.0, 0.0, False)

        for cand in scoring_pool:
            coherence = compute_transition_coherence(cand, prev_env, target_mood, policy)
            diversity = compute_window_diversity(cand, recent_window, policy)
            fills_quota = cand.is_indie and remaining_quota.get(cand.indie_tier, 0) > 0
            quota_bonus = 0.24 if fills_quota else 0.0
            final_score = (
                policy.relevance_weight * cand.base_relevance
                + policy.coherence_weight * coherence
                + policy.diversity_weight * diversity
                + quota_bonus
            )
            rank_key = (final_score, cand.base_relevance, cand.track_id)
            if best_tuple is None or rank_key > best_tuple:
                best_tuple = rank_key
                best_candidate = cand
                best_metrics = (coherence, diversity, final_score, fills_quota)

        if best_candidate is None:
            break

        coherence, diversity, final_score, fills_quota = best_metrics
        pool.remove(best_candidate)
        selected_envelopes.append(best_candidate)
        coherence_scores.append(coherence)

        if fills_quota:
            remaining_quota[best_candidate.indie_tier] -= 1
            fulfilled_quota[best_candidate.indie_tier] = fulfilled_quota.get(best_candidate.indie_tier, 0) + 1

        solved_items.append(
            SolvedPlaylistItem(
                position=pos + 1,
                track_id=best_candidate.track_id,
                title=best_candidate.title,
                artist_id=best_candidate.artist_id,
                genre=best_candidate.genre,
                mood=best_candidate.mood,
                is_indie=best_candidate.is_indie,
                indie_tier=best_candidate.indie_tier,
                is_new_release=best_candidate.is_new_release,
                base_relevance=best_candidate.base_relevance,
                coherence_score=coherence,
                diversity_score=diversity,
                final_score=final_score,
                spacing_rule=best_candidate.spacing_rule,
                quota_filled=fills_quota,
            )
        )

    ranked_ids = [item.track_id for item in solved_items]
    eval_k = max(1, len(ranked_ids))
    evaluation = SlateEvaluationSummary(
        ndcg_at_k=safe_ndcg_at_k(ranked_ids, positive_labels, eval_k),
        recall_at_k=safe_recall_at_k(ranked_ids, positive_labels, eval_k),
        map_at_k=safe_map_at_k(ranked_ids, positive_labels, eval_k),
        intra_list_diversity=safe_intra_list_diversity(solved_items),
        mean_transition_coherence=(sum(coherence_scores) / len(coherence_scores)) if coherence_scores else 0.0,
    )
    return solved_items, fulfilled_quota, evaluation
