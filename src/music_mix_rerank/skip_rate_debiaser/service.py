"""Service facade for position-bias IPS skip debiasing and channel calibration."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Mapping, Sequence

from music_mix_rerank.skip_rate_debiaser.contracts import (
    ChannelCalibrationAnchor,
    ChannelCalibrationSummary,
    DebiasedTrackSignal,
    DebiasReport,
    SkipDebiasPolicy,
    TrackExposureFeedback,
)
from music_mix_rerank.skip_rate_debiaser.ips_calibrator import debias_channel_group


class SkipRateDebiasService:
    """Debiases position-induced skip rates and normalizes heterogeneous channel scales."""

    def __init__(self, policy: SkipDebiasPolicy) -> None:
        self.policy = policy

    @classmethod
    def from_policy_dict(cls, policy_config: Mapping[str, Any]) -> "SkipRateDebiasService":
        section = policy_config.get("skip_debiaser", policy_config)
        return cls(SkipDebiasPolicy.from_dict(dict(section)))

    def debias_batch(
        self,
        records: Sequence[TrackExposureFeedback],
        anchors: Mapping[str, ChannelCalibrationAnchor] | None = None,
        strict_scope: bool = False,
    ) -> DebiasReport:
        """Group feedback by channel, apply IPS debiasing and quantile calibration, and preserve input order.

        When ``anchors`` is provided, channels with a published anchor are calibrated from it.
        With ``strict_scope=True``, channels outside the published scope fall back to a neutral
        anchor (quantile 0.5, smoothing-prior baseline) instead of self-calibrating from
        unverified in-batch feedback.
        """
        if not records:
            return DebiasReport(signals=tuple(), channel_summaries=tuple())

        grouped: dict[str, list[TrackExposureFeedback]] = defaultdict(list)
        for rec in records:
            grouped[rec.channel].append(rec)

        by_track: dict[str, DebiasedTrackSignal] = {}
        summaries: list[ChannelCalibrationSummary] = []

        for channel in sorted(grouped):
            anchor: ChannelCalibrationAnchor | None = None
            if anchors is not None:
                anchor = anchors.get(channel)
                if anchor is None and strict_scope:
                    anchor = ChannelCalibrationAnchor(
                        channel=channel,
                        knots=tuple(),
                        snips_baseline=self.policy.smoothing_prior,
                        version=0,
                    )
            channel_signals, summary = debias_channel_group(channel, grouped[channel], self.policy, anchor=anchor)
            summaries.append(summary)
            for sig in channel_signals:
                by_track[sig.track_id] = sig

        ordered_signals = tuple(by_track[rec.track_id] for rec in records if rec.track_id in by_track)
        return DebiasReport(
            signals=ordered_signals,
            channel_summaries=tuple(summaries),
        )

    def debias_raw_dicts(
        self,
        raw_records: Sequence[Mapping[str, Any]],
        anchors: Mapping[str, ChannelCalibrationAnchor] | None = None,
        strict_scope: bool = False,
    ) -> DebiasReport:
        """Adapter accepting raw JSON records."""
        parsed = [TrackExposureFeedback.from_dict(dict(item)) for item in raw_records]
        return self.debias_batch(parsed, anchors=anchors, strict_scope=strict_scope)

    def verify_scale_jump_invariance(
        self,
        records: Sequence[TrackExposureFeedback],
        base_channel: str,
        scaled_channel: str,
    ) -> dict[str, Any]:
        """Compare calibrated quantile alignment between a baseline channel and a 300x scaled channel."""
        report = self.debias_batch(records)
        base_quantiles = [sig.channel_quantile for sig in report.signals if sig.channel == base_channel]
        scaled_quantiles = [sig.channel_quantile for sig in report.signals if sig.channel == scaled_channel]
        pair_count = min(len(base_quantiles), len(scaled_quantiles))
        diffs = [abs(base_quantiles[idx] - scaled_quantiles[idx]) for idx in range(pair_count)]
        max_diff = max(diffs) if diffs else 0.0
        return {
            "base_channel": base_channel,
            "scaled_channel": scaled_channel,
            "compared_pairs": pair_count,
            "max_quantile_diff": round(max_diff, 12),
            "scale_jump_neutralized": pair_count > 0 and max_diff <= 1e-12,
        }
