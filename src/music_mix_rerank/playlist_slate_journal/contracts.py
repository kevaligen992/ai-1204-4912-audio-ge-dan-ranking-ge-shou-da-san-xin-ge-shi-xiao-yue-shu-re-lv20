"""Data contracts for playlist slate journal commits, replay records, and conservation reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class JournalCommitReceipt:
    """Confirmation payload returned after committing a solved playlist across WAL tables and JSON audit."""

    slate_id: str
    request_id: str
    listener_id: str
    request_ts: str
    catalog_version: str
    spacing_policy_version: str
    budget_version: int
    total_tracks: int
    indie_tracks: int
    exposures_recorded: int
    quota_conserved: bool
    snapshot_path: str | None = None
    calibration_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "slate_id": self.slate_id,
            "request_id": self.request_id,
            "listener_id": self.listener_id,
            "request_ts": self.request_ts,
            "catalog_version": self.catalog_version,
            "spacing_policy_version": self.spacing_policy_version,
            "budget_version": self.budget_version,
            "calibration_version": self.calibration_version,
            "total_tracks": self.total_tracks,
            "indie_tracks": self.indie_tracks,
            "exposures_recorded": self.exposures_recorded,
            "quota_conserved": self.quota_conserved,
            "snapshot_path": self.snapshot_path,
        }


@dataclass(frozen=True)
class JournalReplayRecord:
    """Reconstructed playlist slate record loaded from SQLite WAL for deterministic audit replay."""

    slate_id: str
    request_id: str
    listener_id: str
    request_ts: str
    catalog_version: str
    spacing_policy_version: str
    budget_version: int
    total_tracks: int
    indie_tracks: int
    reconciled: bool
    items: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    audit_payload: dict[str, Any] = field(default_factory=dict)
    calibration_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "slate_id": self.slate_id,
            "request_id": self.request_id,
            "listener_id": self.listener_id,
            "request_ts": self.request_ts,
            "catalog_version": self.catalog_version,
            "spacing_policy_version": self.spacing_policy_version,
            "budget_version": self.budget_version,
            "calibration_version": self.calibration_version,
            "total_tracks": self.total_tracks,
            "indie_tracks": self.indie_tracks,
            "reconciled": self.reconciled,
            "items": list(self.items),
            "audit_payload": dict(self.audit_payload),
        }


@dataclass(frozen=True)
class JournalReconciliationReport:
    """Cross-table conservation and integrity audit across slate journal, exposures, and indie quota."""

    schedule_id: str
    slate_count: int
    item_count: int
    exposure_count: int
    quota_initial: int
    quota_consumed: int
    quota_remaining: int
    quota_conserved: bool
    item_count_matches_journal: bool
    exposure_count_matches_journal: bool
    all_checks_passed: bool
    discrepancies: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "slate_count": self.slate_count,
            "item_count": self.item_count,
            "exposure_count": self.exposure_count,
            "quota_initial": self.quota_initial,
            "quota_consumed": self.quota_consumed,
            "quota_remaining": self.quota_remaining,
            "quota_conserved": self.quota_conserved,
            "item_count_matches_journal": self.item_count_matches_journal,
            "exposure_count_matches_journal": self.exposure_count_matches_journal,
            "all_checks_passed": self.all_checks_passed,
            "discrepancies": list(self.discrepancies),
        }
