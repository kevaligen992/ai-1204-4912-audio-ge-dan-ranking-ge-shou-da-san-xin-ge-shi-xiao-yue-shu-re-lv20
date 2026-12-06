"""IPS propensity estimator and rank-preserving heterogeneous channel quantile calibrator."""

from __future__ import annotations

import bisect
import math
from typing import Sequence

from music_mix_rerank.skip_rate_debiaser.contracts import (
    ChannelCalibrationAnchor,
    ChannelCalibrationSummary,
    DebiasedTrackSignal,
    SkipDebiasPolicy,
    TrackExposureFeedback,
)


def position_propensity(position: int, policy: SkipDebiasPolicy) -> float:
    """Estimate examination propensity at 1-indexed playlist rank with floor clipping."""
    rank = max(1, int(position))
    raw_propensity = 1.0 / (float(rank) ** policy.position_gamma)
    return max(policy.propensity_floor, min(1.0, raw_propensity))


def clipped_ips_weight(propensity: float, policy: SkipDebiasPolicy) -> float:
    """Compute variance-bounded inverse propensity weight."""
    safe_prop = max(policy.propensity_floor, min(1.0, propensity))
    return min(policy.max_ips_weight, 1.0 / safe_prop)


def sanitize_unit_rate(raw_skip_rate: float) -> float:
    """Convert raw skip rate to bounded completion probability in [0.0, 1.0]."""
    if not math.isfinite(raw_skip_rate):
        return 0.5
    clamped_skip = max(0.0, min(1.0, raw_skip_rate))
    return 1.0 - clamped_skip


def empirical_quantile_rank(value: float, sorted_channel_values: Sequence[float]) -> float:
    """Map an arbitrary positive/negative channel signal onto [0, 1] via tie-safe mid-rank CDF."""
    count = len(sorted_channel_values)
    if count <= 1 or not math.isfinite(value):
        return 0.5
    if sorted_channel_values[0] == sorted_channel_values[-1]:
        return 0.5
    low = bisect.bisect_left(sorted_channel_values, value)
    high = bisect.bisect_right(sorted_channel_values, value) - 1
    if high < low:
        # Interpolate if queried out-of-sample between sorted knots
        if low <= 0:
            return 0.0
        if low >= count:
            return 1.0
        left_val = sorted_channel_values[low - 1]
        right_val = sorted_channel_values[low]
        frac = (value - left_val) / max(right_val - left_val, 1e-12)
        return max(0.0, min(1.0, (low - 1 + frac) / (count - 1)))
    mid_rank = 0.5 * (low + high)
    return max(0.0, min(1.0, mid_rank / (count - 1)))


def compute_snips_baseline(
    records: Sequence[TrackExposureFeedback],
    policy: SkipDebiasPolicy,
) -> float:
    """Compute self-normalized IPS mean completion across a channel cohort."""
    weighted_sum = 0.0
    total_weight = 0.0
    for rec in records:
        prop = position_propensity(rec.historical_position, policy)
        weight = clipped_ips_weight(prop, policy)
        completion = sanitize_unit_rate(rec.raw_skip_rate)
        weighted_sum += weight * completion
        total_weight += weight
    if total_weight <= 1e-12:
        return policy.smoothing_prior
    return max(0.0, min(1.0, weighted_sum / total_weight))


def debias_channel_group(
    channel: str,
    records: Sequence[TrackExposureFeedback],
    policy: SkipDebiasPolicy,
    anchor: ChannelCalibrationAnchor | None = None,
) -> tuple[list[DebiasedTrackSignal], ChannelCalibrationSummary]:
    """Debias position exposure and calibrate raw engagement scale for one heterogeneous channel.

    When ``anchor`` is provided, quantile knots and the SNIPS baseline come from the published
    calibration instead of the current (possibly unverified) batch, so reranking only consumes
    reviewed calibration results.
    """
    if anchor is not None:
        finite_raws = sorted(anchor.knots)
        snips_mean = max(0.0, min(1.0, anchor.snips_baseline))
    else:
        finite_raws = sorted(rec.channel_engagement_raw for rec in records if math.isfinite(rec.channel_engagement_raw))
        snips_mean = compute_snips_baseline(records, policy)

    total_ips = 0.0
    weights_by_idx: list[tuple[float, float]] = []
    for rec in records:
        prop = position_propensity(rec.historical_position, policy)
        weight = clipped_ips_weight(prop, policy)
        weights_by_idx.append((prop, weight))
        total_ips += weight

    mean_ips = total_ips / max(len(records), 1)
    outputs: list[DebiasedTrackSignal] = []

    for rec, (prop, weight) in zip(records, weights_by_idx):
        completion = sanitize_unit_rate(rec.raw_skip_rate)
        # Position compensation: deeper positions with high completion receive bounded SNIPS lift
        rel_lift = (weight / max(mean_ips, 1e-6)) - 1.0
        # Shrinkage toward channel SNIPS baseline prevents high-variance spikes at deep ranks
        adjusted = completion + 0.12 * rel_lift * completion
        debiased_comp = max(0.0, min(1.0, 0.85 * adjusted + 0.15 * snips_mean))

        quantile = empirical_quantile_rank(rec.channel_engagement_raw, finite_raws)
        calibrated_pref = max(
            0.0,
            min(1.0, policy.blend_alpha * debiased_comp + (1.0 - policy.blend_alpha) * quantile),
        )
        outputs.append(
            DebiasedTrackSignal(
                track_id=rec.track_id,
                channel=channel,
                historical_position=rec.historical_position,
                propensity=prop,
                ips_weight=weight,
                debiased_completion=debiased_comp,
                channel_quantile=quantile,
                calibrated_preference=calibrated_pref,
            )
        )

    summary = ChannelCalibrationSummary(
        channel=channel,
        sample_count=len(records),
        raw_min=finite_raws[0] if finite_raws else 0.0,
        raw_max=finite_raws[-1] if finite_raws else 0.0,
        snips_completion=snips_mean,
    )
    return outputs, summary
