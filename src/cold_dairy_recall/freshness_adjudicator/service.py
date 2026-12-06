"""Service facade for M8 freshness-depth restock position adjudication.

The service owns a small deterministic final-ranking cache keyed by the full
adjudication input fingerprint.  Like M3, whenever the M6 ``policy_digest``
changes (redline rule update, breach truck change, ...) the cached final
ranking is treated as void and evicted; the next ``adjudicate`` call recomputes
the final positions under the new redline rules.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any

from cold_dairy_recall.freshness_adjudicator.adjudication_engine import (
    build_adjudication_result,
)
from cold_dairy_recall.freshness_adjudicator.contracts import (
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationRequest,
    FreshnessAdjudicationResult,
)


class FreshnessAdjudicatorService:
    """Adjudicates M5 positions by redline proximity and inventory depth."""

    def __init__(self, default_config: FreshnessAdjudicationConfig | None = None) -> None:
        self.default_config = default_config or FreshnessAdjudicationConfig()
        self.default_config.validate()
        self._rank_cache: dict[str, FreshnessAdjudicationResult] = {}
        self._active_policy_digest: str | None = None
        self.cache_invalidations: int = 0
        self.cache_hits: int = 0
        self.recompute_count: int = 0

    def invalidate_final_rankings(self) -> int:
        """Void every cached final ranking (e.g. after a redline rule update)."""
        cleared = len(self._rank_cache)
        self._rank_cache.clear()
        self._active_policy_digest = None
        if cleared:
            self.cache_invalidations += 1
        return cleared

    def _evict_if_digest_changed(self, policy_digest: str) -> None:
        """Invalidate cached final rankings when the M6 policy digest drifts."""
        if self._active_policy_digest is not None and self._active_policy_digest != policy_digest:
            if self._rank_cache:
                self._rank_cache.clear()
                self.cache_invalidations += 1
        self._active_policy_digest = policy_digest

    def _build_cache_key(
        self,
        request: FreshnessAdjudicationRequest,
        config: FreshnessAdjudicationConfig,
    ) -> str:
        """Fingerprint every input that can change the delivered positions."""
        item_payload = [
            {
                "sku_id": item.sku_id,
                "lot_id": item.lot_id,
                "base_rank": item.final_rank,
                "debiased_score": round(float(item.debiased_score), 12),
                "fused_score": round(float(item.fused_score), 12),
                "smoothed_ctr": round(float(item.smoothed_ctr), 12),
                "remaining_hours": round(float(item.remaining_hours), 9),
                "stock_units": int(item.stock_units),
                "shelf_tier": int(item.shelf_tier),
                "slot_position": int(item.slot_position),
            }
            for item in request.debiased_items
        ]
        lot_payload = [
            {
                "sku_id": lot.sku_id,
                "lot_id": lot.lot_id,
                "category": lot.category,
                "remaining_hours": round(float(lot.remaining_hours), 9),
                "min_required_hours": round(float(lot.min_required_hours), 9),
                "stock_units": int(lot.stock_units),
            }
            for lot in request.surviving_lots
        ]
        exposure_payload = sorted(
            (
                {
                    "sku_id": sku,
                    "shelf_tier": int(ctx.shelf_tier),
                    "slot_position": int(ctx.slot_position),
                    "impressions": int(ctx.historical_impressions),
                    "clicks": int(ctx.historical_clicks),
                }
                for sku, ctx in request.exposure_by_sku.items()
            ),
            key=lambda row: row["sku_id"],
        )
        config_payload = {
            key: getattr(config, key)
            for key in (
                "enabled",
                "near_expiry_band_hours",
                "max_forward_slots",
                "thin_tail_stock_units",
                "deep_stock_units",
                "high_demand_ctr",
                "high_demand_clicks",
                "enforce_depth_guard",
                "revalidate_redline",
            )
        }
        payload = {
            "policy_version": int(request.policy_version),
            "policy_digest": str(request.policy_digest),
            "evaluation_time": request.evaluation_time,
            "top_k": int(request.top_k),
            "config": config_payload,
            "items": item_payload,
            "lots": lot_payload,
            "exposure": exposure_payload,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        return hashlib.sha256(raw).hexdigest()

    def adjudicate(self, request: FreshnessAdjudicationRequest) -> FreshnessAdjudicationResult:
        """Produce the final adjudicated replenishment positions (digest-cached)."""
        config = request.config or self.default_config
        config.validate()

        self._evict_if_digest_changed(str(request.policy_digest))
        cache_key = self._build_cache_key(request, config)
        cached = self._rank_cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return replace(cached, cache_hit=True, recomputed=False)

        result = build_adjudication_result(
            debiased_items=request.debiased_items,
            surviving_lots=request.surviving_lots,
            exposure_by_sku=request.exposure_by_sku,
            config=config,
            policy_version=request.policy_version,
            policy_digest=request.policy_digest,
            top_k=request.top_k,
        )
        self._rank_cache[cache_key] = result
        self.recompute_count += 1
        return result

    def cache_size(self) -> int:
        return len(self._rank_cache)
