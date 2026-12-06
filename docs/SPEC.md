# 接口契约与数据规范 (`cold_dairy_recall`)

## 1. 核心数据对象

### 1.1 乳品批次输入 (`catalog_lots[]`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `sku_id` | `str` | 低温乳品唯一商品编码（如 `DAIRY-PM-400`） |
| `lot_id` | `str` | 生产批次号（如 `LOT-20261203-A01`） |
| `title` | `str` | 商品名称、乳蛋白含量及包装规格描述 |
| `category` | `str` | 品类：`pasteurized_milk` / `chilled_yogurt` / `fermented_drink` |
| `protein_g_per_100ml` | `float` | 每 100ml/100g 乳蛋白含量（克） |
| `volume_ml` | `int` | 包装净含量（ml 或 g） |
| `flavors` | `list[str]` | 风味标签列表 |
| `cultures` | `list[str]` | 发酵菌种列表（如保加利亚乳杆菌、动物双歧杆菌） |
| `truck_id` | `str` | 承运冷藏车编号 |
| `produced_at` | `str` | 生产时间（UTC ISO-8601） |
| `expires_at` | `str` | 到期时间（UTC ISO-8601） |
| `shelf_tier` | `int` | 便利店风幕冷柜层级（1 为视线黄金层，4 为底层） |
| `slot_position` | `int` | 货架展示槽位序号（从 1 开始） |
| `historical_impressions` | `int` | 历史货架曝光次数 |
| `historical_clicks` | `int` | 历史补货选中/动销点击次数 |
| `recalled` | `bool` | 是否处于厂家召回锁定状态 |
| `seal_intact` | `bool` | 冷藏封装完整性检测是否通过 |
| `stock_units` | `int` | 仓库可调拨库存件数 |

### 1.2 冷链策略状态快照 (`ColdChainStateSnapshot`)

存储于 SQLite WAL 表 `coldchain_policy_state`：

- `policy_key` (`str`): 策略主键（默认 `default_chilled_dairy_policy`）
- `version` (`int`): 单调递增乐观锁版本号
- `max_safe_temp_c` / `min_safe_temp_c` / `severe_breach_temp_c` (`float`): 冷藏安全温度区间与严重超温阈值
- `max_excursion_minutes` (`int`): 允许持续超温时长上限（分钟）
- `cutoff_hours_by_category` (`dict[str, float]`): 各乳品品类的临期禁售红线小时数
- `breached_trucks` (`list[str]`): 当前已被判冷链断链的冷藏车集合（排序去重）
- `policy_digest` (`str`): 键顺序无关的规范 JSON SHA-256 摘要，作为下游缓存失效与审计血缘锚点

## 2. 合规硬拦截规则优先级

`expiry_chain_filter` 对所有候选批次按固定优先级裁决：

1. `P0` `CHAIN_THERMAL_BREACH`：承运车 `truck_id` 位于已提交的 `breached_trucks` 集合中
2. `P1` `LOT_RECALL_HOLD`：批次处于厂家召回锁定
3. `P2` `EXPIRY_REDLINE_EXPIRED`：评估时刻不满足半开区间 `[produced_at, expires_at - cutoff_hours)` 中的右开边界（即 `eval_time >= hard_cutoff_at`）
4. `P3` `FUTURE_PRODUCTION_LOT`：评估时刻早于生产时间（`eval_time < produced_at`）
5. `P4` `SEAL_INTEGRITY_FAIL`：冷藏封装破损
6. `P5` `ZERO_STOCK_UNAVAILABLE`：可补库存为 0

## 3. 候选守恒与审计血缘不变量

`restock_audit_trail` 每次落盘均核验以下硬不变量：

- **分区互斥**：`approved_skus`、`blocked_skus` 与 `truncated_skus` 两两交集必须为空，禁售批次绝不可泄漏至推荐单或截断溢出区。
- **数量守恒**：`len(fused_skus) == len(approved_skus) + len(blocked_in_fused_skus) + len(truncated_skus)`。
- **版本血缘一致**：M6 状态快照、M3 融合结果、M4 拦截结果与 M5 纠偏结果的 `policy_version` 与 `policy_digest` 必须完全一致。
- **原子落盘**：审计 JSON 导出采用同目录临时文件写入、`flush`、`os.fsync` 后执行 `os.replace`，确保不会出现半写入残缺文件。

## 4. M8 鲜度-库存深度终排裁定契约 (`freshness_adjudicator`)

M8 是现有补货入口链路（M1→M2→M3→M4→M5）之后、M7 台账之前的**终排位次裁定层**。M5 输出的 `DebiasedRestockItem.final_rank` 是纠偏基线位次（`base_rank`），M8 不改动 M1–M5 任何既有输出，只在其全量有序集合上做有界重排并重新切分 `recommended_items`（Top-K 交付单）与 `truncated_items`（溢出区）。

### 4.1 裁定因子与配置 (`configs/dairy_coldchain_policy.json#freshness_adjudication`)

| 配置键 | 默认值 | 含义 |
| --- | --- | --- |
| `enabled` | `true` | 总开关；关闭时 M8 原样回退 M5 基线顺序，原因码 `ADJUDICATION_DISABLED_BASELINE_FALLBACK` |
| `near_expiry_band_hours` | `24.0` | 红线裕度 `headroom = remaining_hours - 品类红线小时数` 落入 `(0, band]` 即判为 `NEAR_EXPIRY` 临期批；`headroom >= band` 为 `FRESH` 新鲜批 |
| `max_forward_slots` | `2` | 临期批相对 M5 基线最多可前移的位次数（有限前移硬上限） |
| `thin_tail_stock_units` | `5` | `stock_units <=` 该值判为 `THIN_TAIL` 库存极薄尾量批 |
| `deep_stock_units` | `20` | `stock_units >=` 该值判为 `DEEP_STOCK` 足量批（两阈值之间为 `NORMAL_STOCK`） |
| `high_demand_ctr` | `0.20` | M5 Beta 平滑 CTR 达到该值视为高需求证据 |
| `high_demand_clicks` | `30` | 或历史点击数达到该值视为高需求证据（二者满足其一） |
| `enforce_depth_guard` | `true` | 是否启用尾量批-足量高需品硬护栏 |
| `revalidate_redline` | `true` | 用当前品类红线对 M8 输入再校验一次，`remaining_hours <= redline_hours` 的批次判为新跨线并剔除 |

### 4.2 确定性裁定规则

1. **红线贴近度**：`proximity = clamp(1 - headroom / band, 0, 1)`；`headroom <= 0` 时 `proximity = 1`（该批应已被 M4 半开区间拦截，M8 再校验会将其移入 `crossed_out_items`）。
2. **有限前移预算**：仅 `NEAR_EXPIRY` 批次获得整数前移预算 `urgency_shift_slots = min(max_forward_slots, floor(proximity * max_forward_slots + 1e-9))`，随贴近度单调不减且永不超过上限。
3. **有界重排键**：`order_key = base_rank - urgency_shift_slots`，排序元组为 `(order_key, -urgency_shift_slots, base_rank, sku_id, lot_id)`。因此任一批次在鲜度键序中的前移不超过其预算（即不超过 `max_forward_slots` 个位次）；新鲜批预算为 0，凭基线位次与平局裁决保留基本优势，临期批不能无限跃升。
4. **库存深度硬护栏**：对每一对 `(THIN_TAIL 尾量批 T, DEEP_STOCK 且 demand_high 的足量高需批 D)`，终排必须满足 `D.final_rank < T.final_rank`。实现为在鲜度键序之上做带优先级的确定性拓扑线性化：尾量批在所有足量高需锚点落位前不可出列；被护栏实际压制的尾量批置 `depth_guard_applied=true` 并追加原因码 `THIN_TAIL_DEPTH_GUARD`。该护栏使极薄尾量批无法只凭曝光/转化（M5 的 CTR/IPS 抬升）压过足量高需品。
5. **新跨线剔除**：红线规则更新后，M6 `policy_digest` 变化 → M4 按新红线拦截（主因 `EXPIRY_REDLINE_EXPIRED`）；M8 缓存按 digest 失效并以新红线重算，且自身再校验把任何 `remaining <= redline` 的输入放入 `crossed_out_items`（原因码 `REDLINE_CROSSED_AFTER_RULE_UPDATE`），绝不进入 `items/recommended_items/truncated_items`。
6. **位次交付**：`FreshnessAdjudicationResult.recommended_items` 即现补货入口交付的补货位次，`final_rank` 从 1 连续编号；`actual_shift_slots = base_rank - final_rank`（正为前移、负为被护栏/重排后置）。

### 4.3 输出与台账一致性

- 编排器响应新增 `freshness_adjudication`（及同内容别名键 `freshness_adjudicator`）与顶层 `restock_positions`（= `recommended_items` 的 `to_dict()` 列表）。
- M7 `RestockAuditRequest` 增加可选 `adjudication_result`；接入后台账 `approved_restock_list` 直接持久化 M8 `recommended_items` 字典（含 `final_rank`），`final_ranking_source="freshness_adjudicator"`，并保留 `baseline_restock_list`（M5 Top-K 基线）用于血缘对照。
- `AuditConservationReport` 新增 `rank_consistency_ok`：M8 场景下校验交付位次为连续 `1..K` 且列表槽位与 `final_rank` 一致；版本血缘集合额外包含 `freshness_adjudication` 的 `policy_version/policy_digest`，必须与 M6/M3/M4/M5 完全一致。
- M8 服务维护按完整输入指纹键控的终排缓存：相同输入重复调用返回 `cache_hit=true`；`policy_digest` 变化时清空旧终排并累加 `cache_invalidations`（与 M3 缓存失效同构），也可显式调用 `invalidate_final_rankings()`。

## 5. HTTP 诊断与推理接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 返回服务健康状态、SQLite `journal_mode`、当前 `policy_version` 与 `policy_digest` |
| `GET` | `/routes` | 返回全部已注册 HTTP 端点清单 |
| `GET` | `/api/coldchain/state` | 查询 SQLite WAL 中最新的冷链策略快照与近期车温事件 |
| `POST` | `/api/coldchain/breach` | 提交冷链车温观测事件；支持 `expected_version` 乐观锁，冲突时返回 `409 Conflict` |
| `POST` | `/api/coldchain/policy` | 乐观锁更新温度阈值、品类临期红线或解除断链车次，冲突返回 `409 Conflict` |
| `POST` | `/api/recall/bm25` | 调用 M1 执行低温乳品 BM25 文本召回 |
| `POST` | `/api/recall/flavor-graph` | 调用 M2 执行口味与发酵菌种协同图召回 |
| `POST` | `/api/recall/pipeline` | 执行 M1→M2→M3→M4→M5→M8→M7 全链路补货召回、鲜度/库存深度终排裁定与审计落盘；终排位次见 `freshness_adjudication.recommended_items` / `restock_positions` |
| `GET` | `/api/audit/runs` | 查询 SQLite WAL 中近期补货审计记录 |

## 6. CLI 子命令

- `python3 -m cold_dairy_recall.cli demo`：运行正常冷链目录样例并输出完整 JSON 结果
- `python3 -m cold_dairy_recall.cli degraded`：运行含断链、临期边界、零方差与空查询探测的退化样例
- `python3 -m cold_dairy_recall.cli recall --catalog <path> [--query ...] [--seed-flavors ...] [--top-k N]`：自定义目录召回
- `python3 -m cold_dairy_recall.cli report-temp-breach --truck-id <id> --temp-c <float> [--expected-version N]`：提交冷链车温超温告警
