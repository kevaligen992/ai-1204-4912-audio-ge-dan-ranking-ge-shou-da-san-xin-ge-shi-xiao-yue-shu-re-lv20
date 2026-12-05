"""Core numerical kernels for LogSumExp stability, OOD detection, and batch-invariant acoustic scoring."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from music_mix_rerank.acoustic_affinity_scorer.contracts import (
    AcousticAffinityPolicy,
    AffinityScoreRecord,
    TrackAcousticInput,
)


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow or underflow."""
    if not logits:
        raise ValueError("LogSumExp requires a non-empty logit sequence")
    for val in logits:
        if not math.isfinite(val):
            raise ValueError(f"Non-finite logit encountered: {val}")
    anchor = max(logits)
    shifted_sum = 0.0
    for val in logits:
        delta = val - anchor
        if delta > -745.0:
            shifted_sum += math.exp(delta)
    return anchor + math.log(shifted_sum)


def stable_temperature_softmax(logits: Sequence[float], temperature: float) -> tuple[float, ...]:
    """Compute temperature-calibrated softmax probabilities via max-shifted LogSumExp."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"Invalid calibration temperature: {temperature}")
    scaled = [val / temperature for val in logits]
    lse = stable_logsumexp(scaled)
    probs = tuple(math.exp(val - lse) if (val - lse) > -745.0 else 0.0 for val in scaled)
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(probs)
        return tuple(uniform for _ in probs)
    return tuple(p / total for p in probs)


def compute_energy_score(logits: Sequence[float], temperature: float) -> float:
    """Compute negative Helmholtz free energy -T * logsumexp(z / T) for OOD calibration."""
    scaled = [val / temperature for val in logits]
    return -temperature * stable_logsumexp(scaled)


def standardize_with_frozen_corpus(
    features: Mapping[str, float],
    policy: AcousticAffinityPolicy,
) -> tuple[tuple[float, ...], float, bool]:
    """Standardize one track strictly against frozen corpus stats for batch invariance."""
    z_values: list[float] = []
    sq_sum = 0.0
    for name in policy.feature_names:
        if name not in features:
            return tuple(), float("inf"), False
        raw_val = features[name]
        if not math.isfinite(raw_val):
            return tuple(), float("inf"), False
        mu = policy.corpus_mean[name]
        sigma = policy.corpus_std[name]
        z_score = (raw_val - mu) / sigma
        z_values.append(z_score)
        sq_sum += z_score * z_score
    rms_distance = math.sqrt(sq_sum / max(len(z_values), 1))
    return tuple(z_values), rms_distance, True


def cosine_profile_affinity(
    track_z: Sequence[float],
    listener_z: Sequence[float],
) -> float:
    """Map cosine similarity between standardized acoustic profiles into [0.0, 1.0]."""
    if not track_z or len(track_z) != len(listener_z):
        return 0.5
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a_val, b_val in zip(track_z, listener_z):
        dot += a_val * b_val
        norm_a += a_val * a_val
        norm_b += b_val * b_val
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom <= 1e-12:
        return 0.5
    cosine = max(-1.0, min(1.0, dot / denom))
    return 0.5 * (cosine + 1.0)


def normalized_head_weights(count: int, policy_weights: Sequence[float]) -> tuple[float, ...]:
    """Align head weighting vector to candidate logit dimensionality."""
    if count <= 0:
        return tuple()
    if len(policy_weights) == count:
        total = sum(policy_weights)
        if total > 0.0:
            return tuple(w / total for w in policy_weights)
    step = 1.0 / count
    return tuple(step for _ in range(count))


def score_single_track(
    item: TrackAcousticInput,
    listener_z: Sequence[float],
    policy: AcousticAffinityPolicy,
) -> AffinityScoreRecord:
    """Score one track completely independently of any batch peers."""
    if not item.head_logits or any(not math.isfinite(val) for val in item.head_logits):
        return AffinityScoreRecord(
            track_id=item.track_id,
            calibrated_affinity=0.0,
            profile_similarity=0.0,
            head_probabilities=tuple(),
            energy_score=float("inf"),
            ood_distance=float("inf"),
            is_ood=True,
            rejection_reason="non_finite_logits",
        )

    track_z, ood_distance, valid_features = standardize_with_frozen_corpus(item.acoustic_features, policy)
    probs = stable_temperature_softmax(item.head_logits, policy.temperature)
    energy = compute_energy_score(item.head_logits, policy.temperature)

    if not valid_features:
        return AffinityScoreRecord(
            track_id=item.track_id,
            calibrated_affinity=0.0,
            profile_similarity=0.0,
            head_probabilities=probs,
            energy_score=energy,
            ood_distance=ood_distance,
            is_ood=True,
            rejection_reason="missing_or_non_finite_features",
        )

    if ood_distance > policy.ood_distance_threshold:
        return AffinityScoreRecord(
            track_id=item.track_id,
            calibrated_affinity=0.0,
            profile_similarity=0.0,
            head_probabilities=probs,
            energy_score=energy,
            ood_distance=ood_distance,
            is_ood=True,
            rejection_reason="acoustic_ood_distance_exceeded",
        )

    weights = normalized_head_weights(len(probs), policy.head_weights)
    weighted_head_prob = sum(p * w for p, w in zip(probs, weights))
    # Map weighted probability relative to uniform baseline into [0, 1]
    uniform = 1.0 / max(len(probs), 1)
    head_signal = max(0.0, min(1.0, 0.5 + 0.85 * (weighted_head_prob - uniform) / max(1.0 - uniform, 1e-6)))
    profile_sim = cosine_profile_affinity(track_z, listener_z)

    # Energy confidence bonus bounded cleanly via tanh on finite scaled anchor
    bounded_energy_conf = 0.5 * (1.0 + math.tanh(-energy / 12.0))
    calibrated = max(0.0, min(1.0, 0.45 * head_signal + 0.40 * profile_sim + 0.15 * bounded_energy_conf))

    return AffinityScoreRecord(
        track_id=item.track_id,
        calibrated_affinity=calibrated,
        profile_similarity=profile_sim,
        head_probabilities=probs,
        energy_score=energy,
        ood_distance=ood_distance,
        is_ood=False,
        rejection_reason="",
    )
