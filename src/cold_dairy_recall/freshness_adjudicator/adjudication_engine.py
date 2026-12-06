"""Pure freshness/depth adjudication engine for M8 restock position ranking.

The engine is deterministic and side-effect free: it consumes M5 debiased
items plus M4 surviving lot facts and returns the final ordered positions.

Ranking policy (all constraints from the replenishment rule brief):

* Baseline order is the M5 position-debiased order (``DebiasedRestockItem``).
* A lot whose redline headroom ``remaining_hours - category_redline_hours``
  is inside ``near_expiry_band_hours`` is a near-expiry batch.  Its redline
  proximity in ``[0, 1]`` grants an integer forward-shift budget
  ``floor(proximity * max_forward_slots)`` -- the closer to the category
  redline, the larger the *bounded* shift; the budget is never larger than
  ``max_forward_slots`` positions.
* The bounded shift is realized through an adjusted rank key
  ``base_rank - urgency_shift_slots`` with baseline rank as the tie-break,
  so a near batch can never overtake more than its budget of baseline lots
  and fresh batches retain their basic baseline advantage.
* A hard inventory-depth guard overrides the key order for the pair
  (thin-tail lot, sufficient-depth high-demand lot): the thin tail lot is
  always placed after the deep high-demand lot.  This prevents extremely
  thin tail stock from winning on exposure / conversion signals alone.
* Lots that re-cross the current category redline (possible after a redline
  rule update) are excluded from the delivered order entirely.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from cold_dairy_recall.core.dairy_wal_store import canonical_policy_digest
from cold_dairy_recall.freshness_adjudicator.contracts import (
    DEPTH_CLASS_DEEP,
    DEPTH_CLASS_NORMAL,
    DEPTH_CLASS_THIN_TAIL,
    FRESHNESS_CLASS_FRESH,
    FRESHNESS_CLASS_NEAR_EXPIRY,
    REASON_BASELINE_PRESERVED,
    REASON_ADJUDICATION_DISABLED,
    REASON_FRESH_BASELINE_ADVANTAGE,
    REASON_NEAR_REDLINE_FORWARD,
    REASON_REDLINE_CROSSED,
    REASON_THIN_TAIL_DEPTH_GUARD,
    AdjudicatedRestockItem,
    CrossedRedlineItem,
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationResult,
)
from cold_dairy_recall.expiry_chain_filter.contracts import SurvivingLotRecord
from cold_dairy_recall.shelf_pos_debiaser.contracts import (
    DebiasedRestockItem,
    ShelfExposureContext,
)

_REDLINE_EPSILON_HOURS = 1e-9


@dataclass(frozen=True)
class AdjudicationProjection:
    """Intermediate per-lot adjudication features and sort key."""

    base: DebiasedRestockItem
    redline_hours: float
    headroom_hours: float
    redline_proximity: float
    freshness_class: str
    depth_class: str
    demand_high: bool
    urgency_shift_slots: int
    order_key: float
    exposure: ShelfExposureContext | None


def classify_freshness(
    remaining_hours: float,
    redline_hours: float,
    near_band_hours: float,
) -> tuple[str, float, float]:
    """Classify a lot by redline headroom and return (class, headroom, proximity).

    proximity is 1.0 when the lot is exactly at/inside the hard redline and
    0.0 once headroom reaches the near-expiry band edge; values between grow
    monotonically as the lot approaches the redline.
    """
    headroom = float(remaining_hours) - float(redline_hours)
    band = max(1e-12, float(near_band_hours))
    if headroom <= 0.0:
        return FRESHNESS_CLASS_NEAR_EXPIRY, headroom, 1.0
    if headroom >= band:
        return FRESHNESS_CLASS_FRESH, headroom, 0.0
    proximity = max(0.0, min(1.0, 1.0 - headroom / band))
    return FRESHNESS_CLASS_NEAR_EXPIRY, headroom, proximity


def classify_inventory_depth(
    stock_units: int,
    thin_threshold: int,
    deep_threshold: int,
) -> str:
    """Bucket stock depth into thin-tail / normal / sufficient-depth."""
    stock = max(0, int(stock_units))
    if stock <= int(thin_threshold):
        return DEPTH_CLASS_THIN_TAIL
    if stock >= int(deep_threshold):
        return DEPTH_CLASS_DEEP
    return DEPTH_CLASS_NORMAL


def is_high_demand(
    smoothed_ctr: float,
    historical_clicks: int,
    config: FreshnessAdjudicationConfig,
) -> bool:
    """A sufficient-depth lot is high demand when conversion or click evidence is strong."""
    return (
        float(smoothed_ctr) >= float(config.high_demand_ctr)
        or int(historical_clicks) >= int(config.high_demand_clicks)
    )


def compute_urgency_shift_slots(proximity: float, max_forward_slots: int) -> int:
    """Map redline proximity to an integer bounded forward-shift budget."""
    cap = max(0, int(max_forward_slots))
    if cap == 0:
        return 0
    clamped = max(0.0, min(1.0, float(proximity)))
    return min(cap, int(math.floor(clamped * cap + 1e-9)))


def compute_adjudication_rule_digest(config: FreshnessAdjudicationConfig) -> str:
    """Stable fingerprint of the adjudication rule knobs (not the candidate data)."""
    payload = {
        "module": "freshness_adjudicator",
        "enabled": bool(config.enabled),
        "near_expiry_band_hours": round(float(config.near_expiry_band_hours), 6),
        "max_forward_slots": int(config.max_forward_slots),
        "thin_tail_stock_units": int(config.thin_tail_stock_units),
        "deep_stock_units": int(config.deep_stock_units),
        "high_demand_ctr": round(float(config.high_demand_ctr), 6),
        "high_demand_clicks": int(config.high_demand_clicks),
        "enforce_depth_guard": bool(config.enforce_depth_guard),
        "revalidate_redline": bool(config.revalidate_redline),
    }
    return canonical_policy_digest(payload)


def _sort_tuple(proj: AdjudicationProjection) -> tuple[float, int, int, str, str]:
    """Lexicographic ranking key for the bounded adjudication order.

    Primary key is the adjusted rank ``base_rank - granted_shift``.  On an exact
    tie the lot with the larger granted urgency shift wins (so a granted
    bounded forward move is actually realized), then the M5 baseline rank and
    ids provide a fully deterministic total order.  Because the shift component
    is capped at ``max_forward_slots``, no lot can move forward by more than
    that many baseline positions.
    """
    return (
        proj.order_key,
        -int(proj.urgency_shift_slots),
        int(proj.base.final_rank),
        proj.base.sku_id,
        proj.base.lot_id,
    )


def _key_only_order(projections: Sequence[AdjudicationProjection]) -> list[AdjudicationProjection]:
    """Order by the bounded rank key alone, without the depth guard."""
    return sorted(projections, key=_sort_tuple)


def _enforce_depth_guard_order(
    key_order: Sequence[AdjudicationProjection],
    config: FreshnessAdjudicationConfig,
) -> list[AdjudicationProjection]:
    """Linearize the bounded key order under the hard thin-tail depth guard.

    Guard constraints are the bipartite precedence edges
    ``deep-high-demand -> thin-tail`` for every such pair.  We emit nodes in
    bounded-key priority (Kahn-style); a thin tail lot becomes eligible only
    after every deep high-demand anchor has been emitted.  This guarantees all
    pairwise guard constraints while deviating from the key order only where
    the guard requires it, and is always a deterministic total order.
    """
    if not config.enabled or not config.enforce_depth_guard:
        return list(key_order)

    deep_high_skus = {
        p.base.sku_id
        for p in key_order
        if p.depth_class == DEPTH_CLASS_DEEP and p.demand_high
    }
    thin_skus = {
        p.base.sku_id for p in key_order if p.depth_class == DEPTH_CLASS_THIN_TAIL
    }
    if not deep_high_skus or not thin_skus:
        return list(key_order)

    emitted: set[str] = set()
    ordered: list[AdjudicationProjection] = []
    remaining = list(key_order)
    while remaining:
        eligible: list[AdjudicationProjection] = []
        for proj in remaining:
            if proj.base.sku_id in emitted:
                continue
            if proj.base.sku_id in thin_skus and not deep_high_skus.issubset(emitted):
                continue
            eligible.append(proj)
        if not eligible:  # defensive: should be unreachable for this bipartite DAG
            eligible = list(remaining)
        nxt = min(eligible, key=_sort_tuple)
        ordered.append(nxt)
        emitted.add(nxt.base.sku_id)
        remaining = [p for p in remaining if p.base.sku_id != nxt.base.sku_id]
    return ordered


def _guard_held_thin_skus(
    key_order: Sequence[AdjudicationProjection],
    config: FreshnessAdjudicationConfig,
) -> set[str]:
    """Thin-tail SKUs whose bounded-key position preceded a deep high-demand anchor.

    These are the lots the depth guard actually held back relative to the
    freshness-only key order; the topological pass realizes the same constraint.
    """
    if not config.enabled or not config.enforce_depth_guard:
        return set()
    key_rank = {p.base.sku_id: idx for idx, p in enumerate(key_order)}
    held: set[str] = set()
    for proj in key_order:
        if proj.depth_class != DEPTH_CLASS_THIN_TAIL:
            continue
        for anchor in key_order:
            if anchor.depth_class == DEPTH_CLASS_DEEP and anchor.demand_high:
                if key_rank[proj.base.sku_id] < key_rank[anchor.base.sku_id]:
                    held.add(proj.base.sku_id)
                    break
    return held


def build_adjudication_result(
    *,
    debiased_items: Sequence[DebiasedRestockItem],
    surviving_lots: Sequence[SurvivingLotRecord],
    exposure_by_sku: dict[str, ShelfExposureContext] | None,
    config: FreshnessAdjudicationConfig,
    policy_version: int,
    policy_digest: str,
    top_k: int,
) -> FreshnessAdjudicationResult:
    """Run the full deterministic adjudication and assemble the M8 result."""
    config.validate()
    exposure_map = dict(exposure_by_sku or {})
    lots_by_sku = {lot.sku_id: lot for lot in surviving_lots}

    projections: list[AdjudicationProjection] = []
    crossed_out: list[CrossedRedlineItem] = []

    for item in debiased_items:
        lot = lots_by_sku.get(item.sku_id)
        redline_hours = float(lot.min_required_hours) if lot is not None else 0.0
        remaining = float(item.remaining_hours)

        if config.revalidate_redline and remaining <= redline_hours + _REDLINE_EPSILON_HOURS:
            crossed_out.append(
                CrossedRedlineItem(
                    sku_id=item.sku_id,
                    lot_id=item.lot_id,
                    remaining_hours=remaining,
                    redline_hours=redline_hours,
                    base_rank=int(item.final_rank),
                    reason_code=REASON_REDLINE_CROSSED,
                    detail=(
                        f"Remaining {remaining:.2f}h at/under current category redline "
                        f"{redline_hours:.2f}h under policy v{policy_version}; "
                        "newly cross-line lot excluded from restock positions"
                    ),
                )
            )
            continue

        freshness_class, headroom, proximity = classify_freshness(
            remaining, redline_hours, config.near_expiry_band_hours
        )
        depth_class = classify_inventory_depth(
            item.stock_units,
            config.thin_tail_stock_units,
            config.deep_stock_units,
        )
        exposure = exposure_map.get(item.sku_id)
        smoothed_ctr = float(item.smoothed_ctr)
        historical_clicks = int(exposure.historical_clicks) if exposure is not None else 0
        demand_high = is_high_demand(smoothed_ctr, historical_clicks, config)

        if config.enabled and freshness_class == FRESHNESS_CLASS_NEAR_EXPIRY:
            urgency_slots = compute_urgency_shift_slots(
                proximity, config.max_forward_slots
            )
        else:
            urgency_slots = 0

        order_key = float(int(item.final_rank) - int(urgency_slots))
        projections.append(
            AdjudicationProjection(
                base=item,
                redline_hours=redline_hours,
                headroom_hours=headroom,
                redline_proximity=proximity,
                freshness_class=freshness_class,
                depth_class=depth_class,
                demand_high=demand_high,
                urgency_shift_slots=urgency_slots,
                order_key=order_key,
                exposure=exposure,
            )
        )

    # Bounded freshness rank key first, then the hard inventory-depth guard
    # linearization that guarantees thin-tail lots never precede deep high-demand.
    key_only_order = _key_only_order(projections)
    ordered = _enforce_depth_guard_order(key_only_order, config)
    guard_held_skus = _guard_held_thin_skus(key_only_order, config)

    adjudicated: list[AdjudicatedRestockItem] = []
    guard_interventions = 0
    for final_rank, proj in enumerate(ordered, start=1):
        item = proj.base
        thin_guard = proj.base.sku_id in guard_held_skus
        if thin_guard:
            guard_interventions += 1

        reasons: list[str] = []
        if not config.enabled:
            reasons.append(REASON_ADJUDICATION_DISABLED)
        else:
            if (
                proj.freshness_class == FRESHNESS_CLASS_NEAR_EXPIRY
                and proj.urgency_shift_slots > 0
                and int(item.final_rank) - final_rank > 0
            ):
                reasons.append(REASON_NEAR_REDLINE_FORWARD)
            elif proj.freshness_class == FRESHNESS_CLASS_FRESH:
                reasons.append(REASON_FRESH_BASELINE_ADVANTAGE)
            else:
                reasons.append(REASON_BASELINE_PRESERVED)
            if thin_guard:
                reasons.append(REASON_THIN_TAIL_DEPTH_GUARD)

        actual_shift = int(item.final_rank) - final_rank
        impressions = int(proj.exposure.historical_impressions) if proj.exposure is not None else 0
        clicks = int(proj.exposure.historical_clicks) if proj.exposure is not None else 0
        adjudicated.append(
            AdjudicatedRestockItem(
                sku_id=item.sku_id,
                lot_id=item.lot_id,
                final_rank=final_rank,
                base_rank=int(item.final_rank),
                freshness_class=proj.freshness_class,
                depth_class=proj.depth_class,
                remaining_hours=float(item.remaining_hours),
                redline_hours=proj.redline_hours,
                redline_headroom_hours=proj.headroom_hours,
                redline_proximity=proj.redline_proximity,
                smoothed_ctr=float(item.smoothed_ctr),
                historical_impressions=impressions,
                historical_clicks=clicks,
                demand_high=bool(proj.demand_high),
                urgency_shift_slots=int(proj.urgency_shift_slots),
                actual_shift_slots=int(actual_shift),
                order_key=proj.order_key,
                depth_guard_applied=bool(thin_guard),
                decision_reasons=tuple(reasons),
                fused_score=float(item.fused_score),
                debiased_score=float(item.debiased_score),
                stock_units=int(item.stock_units),
                shelf_tier=int(item.shelf_tier),
                slot_position=int(item.slot_position),
            )
        )

    safe_top_k = max(0, int(top_k))
    recommended = tuple(adjudicated[:safe_top_k])
    truncated = tuple(adjudicated[safe_top_k:])

    freshness_counts = {
        FRESHNESS_CLASS_FRESH.lower(): sum(
            1 for it in adjudicated if it.freshness_class == FRESHNESS_CLASS_FRESH
        ),
        FRESHNESS_CLASS_NEAR_EXPIRY.lower(): sum(
            1 for it in adjudicated if it.freshness_class == FRESHNESS_CLASS_NEAR_EXPIRY
        ),
    }
    depth_counts = {
        DEPTH_CLASS_DEEP.lower(): sum(1 for it in adjudicated if it.depth_class == DEPTH_CLASS_DEEP),
        DEPTH_CLASS_NORMAL.lower(): sum(1 for it in adjudicated if it.depth_class == DEPTH_CLASS_NORMAL),
        DEPTH_CLASS_THIN_TAIL.lower(): sum(
            1 for it in adjudicated if it.depth_class == DEPTH_CLASS_THIN_TAIL
        ),
    }
    max_forward = max((it.actual_shift_slots for it in adjudicated), default=0)
    max_forward = max(0, max_forward)

    return FreshnessAdjudicationResult(
        policy_version=int(policy_version),
        policy_digest=str(policy_digest),
        items=tuple(adjudicated),
        recommended_items=recommended,
        truncated_items=truncated,
        crossed_out_items=tuple(crossed_out),
        freshness_counts=freshness_counts,
        depth_counts=depth_counts,
        near_expiry_count=int(freshness_counts[FRESHNESS_CLASS_NEAR_EXPIRY.lower()]),
        fresh_count=int(freshness_counts[FRESHNESS_CLASS_FRESH.lower()]),
        thin_tail_count=int(depth_counts[DEPTH_CLASS_THIN_TAIL.lower()]),
        deep_high_demand_count=sum(
            1 for it in adjudicated if it.depth_class == DEPTH_CLASS_DEEP and it.demand_high
        ),
        max_actual_forward_shift=int(max_forward),
        depth_guard_interventions=int(guard_interventions),
        cache_hit=False,
        recomputed=True,
        rule_digest=compute_adjudication_rule_digest(config),
    )
