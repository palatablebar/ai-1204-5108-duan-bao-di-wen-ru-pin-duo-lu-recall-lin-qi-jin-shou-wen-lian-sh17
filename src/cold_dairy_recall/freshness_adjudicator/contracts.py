"""Public data contracts for the M8 freshness-depth restock position adjudicator.

M8 sits after M5 (shelf position IPS/SNIPS debiasing) and before M7 (audit
ledger).  It adjudicates the same-tier near-expiry and fresh batches by two
deterministic factors:

* remaining duration relative to the category expiry redline (redline
  headroom / proximity) -- batches closer to the redline may receive a
  *bounded* forward position shift; fresh batches keep their baseline advantage
  because the shift cap and the baseline rank tie-break never let a near batch
  leap over an unbounded number of fresh lots;
* inventory depth -- extremely thin tail lots may never overtake
  sufficient-stock high-demand lots merely through exposure / conversion
  signals (hard depth guard).

When the redline rule is updated in M6 the policy ``policy_digest`` changes,
the M8 final-ranking cache is invalidated and the whole final order is
recomputed under the new redline; lots that newly cross the redline are
excluded from the delivered restock positions and surfaced as crossed-out.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cold_dairy_recall.expiry_chain_filter.contracts import SurvivingLotRecord
from cold_dairy_recall.shelf_pos_debiaser.contracts import (
    DebiasedRestockItem,
    ShelfExposureContext,
)

FRESHNESS_CLASS_FRESH = "FRESH"
FRESHNESS_CLASS_NEAR_EXPIRY = "NEAR_EXPIRY"

DEPTH_CLASS_DEEP = "DEEP_STOCK"
DEPTH_CLASS_NORMAL = "NORMAL_STOCK"
DEPTH_CLASS_THIN_TAIL = "THIN_TAIL"

# Decision reason codes emitted on every adjudicated item for audit traceability.
REASON_BASELINE_PRESERVED = "BASELINE_DEBIAS_ORDER_PRESERVED"
REASON_NEAR_REDLINE_FORWARD = "NEAR_REDLINE_LIMITED_FORWARD_SHIFT"
REASON_FRESH_BASELINE_ADVANTAGE = "FRESH_BATCH_BASELINE_ADVANTAGE"
REASON_THIN_TAIL_DEPTH_GUARD = "THIN_TAIL_DEPTH_GUARD"
REASON_REDLINE_CROSSED = "REDLINE_CROSSED_AFTER_RULE_UPDATE"
REASON_ADJUDICATION_DISABLED = "ADJUDICATION_DISABLED_BASELINE_FALLBACK"


@dataclass(frozen=True)
class FreshnessAdjudicationConfig:
    """Hyperparameters for redline-proximity shifting and inventory-depth guarding."""

    enabled: bool = True
    #: Headroom (remaining_hours - category redline hours) within which a lot is
    #: classified as a near-expiry batch.  Must be positive.
    near_expiry_band_hours: float = 24.0
    #: Hard cap on the number of baseline positions a near-redline lot may move
    #: forward (the "有限前移" bound).
    max_forward_slots: int = 2
    #: stock_units <= this value is an extremely thin tail lot ("库存极薄尾量批").
    thin_tail_stock_units: int = 5
    #: stock_units >= this value is a sufficient-depth lot ("足量").
    deep_stock_units: int = 20
    #: Beta-smoothed CTR at/above which a deep-stock lot counts as high demand.
    high_demand_ctr: float = 0.20
    #: Historical clicks at/above which a deep-stock lot counts as high demand.
    high_demand_clicks: int = 30
    #: Enforce the hard thin-tail-vs-deep-high-demand ordering guard.
    enforce_depth_guard: bool = True
    #: Re-validate every input lot against its current category redline so a
    #: rule update that newly crosses a lot can never leak it into the order.
    revalidate_redline: bool = True

    def validate(self) -> None:
        if self.near_expiry_band_hours <= 0.0:
            raise ValueError(
                "near_expiry_band_hours must be positive, got "
                f"{self.near_expiry_band_hours}"
            )
        if self.max_forward_slots < 0:
            raise ValueError(
                f"max_forward_slots must be non-negative, got {self.max_forward_slots}"
            )
        if self.thin_tail_stock_units < 0:
            raise ValueError(
                "thin_tail_stock_units must be non-negative, got "
                f"{self.thin_tail_stock_units}"
            )
        if self.deep_stock_units < self.thin_tail_stock_units:
            raise ValueError(
                "deep_stock_units must be >= thin_tail_stock_units: "
                f"deep={self.deep_stock_units}, thin={self.thin_tail_stock_units}"
            )
        if not 0.0 <= self.high_demand_ctr <= 1.0:
            raise ValueError(f"high_demand_ctr must be within [0, 1], got {self.high_demand_ctr}")
        if self.high_demand_clicks < 0:
            raise ValueError(
                f"high_demand_clicks must be non-negative, got {self.high_demand_clicks}"
            )


@dataclass(frozen=True)
class FreshnessAdjudicationRequest:
    """Inputs to M8: M5 global order, M4 surviving lot facts, and exposure signals."""

    debiased_items: tuple[DebiasedRestockItem, ...]
    surviving_lots: tuple[SurvivingLotRecord, ...]
    exposure_by_sku: dict[str, ShelfExposureContext] = field(default_factory=dict)
    policy_version: int = 1
    policy_digest: str = ""
    top_k: int = 6
    evaluation_time: str | None = None
    config: FreshnessAdjudicationConfig = field(default_factory=FreshnessAdjudicationConfig)


@dataclass(frozen=True)
class AdjudicatedRestockItem:
    """One lot carrying its delivered replenishment position and adjudication trace."""

    sku_id: str
    lot_id: str
    #: Delivered replenishment position in the final adjudicated order (1-based).
    final_rank: int
    #: Position assigned by M5 shelf debiasing before M8 adjudication.
    base_rank: int
    freshness_class: str
    depth_class: str
    remaining_hours: float
    redline_hours: float
    redline_headroom_hours: float
    #: 0 (at the fresh edge of the band) .. 1 (touching the hard redline).
    redline_proximity: float
    smoothed_ctr: float
    historical_impressions: int
    historical_clicks: int
    demand_high: bool
    #: Forward-shift budget granted by redline proximity (integer slots).
    urgency_shift_slots: int
    #: base_rank - final_rank; positive means the lot actually moved forward.
    actual_shift_slots: int
    #: Internal bounded ranking key (base rank minus granted shift budget).
    order_key: float
    depth_guard_applied: bool
    decision_reasons: tuple[str, ...]
    fused_score: float
    debiased_score: float
    stock_units: int
    shelf_tier: int
    slot_position: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "final_rank": self.final_rank,
            "restock_position": self.final_rank,
            "base_rank": self.base_rank,
            "freshness_class": self.freshness_class,
            "depth_class": self.depth_class,
            "remaining_hours": round(self.remaining_hours, 4),
            "redline_hours": round(self.redline_hours, 4),
            "redline_headroom_hours": round(self.redline_headroom_hours, 4),
            "redline_proximity": round(self.redline_proximity, 6),
            "smoothed_ctr": round(self.smoothed_ctr, 6),
            "historical_impressions": self.historical_impressions,
            "historical_clicks": self.historical_clicks,
            "demand_high": self.demand_high,
            "urgency_shift_slots": self.urgency_shift_slots,
            "actual_shift_slots": self.actual_shift_slots,
            "order_key": round(self.order_key, 6),
            "depth_guard_applied": self.depth_guard_applied,
            "decision_reasons": list(self.decision_reasons),
            "fused_score": round(self.fused_score, 6),
            "debiased_score": round(self.debiased_score, 6),
            "stock_units": self.stock_units,
            "shelf_tier": self.shelf_tier,
            "slot_position": self.slot_position,
        }


@dataclass(frozen=True)
class CrossedRedlineItem:
    """A lot that failed the current redline re-validation after a rule update."""

    sku_id: str
    lot_id: str
    remaining_hours: float
    redline_hours: float
    base_rank: int
    reason_code: str = REASON_REDLINE_CROSSED
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "remaining_hours": round(self.remaining_hours, 4),
            "redline_hours": round(self.redline_hours, 4),
            "base_rank": self.base_rank,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class FreshnessAdjudicationResult:
    """Complete M8 output: final ordered positions, top-k delivery, overflow, exclusions."""

    policy_version: int
    policy_digest: str
    items: tuple[AdjudicatedRestockItem, ...]
    recommended_items: tuple[AdjudicatedRestockItem, ...]
    truncated_items: tuple[AdjudicatedRestockItem, ...]
    crossed_out_items: tuple[CrossedRedlineItem, ...]
    freshness_counts: dict[str, int]
    depth_counts: dict[str, int]
    near_expiry_count: int
    fresh_count: int
    thin_tail_count: int
    deep_high_demand_count: int
    max_actual_forward_shift: int
    depth_guard_interventions: int
    cache_hit: bool = False
    recomputed: bool = True
    rule_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "rule_digest": self.rule_digest,
            "cache_hit": self.cache_hit,
            "recomputed": self.recomputed,
            "items": [item.to_dict() for item in self.items],
            "recommended_items": [item.to_dict() for item in self.recommended_items],
            "truncated_items": [item.to_dict() for item in self.truncated_items],
            "crossed_out_items": [item.to_dict() for item in self.crossed_out_items],
            "freshness_counts": dict(sorted(self.freshness_counts.items())),
            "depth_counts": dict(sorted(self.depth_counts.items())),
            "near_expiry_count": self.near_expiry_count,
            "fresh_count": self.fresh_count,
            "thin_tail_count": self.thin_tail_count,
            "deep_high_demand_count": self.deep_high_demand_count,
            "max_actual_forward_shift": self.max_actual_forward_shift,
            "depth_guard_interventions": self.depth_guard_interventions,
        }
