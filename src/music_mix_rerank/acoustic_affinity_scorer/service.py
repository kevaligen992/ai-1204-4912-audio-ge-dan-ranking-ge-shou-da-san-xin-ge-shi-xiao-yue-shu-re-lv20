"""Service facade for batch-invariant acoustic affinity scoring and OOD filtering."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from music_mix_rerank.acoustic_affinity_scorer.affinity_engine import (
    score_single_track,
    standardize_with_frozen_corpus,
)
from music_mix_rerank.acoustic_affinity_scorer.contracts import (
    AcousticAffinityPolicy,
    AffinityBatchReport,
    AffinityScoreRecord,
    TrackAcousticInput,
)


class AcousticAffinityService:
    """Stateless acoustic scoring service enforcing numerical stability, OOD rejection, and batch invariance."""

    def __init__(self, policy: AcousticAffinityPolicy) -> None:
        self.policy = policy

    @classmethod
    def from_policy_dict(cls, policy_config: Mapping[str, Any]) -> "AcousticAffinityService":
        section = policy_config.get("acoustic_affinity", policy_config)
        return cls(AcousticAffinityPolicy.from_dict(dict(section)))

    def score_batch(
        self,
        tracks: Sequence[TrackAcousticInput],
        listener_profile: Mapping[str, float],
    ) -> AffinityBatchReport:
        """Score a candidate track batch while ignoring padding entries and preserving batch invariance."""
        listener_z, _, valid_listener = standardize_with_frozen_corpus(listener_profile, self.policy)
        if not valid_listener:
            listener_z = tuple(0.0 for _ in self.policy.feature_names)

        records: list[AffinityScoreRecord] = []
        accepted: list[str] = []
        rejected: list[str] = []
        padding_skipped = 0

        for item in tracks:
            if item.is_padding:
                padding_skipped += 1
                continue
            record = score_single_track(item, listener_z, self.policy)
            records.append(record)
            if record.is_ood:
                rejected.append(record.track_id)
            else:
                accepted.append(record.track_id)

        return AffinityBatchReport(
            records=tuple(records),
            accepted_ids=tuple(accepted),
            rejected_ood_ids=tuple(rejected),
            padding_skipped=padding_skipped,
            temperature=self.policy.temperature,
        )

    def score_raw_dicts(
        self,
        raw_tracks: Sequence[Mapping[str, Any]],
        listener_profile: Mapping[str, float],
    ) -> AffinityBatchReport:
        """Convenience adapter accepting raw JSON track dictionaries."""
        inputs = [TrackAcousticInput.from_dict(dict(item)) for item in raw_tracks]
        return self.score_batch(inputs, listener_profile)

    def check_batch_invariance(
        self,
        target: TrackAcousticInput,
        listener_profile: Mapping[str, float],
        padded_batch_size: int = 6,
    ) -> dict[str, Any]:
        """Verify batch=1 vs padded batch=N produces bit-stable identical calibrated affinity."""
        single_report = self.score_batch([target], listener_profile)
        single_rec = single_report.records[0]

        padded_batch: list[TrackAcousticInput] = [target]
        for idx in range(max(1, padded_batch_size) - 1):
            padded_batch.append(
                TrackAcousticInput(
                    track_id=f"pad_dummy_{idx}",
                    acoustic_features={k: self.policy.corpus_mean[k] + (idx + 1) * 5.0 for k in self.policy.feature_names},
                    head_logits=(100.0 * (idx + 1), -50.0, 12.0),
                    is_padding=True,
                )
            )
        padded_report = self.score_batch(padded_batch, listener_profile)
        padded_rec = padded_report.score_map()[target.track_id]
        max_diff = abs(single_rec.calibrated_affinity - padded_rec.calibrated_affinity)
        return {
            "track_id": target.track_id,
            "single_score": single_rec.calibrated_affinity,
            "padded_score": padded_rec.calibrated_affinity,
            "padded_batch_size": len(padded_batch),
            "padding_skipped": padded_report.padding_skipped,
            "max_abs_diff": max_diff,
            "is_invariant": max_diff <= 1e-12,
        }
