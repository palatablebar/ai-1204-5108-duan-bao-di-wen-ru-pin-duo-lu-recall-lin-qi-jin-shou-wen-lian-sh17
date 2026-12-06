"""Compatibility shim: adjudication engine entry point.

The canonical implementation lives in
``cold_dairy_recall.freshness_adjudicator.adjudication_engine``; this module
re-exports its public helpers so callers importing ``adjudicator`` by name
get the same deterministic engine.
"""

from cold_dairy_recall.freshness_adjudicator.adjudication_engine import (
    AdjudicationProjection,
    _enforce_depth_guard_order,
    _key_only_order,
    _sort_tuple,
    build_adjudication_result,
    classify_inventory_depth,
    classify_freshness,
    compute_adjudication_rule_digest,
    compute_urgency_shift_slots,
    is_high_demand,
)
from cold_dairy_recall.freshness_adjudicator.contracts import (
    AdjudicatedRestockItem,
    CrossedRedlineItem,
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationRequest,
    FreshnessAdjudicationResult,
)
from cold_dairy_recall.freshness_adjudicator.service import FreshnessAdjudicatorService

# Common descriptive aliases.
FreshnessAdjudicator = FreshnessAdjudicatorService
FreshnessRanker = FreshnessAdjudicatorService

# Module-level functional facade for callers that prefer a plain function.
_default_adjudicator_service = FreshnessAdjudicatorService()


def adjudicate(request: FreshnessAdjudicationRequest) -> FreshnessAdjudicationResult:
    """Adjudicate a request with a process-wide default service instance."""
    return _default_adjudicator_service.adjudicate(request)


adjudicate_restock_positions = adjudicate

__all__ = [
    "AdjudicatedRestockItem",
    "AdjudicationProjection",
    "CrossedRedlineItem",
    "FreshnessAdjudicationConfig",
    "FreshnessAdjudicationRequest",
    "FreshnessAdjudicationResult",
    "FreshnessAdjudicatorService",
    "FreshnessAdjudicator",
    "FreshnessRanker",
    "adjudicate",
    "adjudicate_restock_positions",
    "build_adjudication_result",
    "classify_freshness",
    "classify_inventory_depth",
    "compute_urgency_shift_slots",
    "compute_adjudication_rule_digest",
    "is_high_demand",
]
