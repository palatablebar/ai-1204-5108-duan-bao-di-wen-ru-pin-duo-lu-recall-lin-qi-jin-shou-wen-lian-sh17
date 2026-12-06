"""M8: Freshness-vs-redline proximity and inventory-depth restock position adjudicator."""

from cold_dairy_recall.freshness_adjudicator.adjudication_engine import (
    classify_inventory_depth,
    classify_freshness,
    compute_urgency_shift_slots,
    build_adjudication_result,
)
from cold_dairy_recall.freshness_adjudicator.contracts import (
    DEPTH_CLASS_DEEP,
    DEPTH_CLASS_NORMAL,
    DEPTH_CLASS_THIN_TAIL,
    FRESHNESS_CLASS_FRESH,
    FRESHNESS_CLASS_NEAR_EXPIRY,
    REASON_NEAR_REDLINE_FORWARD,
    REASON_THIN_TAIL_DEPTH_GUARD,
    AdjudicatedRestockItem,
    CrossedRedlineItem,
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationRequest,
    FreshnessAdjudicationResult,
)
from cold_dairy_recall.freshness_adjudicator.service import FreshnessAdjudicatorService

# Descriptive aliases for callers that name the stage after its ruling verb.
FreshnessAdjudicator = FreshnessAdjudicatorService
FreshnessRankerService = FreshnessAdjudicatorService

__all__ = [
    "AdjudicatedRestockItem",
    "CrossedRedlineItem",
    "DEPTH_CLASS_DEEP",
    "DEPTH_CLASS_NORMAL",
    "DEPTH_CLASS_THIN_TAIL",
    "FRESHNESS_CLASS_FRESH",
    "FRESHNESS_CLASS_NEAR_EXPIRY",
    "FreshnessAdjudicationConfig",
    "FreshnessAdjudicationRequest",
    "FreshnessAdjudicationResult",
    "FreshnessAdjudicatorService",
    "FreshnessAdjudicator",
    "FreshnessRankerService",
    "REASON_NEAR_REDLINE_FORWARD",
    "REASON_THIN_TAIL_DEPTH_GUARD",
    "build_adjudication_result",
    "classify_freshness",
    "classify_inventory_depth",
    "compute_urgency_shift_slots",
]
