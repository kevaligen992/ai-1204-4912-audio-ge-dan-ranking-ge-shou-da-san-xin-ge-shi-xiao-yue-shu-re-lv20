"""Explicit priority rule arbitrator for artist blocking, hard gap, featured protection, and soft decay."""

from __future__ import annotations

from typing import Collection, Mapping, Sequence

from music_mix_rerank.artist_spacing_guard.contracts import (
    ArtistExposureRecord,
    ArtistSpacingPolicy,
    RuleTrigger,
    SpacingCandidateInput,
    SpacingDecision,
)


def build_artist_last_slot_index(
    history: Sequence[ArtistExposureRecord],
) -> tuple[int, dict[str, int]]:
    """Extract latest slot sequence and each artist's most recent exposure slot_seq."""
    latest_seq = 0
    last_seen: dict[str, int] = {}
    for entry in history:
        if entry.slot_seq > latest_seq:
            latest_seq = entry.slot_seq
        prev = last_seen.get(entry.artist_id)
        if prev is None or entry.slot_seq > prev:
            last_seen[entry.artist_id] = entry.slot_seq
    return latest_seq, last_seen


def compute_slots_since_last_play(
    artist_id: str,
    next_slot_seq: int,
    artist_last_slot: Mapping[str, int],
) -> int | None:
    """Compute positive slot distance since artist's last exposure (1 = immediately prior slot)."""
    last_seq = artist_last_slot.get(artist_id)
    if last_seq is None:
        return None
    distance = next_slot_seq - last_seq
    return max(1, distance)


def collect_rule_triggers(
    candidate: SpacingCandidateInput,
    blocked_artists: Collection[str],
    slots_since_last: int | None,
    policy: ArtistSpacingPolicy,
    rule_order: Sequence[str] | None = None,
) -> list[RuleTrigger]:
    """Evaluate all spacing rules independently of evaluation order."""
    default_order = (
        "SOFT_SPACING_PENALTY",
        "FEATURED_PROTECT",
        "HARD_ADJACENCY_GUARD",
        "BLOCKED_ARTIST",
        "PASS_CLEAN",
    )
    sequence = tuple(rule_order) if rule_order else default_order
    triggers: list[RuleTrigger] = []

    for rule_name in sequence:
        prio = policy.rule_priorities[rule_name]
        if rule_name == "BLOCKED_ARTIST":
            if candidate.artist_id in blocked_artists:
                triggers.append(
                    RuleTrigger(
                        rule_code="BLOCKED_ARTIST",
                        priority=prio,
                        allow=False,
                        penalty=1.0,
                        detail=f"artist {candidate.artist_id} is on listener blocklist",
                    )
                )
        elif rule_name == "HARD_ADJACENCY_GUARD":
            if slots_since_last is not None and slots_since_last <= policy.hard_min_gap:
                triggers.append(
                    RuleTrigger(
                        rule_code="HARD_ADJACENCY_GUARD",
                        priority=prio,
                        allow=False,
                        penalty=0.85,
                        detail=f"played {slots_since_last} slot(s) ago <= hard_min_gap={policy.hard_min_gap}",
                    )
                )
        elif rule_name == "FEATURED_PROTECT":
            if candidate.featured_pick:
                triggers.append(
                    RuleTrigger(
                        rule_code="FEATURED_PROTECT",
                        priority=prio,
                        allow=True,
                        penalty=0.0,
                        detail="editorial featured pick waives soft spacing penalty",
                    )
                )
        elif rule_name == "SOFT_SPACING_PENALTY":
            if (
                slots_since_last is not None
                and policy.hard_min_gap < slots_since_last <= policy.soft_window_slots
            ):
                steps_past_hard = slots_since_last - policy.hard_min_gap - 1
                penalty = policy.soft_penalty_base * (policy.soft_penalty_decay ** steps_past_hard)
                triggers.append(
                    RuleTrigger(
                        rule_code="SOFT_SPACING_PENALTY",
                        priority=prio,
                        allow=True,
                        penalty=min(0.9, max(0.0, penalty)),
                        detail=f"played {slots_since_last} slot(s) ago within soft window {policy.soft_window_slots}",
                    )
                )
        elif rule_name == "PASS_CLEAN":
            triggers.append(
                RuleTrigger(
                    rule_code="PASS_CLEAN",
                    priority=prio,
                    allow=True,
                    penalty=0.0,
                    detail="default pass without spacing conflict",
                )
            )
    return triggers


def arbitrate_triggers(
    candidate: SpacingCandidateInput,
    triggers: Sequence[RuleTrigger],
    slots_since_last: int | None,
) -> SpacingDecision:
    """Resolve conflicting rules strictly by descending explicit priority, breaking ties by rule_code."""
    if not triggers:
        raise ValueError("At least PASS_CLEAN trigger must be present for arbitration")
    ranked = sorted(triggers, key=lambda item: (-item.priority, item.rule_code))
    winner = ranked[0]
    return SpacingDecision(
        track_id=candidate.track_id,
        artist_id=candidate.artist_id,
        allowed=winner.allow,
        winning_rule=winner.rule_code,
        winning_priority=winner.priority,
        spacing_penalty=winner.penalty,
        slots_since_last_play=slots_since_last,
        triggered_rules=tuple(ranked),
    )


def evaluate_candidate_spacing(
    candidate: SpacingCandidateInput,
    blocked_artists: Collection[str],
    next_slot_seq: int,
    artist_last_slot: Mapping[str, int],
    policy: ArtistSpacingPolicy,
    rule_order: Sequence[str] | None = None,
) -> SpacingDecision:
    """Run full spacing lookup and priority arbitration for a single candidate track."""
    distance = compute_slots_since_last_play(candidate.artist_id, next_slot_seq, artist_last_slot)
    triggers = collect_rule_triggers(
        candidate=candidate,
        blocked_artists=blocked_artists,
        slots_since_last=distance,
        policy=policy,
        rule_order=rule_order,
    )
    return arbitrate_triggers(candidate=candidate, triggers=triggers, slots_since_last=distance)
