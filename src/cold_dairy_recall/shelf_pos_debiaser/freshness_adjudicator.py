"""Compatibility shim: freshness adjudication exposed under the M5 package.

The canonical M8 stage is ``cold_dairy_recall.freshness_adjudicator``; this
module re-exports its API so integrations that locate the freshness rule next
to shelf position debiasing keep working.
"""

from cold_dairy_recall.freshness_adjudicator import *  # noqa: F401,F403
from cold_dairy_recall.freshness_adjudicator import (  # noqa: F401
    AdjudicatedRestockItem,
    CrossedRedlineItem,
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationRequest,
    FreshnessAdjudicationResult,
    FreshnessAdjudicatorService,
    build_adjudication_result,
    classify_freshness,
    classify_inventory_depth,
    compute_urgency_shift_slots,
)
from cold_dairy_recall.freshness_adjudicator.service import FreshnessAdjudicatorService as FreshnessRankAdjudicator  # noqa: F401
