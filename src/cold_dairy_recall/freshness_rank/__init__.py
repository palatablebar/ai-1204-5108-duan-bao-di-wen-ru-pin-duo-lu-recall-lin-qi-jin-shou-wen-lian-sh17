"""M8 alias package: freshness-depth restock ranking.

Canonical implementation: ``cold_dairy_recall.freshness_adjudicator``.
This package re-exports the same public API for callers using the
``freshness_rank`` naming.
"""

from cold_dairy_recall.freshness_adjudicator import (  # noqa: F401
    AdjudicatedRestockItem,
    CrossedRedlineItem,
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationRequest,
    FreshnessAdjudicationResult,
    FreshnessAdjudicator,
    FreshnessAdjudicatorService,
    FreshnessRankerService,
    build_adjudication_result,
    classify_freshness,
    classify_inventory_depth,
    compute_urgency_shift_slots,
)
from cold_dairy_recall.freshness_adjudicator.service import FreshnessAdjudicatorService as FreshnessRankService  # noqa: F401

FreshnessRanker = FreshnessAdjudicatorService

__all__ = [
    "AdjudicatedRestockItem",
    "CrossedRedlineItem",
    "FreshnessAdjudicationConfig",
    "FreshnessAdjudicationRequest",
    "FreshnessAdjudicationResult",
    "FreshnessAdjudicator",
    "FreshnessAdjudicatorService",
    "FreshnessRankService",
    "FreshnessRanker",
    "FreshnessRankerService",
    "build_adjudication_result",
    "classify_freshness",
    "classify_inventory_depth",
    "compute_urgency_shift_slots",
]
