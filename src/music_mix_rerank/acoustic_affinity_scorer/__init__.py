"""Acoustic feature affinity scoring with LogSumExp stability, OOD rejection, and batch invariance."""

from music_mix_rerank.acoustic_affinity_scorer.contracts import (
    AcousticAffinityPolicy,
    AffinityBatchReport,
    AffinityScoreRecord,
    TrackAcousticInput,
)
from music_mix_rerank.acoustic_affinity_scorer.service import AcousticAffinityService

__all__ = [
    "AcousticAffinityPolicy",
    "AcousticAffinityService",
    "AffinityBatchReport",
    "AffinityScoreRecord",
    "TrackAcousticInput",
]
