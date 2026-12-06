"""Local regression tests for the M8 freshness-depth restock position adjudicator.

These tests pin the business rules from the replenishment brief:

* near-redline batches receive only a bounded forward shift;
* fresh batches keep their baseline advantage (cap + baseline tie-break);
* extremely thin tail lots cannot overtake sufficient-depth high-demand lots
  through exposure/conversion signals (hard depth guard);
* redline rule updates invalidate the old final ranking and recompute under the
  new redline, newly cross-line lots never enter the restock order;
* the audit ledger approved list is exactly the delivered M8 position order.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cold_dairy_recall.cli import DairyRecallOrchestrator
from cold_dairy_recall.expiry_chain_filter import SurvivingLotRecord
from cold_dairy_recall.freshness_adjudicator import (
    FreshnessAdjudicationConfig,
    FreshnessAdjudicationRequest,
    FreshnessAdjudicatorService,
    classify_freshness,
    compute_urgency_shift_slots,
)
from cold_dairy_recall.shelf_pos_debiaser import DebiasedRestockItem, ShelfExposureContext
from cold_dairy_recall.truck_temp_monitor import PolicyUpdateRequest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
POLICY_FILE = PROJECT_ROOT / "configs" / "dairy_coldchain_policy.json"


def _debiased(
    sku: str,
    base_rank: int,
    *,
    remaining_hours: float,
    stock_units: int,
    ctr: float = 0.2,
    impressions: int = 200,
    clicks: int | None = None,
    tier: int = 2,
    slot: int = 3,
    score: float | None = None,
) -> DebiasedRestockItem:
    clicks = int(round(ctr * impressions)) if clicks is None else clicks
    return DebiasedRestockItem(
        sku_id=sku,
        lot_id=f"LOT-{sku}",
        final_rank=base_rank,
        fused_score=0.02 - base_rank * 1e-4,
        debiased_score=score if score is not None else 0.02 - base_rank * 1e-4,
        examination_propensity=0.8,
        clipped_ips_weight=1.2,
        snips_weight=1.0,
        smoothed_ctr=ctr,
        shelf_tier=tier,
        slot_position=slot,
        remaining_hours=remaining_hours,
        stock_units=stock_units,
    )


def _surviving(
    sku: str,
    remaining_hours: float,
    *,
    redline: float = 36.0,
    stock_units: int = 20,
    category: str = "pasteurized_milk",
) -> SurvivingLotRecord:
    return SurvivingLotRecord(
        sku_id=sku,
        lot_id=f"LOT-{sku}",
        category=category,
        truck_id="TRK-OK-01",
        remaining_hours=remaining_hours,
        min_required_hours=redline,
        hard_cutoff_at="2026-12-06T00:00:00Z",
        stock_units=stock_units,
    )


def _exposure(sku: str, impressions: int, clicks: int) -> ShelfExposureContext:
    return ShelfExposureContext(
        sku_id=sku,
        shelf_tier=2,
        slot_position=3,
        historical_impressions=impressions,
        historical_clicks=clicks,
    )


def _adjudicate(
    items: list[DebiasedRestockItem],
    lots: list[SurvivingLotRecord],
    exposures: dict[str, ShelfExposureContext] | None = None,
    *,
    config: FreshnessAdjudicationConfig | None = None,
    top_k: int | None = None,
    digest: str = "digest-v1",
    version: int = 1,
):
    service = FreshnessAdjudicatorService(config or FreshnessAdjudicationConfig())
    return service, service.adjudicate(
        FreshnessAdjudicationRequest(
            debiased_items=tuple(items),
            surviving_lots=tuple(lots),
            exposure_by_sku=exposures or {},
            policy_version=version,
            policy_digest=digest,
            top_k=top_k if top_k is not None else len(items),
            config=service.default_config,
        )
    )


class TestFreshnessAdjudicationRules(unittest.TestCase):
    """Pure rule behavior of the M8 engine."""

    def test_freshness_proximity_is_monotonic_to_redline(self) -> None:
        band = 24.0
        far_class, far_head, far_prox = classify_freshness(120.0, 36.0, band)
        mid_class, mid_head, mid_prox = classify_freshness(52.0, 36.0, band)  # head 16
        near_class, near_head, near_prox = classify_freshness(38.0, 36.0, band)  # head 2
        self.assertEqual(far_class, "FRESH")
        self.assertEqual(mid_class, "NEAR_EXPIRY")
        self.assertEqual(near_class, "NEAR_EXPIRY")
        self.assertEqual(far_prox, 0.0)
        self.assertGreater(near_prox, mid_prox)
        self.assertGreaterEqual(near_prox, 0.9)
        self.assertLess(mid_prox, 0.5)
        # At/inside the redline reports maximal proximity.
        _, _, crossed_prox = classify_freshness(36.0, 36.0, band)
        self.assertEqual(crossed_prox, 1.0)

    def test_urgency_shift_budget_is_capped_and_proximity_scaled(self) -> None:
        self.assertEqual(compute_urgency_shift_slots(0.0, 2), 0)
        self.assertEqual(compute_urgency_shift_slots(0.4, 2), 0)
        self.assertEqual(compute_urgency_shift_slots(0.6, 2), 1)
        self.assertEqual(compute_urgency_shift_slots(0.95, 2), 1)
        self.assertEqual(compute_urgency_shift_slots(1.0, 2), 2)
        # With a one-slot cap the budget is granted only at the redline edge.
        self.assertEqual(compute_urgency_shift_slots(0.999, 1), 0)
        self.assertEqual(compute_urgency_shift_slots(1.0, 1), 1)
        self.assertEqual(compute_urgency_shift_slots(1.0, 0), 0)

    def test_near_redline_lot_moves_forward_by_at_most_the_granted_budget(self) -> None:
        # Rule: 2 allowed slots over a 20h band.  NEAR-X sits 2h above a 36h
        # redline (proximity 0.9 -> floor(0.9*2)=1 budget).  Baseline M5 order
        # is FRESH-A (#1), FRESH-B (#2), NEAR-X (#3); the tie-break lets the
        # granted shift realize one slot, moving NEAR-X to #2.
        cfg = FreshnessAdjudicationConfig(
            near_expiry_band_hours=20.0,
            max_forward_slots=2,
            thin_tail_stock_units=5,
            deep_stock_units=20,
            high_demand_ctr=0.2,
            high_demand_clicks=30,
        )
        items = [
            _debiased("FRESH-A", 1, remaining_hours=120.0, stock_units=30, ctr=0.18),
            _debiased("FRESH-B", 2, remaining_hours=110.0, stock_units=25, ctr=0.17),
            _debiased("NEAR-X", 3, remaining_hours=38.0, stock_units=22, ctr=0.22, clicks=44),
        ]
        lots = [
            _surviving("FRESH-A", 120.0, stock_units=30),
            _surviving("FRESH-B", 110.0, stock_units=25),
            _surviving("NEAR-X", 38.0, stock_units=22),
        ]
        exposures = {
            "FRESH-A": _exposure("FRESH-A", 200, 36),
            "FRESH-B": _exposure("FRESH-B", 200, 34),
            "NEAR-X": _exposure("NEAR-X", 200, 44),
        }
        _, res = _adjudicate(items, lots, exposures, config=cfg)
        order = [it.sku_id for it in res.items]
        self.assertEqual(order, ["FRESH-A", "NEAR-X", "FRESH-B"])
        near = next(it for it in res.items if it.sku_id == "NEAR-X")
        self.assertEqual(near.freshness_class, "NEAR_EXPIRY")
        self.assertEqual(near.urgency_shift_slots, 1)
        self.assertEqual(near.actual_shift_slots, 1)
        self.assertLessEqual(near.actual_shift_slots, cfg.max_forward_slots)
        # The freshest top lot keeps the first position: fresh batches keep the
        # basic advantage against a single bounded forward move.
        self.assertEqual(res.recommended_items[0].sku_id, "FRESH-A")
        self.assertIn("NEAR_REDLINE_LIMITED_FORWARD_SHIFT", near.decision_reasons)

    def test_closer_to_redline_gets_larger_bounded_shift(self) -> None:
        cfg = FreshnessAdjudicationConfig(near_expiry_band_hours=20.0, max_forward_slots=2)
        items = [
            _debiased("FRESH-TOP", 1, remaining_hours=120.0, stock_units=40),
            _debiased("NEAR-CLOSE", 2, remaining_hours=38.0, stock_units=22),   # head 2
            _debiased("NEAR-FAR", 3, remaining_hours=48.0, stock_units=22),    # head 12
        ]
        lots = [
            _surviving("FRESH-TOP", 120.0, stock_units=40),
            _surviving("NEAR-CLOSE", 38.0, stock_units=22),
            _surviving("NEAR-FAR", 48.0, stock_units=22),
        ]
        _, res = _adjudicate(items, lots, config=cfg)
        by_sku = {it.sku_id: it for it in res.items}
        self.assertGreater(
            by_sku["NEAR-CLOSE"].redline_proximity,
            by_sku["NEAR-FAR"].redline_proximity,
        )
        self.assertGreaterEqual(
            by_sku["NEAR-CLOSE"].urgency_shift_slots,
            by_sku["NEAR-FAR"].urgency_shift_slots,
        )
        self.assertLessEqual(by_sku["NEAR-CLOSE"].urgency_shift_slots, 2)

    def test_thin_tail_high_conversion_lot_cannot_beat_deep_high_demand(self) -> None:
        # M5 baseline (by debiased score rank): THIN-HOT is #5 with extreme CTR
        # on 2 units; DEEP-HIGH is #6 with 50 units and strong demand.
        items = [
            _debiased("FRESH-1", 1, remaining_hours=136.0, stock_units=30, ctr=0.30,
                      impressions=500, clicks=150, tier=1, slot=1),
            _debiased("NEAR-CLOSE", 2, remaining_hours=40.0, stock_units=22, ctr=0.22,
                      impressions=200, clicks=44),
            _debiased("FRESH-2", 3, remaining_hours=116.0, stock_units=25, ctr=0.18,
                      impressions=200, clicks=36),
            _debiased("NEAR-FAR", 4, remaining_hours=56.0, stock_units=18, ctr=0.16,
                      impressions=100, clicks=16),
            _debiased("THIN-HOT", 5, remaining_hours=120.0, stock_units=2, ctr=0.45,
                      impressions=20, clicks=9, tier=1, slot=2),
            _debiased("DEEP-HIGH", 6, remaining_hours=130.0, stock_units=50, ctr=0.25,
                      impressions=400, clicks=100, tier=4, slot=9),
        ]
        lots = [
            _surviving("FRESH-1", 136.0, stock_units=30),
            _surviving("NEAR-CLOSE", 40.0, stock_units=22),
            _surviving("FRESH-2", 116.0, stock_units=25),
            _surviving("NEAR-FAR", 56.0, stock_units=18),
            _surviving("THIN-HOT", 120.0, stock_units=2),
            _surviving("DEEP-HIGH", 130.0, stock_units=50),
        ]
        exposures = {
            "FRESH-1": _exposure("FRESH-1", 500, 150),
            "NEAR-CLOSE": _exposure("NEAR-CLOSE", 200, 44),
            "FRESH-2": _exposure("FRESH-2", 200, 36),
            "NEAR-FAR": _exposure("NEAR-FAR", 100, 16),
            "THIN-HOT": _exposure("THIN-HOT", 20, 9),
            "DEEP-HIGH": _exposure("DEEP-HIGH", 400, 100),
        }
        _, res = _adjudicate(items, lots, exposures)
        ranks = {it.sku_id: it.final_rank for it in res.items}
        self.assertLess(ranks["DEEP-HIGH"], ranks["THIN-HOT"])
        thin = next(it for it in res.items if it.sku_id == "THIN-HOT")
        deep = next(it for it in res.items if it.sku_id == "DEEP-HIGH")
        self.assertEqual(thin.depth_class, "THIN_TAIL")
        self.assertEqual(deep.depth_class, "DEEP_STOCK")
        self.assertTrue(deep.demand_high)
        self.assertTrue(thin.depth_guard_applied)
        self.assertIn("THIN_TAIL_DEPTH_GUARD", thin.decision_reasons)
        self.assertGreaterEqual(res.depth_guard_interventions, 1)
        # Every guarded pair respects the order in the delivered list.
        for thin_item in res.items:
            if thin_item.depth_class == "THIN_TAIL":
                for deep_item in res.items:
                    if deep_item.depth_class == "DEEP_STOCK" and deep_item.demand_high:
                        self.assertLess(deep_item.final_rank, thin_item.final_rank)

    def test_depth_guard_can_be_disabled_and_then_key_order_stands(self) -> None:
        items = [
            _debiased("THIN-HOT", 1, remaining_hours=120.0, stock_units=2, ctr=0.45,
                      impressions=20, clicks=9),
            _debiased("DEEP-HIGH", 2, remaining_hours=130.0, stock_units=50, ctr=0.25,
                      impressions=400, clicks=100),
        ]
        lots = [
            _surviving("THIN-HOT", 120.0, stock_units=2),
            _surviving("DEEP-HIGH", 130.0, stock_units=50),
        ]
        exposures = {
            "THIN-HOT": _exposure("THIN-HOT", 20, 9),
            "DEEP-HIGH": _exposure("DEEP-HIGH", 400, 100),
        }
        guarded_cfg = FreshnessAdjudicationConfig(enforce_depth_guard=True)
        _, guarded = _adjudicate(items, lots, exposures, config=guarded_cfg)
        self.assertEqual([it.sku_id for it in guarded.items], ["DEEP-HIGH", "THIN-HOT"])

        open_cfg = FreshnessAdjudicationConfig(enforce_depth_guard=False)
        _, open_res = _adjudicate(items, lots, exposures, config=open_cfg)
        # Without the guard the bounded key order (identical keys, baseline tie)
        # keeps the M5 order where THIN-HOT is #1.
        self.assertEqual([it.sku_id for it in open_res.items], ["THIN-HOT", "DEEP-HIGH"])

    def test_redline_revalidation_excludes_newly_crossed_lot(self) -> None:
        items = [
            _debiased("STILL-OK", 1, remaining_hours=120.0, stock_units=20),
            _debiased("CROSSED-NEW", 2, remaining_hours=40.0, stock_units=22),
        ]
        # Policy redline tightened from 36 to 42 between runs.
        lots = [
            _surviving("STILL-OK", 120.0, redline=42.0, stock_units=20),
            _surviving("CROSSED-NEW", 40.0, redline=42.0, stock_units=22),
        ]
        _, res = _adjudicate(items, lots)
        self.assertEqual([it.sku_id for it in res.items], ["STILL-OK"])
        self.assertEqual(
            [c.sku_id for c in res.crossed_out_items], ["CROSSED-NEW"]
        )
        self.assertEqual(
            res.crossed_out_items[0].reason_code, "REDLINE_CROSSED_AFTER_RULE_UPDATE"
        )
        self.assertEqual(
            [it.sku_id for it in res.recommended_items], ["STILL-OK"]
        )

    def test_disabled_adjudication_returns_baseline_order_without_guards(self) -> None:
        cfg = FreshnessAdjudicationConfig(enabled=False)
        items = [
            _debiased("THIN-HOT", 1, remaining_hours=120.0, stock_units=2, ctr=0.45,
                      impressions=20, clicks=9),
            _debiased("DEEP-HIGH", 2, remaining_hours=130.0, stock_units=50, ctr=0.25,
                      impressions=400, clicks=100),
        ]
        lots = [
            _surviving("THIN-HOT", 120.0, stock_units=2),
            _surviving("DEEP-HIGH", 130.0, stock_units=50),
        ]
        exposures = {
            "THIN-HOT": _exposure("THIN-HOT", 20, 9),
            "DEEP-HIGH": _exposure("DEEP-HIGH", 400, 100),
        }
        _, res = _adjudicate(items, lots, exposures, config=cfg)
        self.assertEqual([it.sku_id for it in res.items], ["THIN-HOT", "DEEP-HIGH"])
        self.assertTrue(all("ADJUDICATION_DISABLED_BASELINE_FALLBACK" in it.decision_reasons
                             for it in res.items))

    def test_cache_hits_on_identical_inputs_and_evicts_on_digest_change(self) -> None:
        items = [_debiased("SKU-1", 1, remaining_hours=120.0, stock_units=20)]
        lots = [_surviving("SKU-1", 120.0, stock_units=20)]
        service = FreshnessAdjudicatorService()
        req_v1 = FreshnessAdjudicationRequest(
            debiased_items=tuple(items),
            surviving_lots=tuple(lots),
            policy_version=1,
            policy_digest="digest-1",
            top_k=1,
            config=service.default_config,
        )
        first = service.adjudicate(req_v1)
        repeat = service.adjudicate(req_v1)
        self.assertFalse(first.cache_hit)
        self.assertTrue(repeat.cache_hit)
        self.assertEqual(service.cache_hits, 1)

        req_v2 = FreshnessAdjudicationRequest(
            debiased_items=tuple(items),
            surviving_lots=tuple(lots),
            policy_version=2,
            policy_digest="digest-2-redline-tightened",
            top_k=1,
            config=service.default_config,
        )
        second_version = service.adjudicate(req_v2)
        self.assertFalse(second_version.cache_hit)
        self.assertEqual(service.cache_invalidations, 1)
        self.assertEqual(second_version.policy_version, 2)

        # Explicit invalidation also voids the cached final ranking.
        cleared = service.invalidate_final_rankings()
        self.assertGreaterEqual(cleared, 0)
        self.assertEqual(service.cache_invalidations, 2)


class TestFreshnessAdjudicationPipelineIntegration(unittest.TestCase):
    """Full existing replenishment entry: crafted catalog -> M8 -> M7 ledger."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cold_dairy_m8_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "m8_e2e.db"
        self.export_path = self.tmp_dir / "m8_audit_v1.json"
        self.orch = DairyRecallOrchestrator(
            db_path=self.db_path,
            policy_path=POLICY_FILE,
        )
        self.payload = self._build_payload()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _build_payload() -> dict:
        def lot(sku: str, lot_id: str, produced: str, expires: str, stock: int,
                tier: int, slot: int, imp: int, clk: int, title: str) -> dict:
            return {
                "sku_id": sku,
                "lot_id": lot_id,
                "title": title,
                "category": "pasteurized_milk",
                "protein_g_per_100ml": 4.0,
                "volume_ml": 250,
                "flavors": ["原味鲜乳"],
                "cultures": ["巴氏杀菌原生乳"],
                "truck_id": "TRK-OK-01",
                "produced_at": produced,
                "expires_at": expires,
                "shelf_tier": tier,
                "slot_position": slot,
                "historical_impressions": imp,
                "historical_clicks": clk,
                "recalled": False,
                "seal_intact": True,
                "stock_units": stock,
            }

        return {
            "batch_id": "BATCH-M8-SCENARIO",
            "store_id": "CVS-M8-01",
            "evaluation_time": "2026-12-04T08:00:00Z",
            "query": "高蛋白 巴氏鲜奶 4.0g 250ml 原味鲜乳",
            "seed_flavors": ["原味鲜乳"],
            "top_k": 6,
            "truck_telemetry": [],
            "catalog_lots": [
                # R=40h vs redline 36h -> headroom 4h -> near-expiry, close to line.
                lot("DAIRY-T-NEAR", "LOT-T-NEAR",
                    "2026-12-01T00:00:00Z", "2026-12-06T00:00:00Z",
                    22, 2, 4, 200, 40,
                    "临期裁定场景 高蛋白巴氏鲜奶 4.0g乳蛋白 250ml 原味鲜乳"),
                # R=120h -> fresh, deep stock, strong demand.
                lot("DAIRY-T-FRESH", "LOT-T-FRESH",
                    "2026-12-03T00:00:00Z", "2026-12-09T08:00:00Z",
                    30, 1, 1, 400, 120,
                    "新鲜批次 娟姗高蛋白巴氏鲜奶 4.0g乳蛋白 250ml 原味鲜乳"),
                # R=168h fresh but only 2 units, extreme conversion -> thin tail.
                lot("DAIRY-T-THIN", "LOT-T-THIN",
                    "2026-12-02T08:00:00Z", "2026-12-11T08:00:00Z",
                    2, 1, 2, 12, 10,
                    "尾量批 高蛋白巴氏鲜奶 4.0g乳蛋白 250ml 原味鲜乳 限量"),
                # R=172h fresh, 60 units, strong conversion -> sufficient high demand.
                lot("DAIRY-T-DEEP", "LOT-T-DEEP",
                    "2026-12-02T12:00:00Z", "2026-12-11T12:00:00Z",
                    60, 4, 9, 600, 180,
                    "足量高需 高蛋白巴氏鲜奶 4.0g乳蛋白 250ml 原味鲜乳 家庭装"),
            ],
            "cooccurrence_edges": [
                {"source": "原味鲜乳", "target": "DAIRY-T-NEAR", "weight": 0.9},
                {"source": "原味鲜乳", "target": "DAIRY-T-FRESH", "weight": 0.9},
                {"source": "原味鲜乳", "target": "DAIRY-T-THIN", "weight": 0.9},
                {"source": "原味鲜乳", "target": "DAIRY-T-DEEP", "weight": 0.9},
            ],
        }

    def test_pipeline_delivers_adjudicated_positions_and_ledger_matches(self) -> None:
        out = self.orch.execute_batch(
            self.payload,
            ingest_telemetry=False,
            export_path=str(self.export_path),
        )

        adj = out["freshness_adjudication"]
        positions = out["restock_positions"]
        self.assertEqual(adj["policy_version"], 1)
        self.assertGreaterEqual(adj["near_expiry_count"], 1)

        sku_to_pos = {item["sku_id"]: item["final_rank"] for item in positions}
        # Ranks are contiguous delivered positions.
        self.assertEqual([item["final_rank"] for item in positions], list(range(1, len(positions) + 1)))
        self.assertIn("DAIRY-T-NEAR", sku_to_pos)

        near = next(item for item in adj["items"] if item["sku_id"] == "DAIRY-T-NEAR")
        self.assertEqual(near["freshness_class"], "NEAR_EXPIRY")
        self.assertLessEqual(near["urgency_shift_slots"], 2)
        self.assertLessEqual(near["actual_shift_slots"], 2)

        # Hard depth guard holds through the full entry regardless of M5 scores.
        self.assertLess(sku_to_pos["DAIRY-T-DEEP"], sku_to_pos["DAIRY-T-THIN"])
        thin = next(item for item in adj["items"] if item["sku_id"] == "DAIRY-T-THIN")
        self.assertTrue(thin["depth_guard_applied"])

        # Audit conservation + rank consistency.
        conservation = out["audit_record"]["conservation"]
        self.assertTrue(conservation["conservation_ok"], conservation["anomalies"])
        self.assertTrue(conservation["rank_consistency_ok"])
        self.assertEqual(out["audit_record"]["final_ranking_source"], "freshness_adjudicator")

        # 台账与位次一致: persisted ledger approved list equals delivered positions.
        ledger_list = out["audit_record"]["approved_restock_list"]
        self.assertEqual(
            [item["sku_id"] for item in ledger_list],
            [item["sku_id"] for item in positions],
        )
        self.assertEqual(
            [item["final_rank"] for item in ledger_list],
            [item["final_rank"] for item in positions],
        )

        # Atomic export carries the same final positions.
        self.assertTrue(self.export_path.is_file())
        exported = json.loads(self.export_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["sku_id"] for item in exported["approved_restock_list"]],
            [item["sku_id"] for item in positions],
        )
        self.assertTrue(exported["conservation"]["conservation_ok"])

        # WAL audit run payload round-trips the same ledger positions.
        runs = self.orch.audit_service.list_recent_runs(limit=10)
        run_payload = next(r["payload"] for r in runs if r["run_id"] == out["run_id"])
        self.assertEqual(
            [item["sku_id"] for item in run_payload["approved_restock_list"]],
            [item["sku_id"] for item in positions],
        )

    def test_redline_update_voids_old_ranking_and_new_cross_line_lot_excluded(self) -> None:
        first = self.orch.execute_batch(self.payload, ingest_telemetry=False)
        first_positions = [item["sku_id"] for item in first["restock_positions"]]
        self.assertIn("DAIRY-T-NEAR", first_positions)
        v1_digest = first["cold_chain_state"]["policy_digest"]

        # Update the pasteurized-milk redline 36h -> 42h with optimistic lock.
        state_v2 = self.orch.monitor_service.update_policy_optimistic(
            PolicyUpdateRequest(
                expected_version=1,
                cutoff_hours_overrides={"pasteurized_milk": 42.0},
            )
        )
        self.assertEqual(state_v2.version, 2)
        self.assertNotEqual(state_v2.policy_digest, v1_digest)

        second = self.orch.execute_batch(self.payload, ingest_telemetry=False)

        # Old final ranking cache was invalidated and recomputed under the new redline.
        self.assertGreaterEqual(self.orch.adjudicator_service.cache_invalidations, 1)
        self.assertFalse(second["freshness_adjudication"]["cache_hit"])
        self.assertEqual(second["freshness_adjudication"]["policy_version"], 2)
        self.assertEqual(second["audit_record"]["policy_version"], 2)

        # DAIRY-T-NEAR has R=40h <= new redline 42h -> hard blocked by M4.
        blocked = {b["sku_id"]: b for b in second["expiry_chain_filter"]["blocked_lots"]}
        self.assertIn("DAIRY-T-NEAR", blocked)
        self.assertEqual(
            blocked["DAIRY-T-NEAR"]["primary_block_reason"], "EXPIRY_REDLINE_EXPIRED"
        )

        second_positions = second["restock_positions"]
        second_skus = [item["sku_id"] for item in second_positions]
        self.assertNotIn("DAIRY-T-NEAR", second_skus)
        self.assertNotIn(
            "DAIRY-T-NEAR",
            [item["sku_id"] for item in second["audit_record"]["approved_restock_list"]],
        )
        # The new cross-line lot is recorded in the rejected ledger.
        rejected_skus = {
            item["sku_id"] for item in second["audit_record"]["rejected_lot_records"]
        }
        self.assertIn("DAIRY-T-NEAR", rejected_skus)

        conservation = second["audit_record"]["conservation"]
        self.assertTrue(conservation["conservation_ok"], conservation["anomalies"])
        self.assertTrue(conservation["rank_consistency_ok"])

        # Ledger and positions stay identical after recomputation.
        self.assertEqual(
            [item["sku_id"] for item in second["audit_record"]["approved_restock_list"]],
            second_skus,
        )
        self.assertEqual(
            [item["final_rank"] for item in second["audit_record"]["approved_restock_list"]],
            [item["final_rank"] for item in second_positions],
        )

        # The persisted latest audit run for this run id carries the recomputed list.
        runs = self.orch.audit_service.list_recent_runs(limit=10)
        run_payload = next(r["payload"] for r in runs if r["run_id"] == second["run_id"])
        self.assertNotIn(
            "DAIRY-T-NEAR",
            [item["sku_id"] for item in run_payload["approved_restock_list"]],
        )
        self.assertEqual(run_payload["policy_digest"], state_v2.policy_digest)


if __name__ == "__main__":
    unittest.main()
