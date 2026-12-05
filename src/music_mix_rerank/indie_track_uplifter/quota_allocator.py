"""Hamilton Largest-Remainder exact Decimal allocator guaranteeing integer slot conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from typing import Mapping, Sequence

from music_mix_rerank.indie_track_uplifter.contracts import IndieTierBudget, QuotaReservation


def compute_target_indie_slots(
    slate_size: int,
    default_ratio: float,
    min_guaranteed: int,
) -> int:
    """Determine integer indie slot target for a playlist slate size."""
    if slate_size <= 0:
        return 0
    proportional = int(Decimal(str(slate_size)) * Decimal(str(default_ratio)))
    desired = max(min_guaranteed, proportional)
    return min(slate_size, desired)


def allocate_largest_remainder(
    total_slots: int,
    weights_by_tier: Mapping[str, float],
    caps_by_tier: Mapping[str, int] | None = None,
) -> tuple[dict[str, int], dict[str, str]]:
    """Allocate exact integer slots summing to min(total_slots, sum(caps)) via Decimal Hamilton method."""
    if total_slots < 0:
        raise ValueError("total_slots must be non-negative")
    tiers = sorted(weights_by_tier.keys())
    allocations = {tier: 0 for tier in tiers}
    last_remainders = {tier: "0" for tier in tiers}
    if not tiers or total_slots == 0:
        return allocations, last_remainders

    caps: dict[str, int] = {}
    for tier in tiers:
        if caps_by_tier is None:
            caps[tier] = total_slots
        else:
            caps[tier] = max(0, int(caps_by_tier.get(tier, 0)))

    total_capacity = sum(caps.values())
    target_total = min(total_slots, total_capacity)
    if target_total == 0:
        return allocations, last_remainders

    remaining_to_assign = target_total
    active_tiers = [tier for tier in tiers if caps[tier] > 0 and Decimal(str(weights_by_tier[tier])) > 0]

    # Fallback to uniform positive weights among uncapped tiers if all configured weights are zero
    if not active_tiers:
        active_tiers = [tier for tier in tiers if caps[tier] > 0]
        effective_weights = {tier: Decimal("1") for tier in active_tiers}
    else:
        effective_weights = {tier: Decimal(str(weights_by_tier[tier])) for tier in active_tiers}

    while remaining_to_assign > 0 and active_tiers:
        weight_sum = sum(effective_weights[tier] for tier in active_tiers)
        if weight_sum <= Decimal("0"):
            break

        quotas: dict[str, Decimal] = {}
        remainders: dict[str, Decimal] = {}
        floors_added = 0

        for tier in active_tiers:
            exact_quota = (Decimal(remaining_to_assign) * effective_weights[tier]) / weight_sum
            quotas[tier] = exact_quota
            floor_val = int(exact_quota.to_integral_value(rounding=ROUND_FLOOR))
            room = caps[tier] - allocations[tier]
            grant = min(floor_val, room)
            allocations[tier] += grant
            floors_added += grant
            remainders[tier] = exact_quota - Decimal(floor_val)
            last_remainders[tier] = format(remainders[tier].normalize(), "f")

        remaining_to_assign -= floors_added
        if remaining_to_assign <= 0:
            break

        # Award leftover slots by largest remainder, tie-breaking deterministically by weight desc then tier_id asc
        candidates = [tier for tier in active_tiers if allocations[tier] < caps[tier]]
        if not candidates:
            break
        candidates.sort(key=lambda t: (-remainders[t], -effective_weights[t], t))

        progressed = False
        for tier in candidates:
            if remaining_to_assign <= 0:
                break
            if allocations[tier] < caps[tier]:
                allocations[tier] += 1
                remaining_to_assign -= 1
                progressed = True

        active_tiers = [tier for tier in active_tiers if allocations[tier] < caps[tier]]
        if not progressed:
            break

    return allocations, last_remainders


def build_quota_reservation(
    schedule_id: str,
    budgets: Sequence[IndieTierBudget],
    requested_total_slots: int,
    available_counts_by_tier: Mapping[str, int] | None = None,
) -> QuotaReservation:
    """Create a conserved QuotaReservation bounded by persistent budgets and eligible track supply."""
    if not budgets:
        return QuotaReservation(
            schedule_id=schedule_id,
            budget_version=0,
            requested_total_slots=requested_total_slots,
            allocated_total_slots=0,
            slots_by_tier={},
            remainders_by_tier={},
            conservation_exact=True,
        )

    weights = {b.tier_id: b.weight for b in budgets}
    caps: dict[str, int] = {}
    for budget in budgets:
        avail = budget.remaining_budget
        if available_counts_by_tier is not None:
            avail = min(avail, max(0, int(available_counts_by_tier.get(budget.tier_id, 0))))
        caps[budget.tier_id] = max(0, avail)

    expected_total = min(max(0, requested_total_slots), sum(caps.values()))
    allocated, remainders = allocate_largest_remainder(
        total_slots=requested_total_slots,
        weights_by_tier=weights,
        caps_by_tier=caps,
    )
    allocated_sum = sum(allocated.values())
    budget_version = max(b.budget_version for b in budgets)

    return QuotaReservation(
        schedule_id=schedule_id,
        budget_version=budget_version,
        requested_total_slots=requested_total_slots,
        allocated_total_slots=allocated_sum,
        slots_by_tier=allocated,
        remainders_by_tier=remainders,
        conservation_exact=(allocated_sum == expected_total),
    )
