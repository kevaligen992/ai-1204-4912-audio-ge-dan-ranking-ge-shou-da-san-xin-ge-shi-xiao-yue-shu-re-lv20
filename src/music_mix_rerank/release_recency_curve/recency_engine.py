"""Half-open copyright interval validation [valid_from, valid_until) and exponential recency decay."""

from __future__ import annotations

import math
from typing import Sequence

from music_mix_rerank.core.playlist_db import parse_utc_epoch
from music_mix_rerank.release_recency_curve.contracts import (
    RecencyPolicy,
    RecencyTrackResult,
    TrackReleaseWindow,
)

SECONDS_PER_DAY = 86400.0


def check_half_open_window(
    query_epoch: float,
    valid_from_epoch: float,
    valid_until_epoch: float,
) -> tuple[bool, str]:
    """Enforce strict half-open membership valid_from <= query < valid_until."""
    if valid_from_epoch >= valid_until_epoch:
        return False, "invalid_window_bounds"
    if query_epoch < valid_from_epoch:
        return False, "not_yet_active"
    if query_epoch >= valid_until_epoch:
        return False, "copyright_expired"
    return True, "active_window"


def compute_exponential_recency_decay(age_days: float, policy: RecencyPolicy) -> tuple[float, float]:
    """Compute bounded half-life recency decay factor and additive freshness boost."""
    if age_days < 0.0 or not math.isfinite(age_days):
        return 0.0, 0.0
    exponent = -age_days / policy.half_life_days
    raw_decay = math.pow(2.0, max(-60.0, exponent))
    bounded_decay = max(policy.catalog_floor, min(1.0, raw_decay))
    boost = policy.fresh_boost_cap * bounded_decay
    return bounded_decay, boost


def evaluate_release_window(
    window: TrackReleaseWindow,
    query_ts: str,
    policy: RecencyPolicy,
) -> RecencyTrackResult:
    """Evaluate a single track release schedule at query_ts using strict half-open boundaries."""
    query_epoch = parse_utc_epoch(query_ts)
    release_epoch = parse_utc_epoch(window.release_ts)
    valid_from_epoch = parse_utc_epoch(window.valid_from)
    valid_until_epoch = parse_utc_epoch(window.valid_until)

    in_window, window_reason = check_half_open_window(query_epoch, valid_from_epoch, valid_until_epoch)
    age_days = (query_epoch - release_epoch) / SECONDS_PER_DAY

    if not in_window:
        return RecencyTrackResult(
            track_id=window.track_id,
            is_playable=False,
            is_new_release=False,
            age_days=age_days,
            decay_factor=0.0,
            recency_boost=0.0,
            status_reason=window_reason,
            catalog_version=window.catalog_version,
        )

    if query_epoch < release_epoch:
        return RecencyTrackResult(
            track_id=window.track_id,
            is_playable=False,
            is_new_release=False,
            age_days=age_days,
            decay_factor=0.0,
            recency_boost=0.0,
            status_reason="pre_release",
            catalog_version=window.catalog_version,
        )

    decay_factor, boost = compute_exponential_recency_decay(age_days, policy)
    is_new = age_days <= policy.new_release_horizon_days
    return RecencyTrackResult(
        track_id=window.track_id,
        is_playable=True,
        is_new_release=is_new,
        age_days=age_days,
        decay_factor=decay_factor,
        recency_boost=boost,
        status_reason="playable_new_release" if is_new else "playable_catalog",
        catalog_version=window.catalog_version,
    )


def verify_adjacent_partition_exclusivity(
    windows: Sequence[TrackReleaseWindow],
    boundary_ts: str,
) -> dict[str, object]:
    """Verify at most one adjacent half-open license segment matches at an exact handoff timestamp."""
    boundary_epoch = parse_utc_epoch(boundary_ts)
    matched: list[str] = []
    for win in windows:
        ok, _ = check_half_open_window(
            boundary_epoch,
            parse_utc_epoch(win.valid_from),
            parse_utc_epoch(win.valid_until),
        )
        if ok:
            matched.append(win.track_id)
    return {
        "boundary_ts": boundary_ts,
        "matched_track_ids": matched,
        "matched_count": len(matched),
        "exclusive_boundary_ok": len(matched) <= 1,
    }
