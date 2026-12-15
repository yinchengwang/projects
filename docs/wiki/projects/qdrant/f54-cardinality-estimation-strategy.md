---
project: qdrant
feature: cardinality-estimation-strategy
title: 过滤估选：estimate_cardinality 三段判定
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/field_index/mod.rs
    symbols: [CardinalityEstimation, PrimaryCondition, PayloadBlockCondition, exact, unknown, bounded_by]
  - path: lib/segment/src/index/query_estimator.rs
    symbols: [adjust_to_available_vectors, adjust_for_deferred_points, estimate_filter, combine_must_estimations, combine_should_estimations, invert_estimation]
  - path: lib/segment/src/index/struct_payload_index/read_view/filtering.rs
    symbols: [condition_cardinality, estimate_field_condition, count_primary_candidates]
  - path: lib/segment/src/index/hnsw_index/hnsw/read_view/dispatch.rs
    symbols: [search, full_scan_threshold, sample_check_cardinality, search_vectors_plain, search_vectors_with_graph_filtered]
  - path: lib/segment/src/index/sample_estimation.rs
    symbols: [sample_check_cardinality, confidence_agresti_coull_interval, MAX_ESTIMATED_POINTS]
  - path: lib/segment/src/index/hnsw_index/hnsw/read_view/filter_checks.rs
    symbols: [filter_checks, graph_filter_checks]
---

# 过滤估选：estimate_cardinality 三段判定

## 先讲个场景

一个 HNSW 索引里有几百万个点，用户查询时带一个过滤条件——比如"城市等于上海"。数据库有两条路可走：一条是先把满足过滤的点集从 payload 索引里取出来，逐点算距离（精确扫描）；另一条是在 HNSW 图上按过滤条件游走，边走边筛（带过滤图搜索）。前者点少时快，后者点多时快。问题在于查询发起时并不知道这个过滤条件到底命中多少点——那正是要查出来的东西。

qdrant 的办法是先做一个便宜的估算：`payload_index.estimate_cardinality` 返回的是一个区间 `{min, exp, max}`，而不是一个精确数字。区间来自各字段索引的分档计数与逻辑组合：一个条件的估算可能是 1 万到 3 万，另一个条件的估算可能是 2 万到 2.5 万，组合后区间进一步收窄。接下来用 `full_scan_threshold` 这把尺子去量这个区间：上限比阈值还小，说明命中集合铁定小，走精确扫描；下限比阈值还大，说明命中集合铁定大，走图搜索；如果区间跨过阈值、两头都不能拍板，就退一步做样本采样，用少量抽样点判断到底哪边更可能。三段判定由此得名。

<figure class="wiki-viz" data-viz="qdrant-cardinality-three-way-fork" data-kind="flow-chart" data-title="按估算上下界选扫描或图搜索的三段分叉图"></figure>

## 一句话职责

带过滤的 HNSW 搜索先用 `payload_index.estimate_cardinality` 取一个 `{min, exp, max}` 区间，经 `adjust_to_available_vectors` 按可用向量数校正，再与 `full_scan_threshold` 比较：上限低于阈值走精确扫描，下限高于阈值走带过滤图搜索，区间跨阈值时用 `sample_check_cardinality` 采样定夺，从而避免用一个点估计选错策略。

## 机制是什么

### 它解决什么

**第一，用区间代替点估计。** 一个过滤条件的命中数很少是精确的：直方图分档、倒排桶长度、删除点残留都带来不确定性。`CardinalityEstimation` 因此存三个数：`min`（最好情况下最少命中）、`exp`（假设均匀分布的期望值）、`max`（最坏情况下最多命中）。`exact(count)` 让三者相等，`unknown(total)` 给出 `{0, total/2, total}`。区间越窄，策略选择越有把握；区间跨过阈值，就明确承认"算不准，需要再验"。

**第二，把 payload 层面的估算校正到向量层面。** payload 索引数的是点，但搜索面对的是某个命名向量在段内的可用向量数。删除点可能还有 payload 却已没有向量，`available_vectors` 与 `available_points` 不一定相等。`adjust_to_available_vectors` 把估算区间缩放到向量数上：`min` 减去"可能全被删掉的向量数"，`max` 取 `estimation.max`、`available_vectors`、`available_points` 三者最小，`exp` 按可用比例缩放后 `clamp` 回 `[min, max]`。它还特意处理了 append-only 克隆场景下 `available_vectors > available_points` 的反常输入，把概率钳到 1.0。

**第三，三段判定只在模糊地带才付出采样成本。** 段内 `search` 拿到校正后的区间：`max < full_scan_threshold` 直接走 `search_vectors_plain`；`min > full_scan_threshold` 直接走 `search_vectors_with_graph_filtered`；否则进入 `sample_check_cardinality`，从 id_tracker 抽样（默认最多 1000 个点），用 Agresti–Coull 置信区间判断命中比例是显著高于还是低于阈值。采样一旦能拍板就返回，省掉全量校验。

### 它不解决什么

- **不返回命中点集。** 估算只给数量区间；真正取点靠 `primary_clauses` 指向的索引位图逐点过滤，或靠图搜索边走边筛。
- **不保证精确。** `exp` 假设数据均匀分布；倾斜分布下可能偏得离谱，所以代码保留 min/max 两端做保守决策。
- **不决策分片级路由。** 这是段内的搜索策略选择；跨分片的扇出由 Collection/Shard 层负责。
- **不缓存估算结果。** 每次带过滤的搜索重新算一次；区间本身构造很便宜（几次位图计数），缓存反而会随写入失效。
- **不替 ACORN 决策。** 选完图搜索后，`filtered_graph_algorithm` 再用 `exp / available_vector_count` 的选择性决定走普通 HNSW 还是 ACORN，那是下一层的事。

### 上下游是谁

- **估算层**：`query_estimator.rs` 的 `estimate_filter`、`combine_must_estimations`、`combine_should_estimations`、`invert_estimation`，把 Filter 的 must/should/must_not/min_should 四组条件组合成一个区间。
- **字段层**：`struct_payload_index/read_view/filtering.rs` 的 `condition_cardinality` 按条件类型分派——字段条件查 `estimate_field_condition`，HasId 解析成内部偏移后给 exact 区间，HasVector 查向量数，IsEmpty/IsNull 退到 `unknown`。
- **校正层**：`adjust_to_available_vectors` 与 `adjust_for_deferred_points`，把点数区间缩放到可见向量区间。
- **决策层**：`hnsw/read_view/dispatch.rs` 的 `search` 做三段分叉，`sample_estimation.rs` 提供采样裁判，`filter_checks.rs` 估算图搜索的预期过滤检查次数。

<figure class="wiki-viz" data-viz="qdrant-cardinality-interval-state" data-kind="collection-state" data-title="各索引 CardinalityEstimation 拼出的区间状态"></figure>

## 数据结构长什么样

### CardinalityEstimation：一个区间加一组主条件

`CardinalityEstimation` 有四个字段：`primary_clauses: Vec<PrimaryCondition>`（可作为主选择的条件）、`min`、`exp`、`max`。`PrimaryCondition` 几型：`Condition(FieldCondition)`（某个字段条件对应的索引位图）、`Ids(ResolvedHasId)`（已解析成内部偏移的 id 集合）、`HasVector`（某命名向量存在的点）、`Points(ResolvedPoints)`（已物化的一组点）。主条件的用途是"先按这个索引取一批候选点，再对其余条件逐点校验"——比如 `has_id` 条件解析出 3 个内部偏移后，可以直接把这 3 个偏移作为主选择，`min=exp=max=3`。`bounded_by(population)` 把三个数都钳到总点数以内，防御 payload 索引仍计着已删点的情况。`with_primary_clause` 给估算追加一条主条件；`is_primary` 判断某条件是否已被主条件覆盖，供优化器决定是否还需要逐点校验它。`unknown(total)` 给 `{0, total/2, total}`，是没索引字段的兜底区间。

### 四种组合子的区间算术

`estimate_filter` 把 Filter 拆成四组：`must`（全满足）走 `combine_must_estimations`：min 用容斥下界 `Σmin - (n-1)·total`（截断到 0），max 取各条件 max 的最小值，exp 取各条件概率的乘积乘 total；`should`（任一满足）走 `combine_should_estimations`：min 取各条件 min 的最大值，max 取各 max 之和（钳到 total），exp 用补集公式 `1 - Π(1 - pᵢ)`；`min_should`（至少 k 个满足）枚举所有 k 元组合先算交集再按 should 合并；`must_not` 走 `invert_estimation` 把区间翻过来（min = total - max，max = total - min）。四组最后再按 must 组合一次。每个子条件都先 `bounded_by(total)`，保证概率计算落在 `[0,1]`。

### adjust_to_available_vectors：从点到向量的缩放

函数签名 `(estimation, available_vectors, available_points)`。任一个为 0 就返回全 0 区间。先 `bounded_by(available_points)`，再算 `deleted = available_points - available_vectors`（saturating）：`min' = min.saturating_sub(deleted)`（最坏情况下被删的全是命中点），`max' = min(max, available_vectors, available_points)`（最坏情况下被删的全不命中）。`availability_prob = min(available_vectors/available_points, 1.0)`，`exp' = round(exp · prob).clamp(min', max')`。注释专门记了两类历史 bug：payload 索引可能把 tombstone 计进去导致 `min > max`，以及 append-only 克隆让向量数超过点数——两种都靠显式钳位修复，而不是靠 `debug_assert` 了事。

### sample_check_cardinality：置信区间裁判

`confidence_agresti_coull_interval(trials, positive, total)` 用 z=2 的 Agresti–Coull 区间：先修正样本量 `n̂ = trials + z²` 与比例 `p̂ = (positive + z²/2)/n̂`，再算半宽 `z·√(p̂(1-p̂)/n̂)`，返回 `(p̂·total, interval·total)`。采样循环最多取 `MAX_ESTIMATED_POINTS=1000` 个 id，每检查一个就重算区间：若 `exp - interval > threshold` 就能确定命中数高于阈值，返回 true（走图）；若 `exp + interval < threshold` 则确定低于，返回 false（走扫描）。一千个都还没分出胜负就按 `exp > threshold` 兜底。

`full_scan_threshold` 的双重身份也写在数据侧：`HnswConfig` 里的这一个字段，既是无过滤路径"小段不建图"的规模线，也是带过滤路径"命中少就扫描"的策略线。`filter_checks.rs` 的 `filter_checks` 还拿它当判断基准：若 `cardinality.max` 低于阈值，`FilterChecks` 直接返回 `Full`（意味着图搜索的每条边都要查过滤）；若 min 也在阈值附近，还要为采样额外预留 `MAX_ESTIMATED_POINTS` 次检查。一个配置项贯穿估算、决策与执行三处，改动时三处行为一起变。

<figure class="wiki-viz" data-viz="qdrant-cardinality-estimate-error-diff" data-kind="state-diff" data-title="估算偏高与偏低时策略选错的后果差异图"></figure>

## 怎么实现的

### 第一步：搜索入口先分有过滤无过滤

`HNSWIndexReadView::search` 开头处理 `top == 0` 与 HNSW 被禁用的情况（`m == 0 && payload_m == 0`），并检查 `params.exact`——exact 请求一律绕开图索引。无过滤分支只比较可用向量数与 `full_scan_threshold` 就决定走 `search_plain_unfiltered_batched` 还是图搜索。带过滤分支才是三段判定的舞台。

### 第二步：算一次 payload 层估算

带过滤分支先取 `available_vector_count`，然后 `payload_index.estimate_cardinality(query_filter)`。这一句背后是 `estimate_filter` 对 Filter 四组条件的递归组合，最终由各字段索引的 `estimate_cardinality` 给出分档计数。注释强调这个估算在所有策略之前只做一次：对 `has_id` 这类需要外部 id 到内部偏移解析的条件，估算阶段做的解析结果会被后续精确扫描复用，不重复付出解析成本。

### 第三步：校正到向量维度

`adjust_to_available_vectors(query_point_cardinality, available_vector_count, id_tracker.available_point_count())` 把点数区间变成向量区间。这一步不可省：若段内已删除大量点但 payload 索引还留着它们的字段值，直接用未校正的 `max` 可能 wrongly 小于阈值，把本该走图搜索的查询送进精确扫描，白白扫一遍大段。校正后区间变成 `{min', exp', max'}`。

### 第四步：exact 与禁用图短路

`exact || is_hnsw_disabled` 直接返回 `search_vectors_plain`，并把校正后的区间传下去——精确扫描需要它来估计要检查多少点、以及能否用主条件定位候选。这条短路排在三段判定之前：用户明确要精确结果时，估算只用来优化扫描过程，不用来选图。

### 第五步：第一段——上限低于阈值走精确扫描

`query_cardinality.max < full_scan_threshold` 意味着即便最坏情况命中数也不到阈值，图索引的优势发挥不出来，直接 `search_vectors_plain`。计时归到 `small_cardinality` 遥测计数器。这个判断只用 max 不用 exp：估算再偏，只要上界可信地低，扫描就是安全选择。

### 第六步：第二段——下限高于阈值走图搜索

`query_cardinality.min > full_scan_threshold` 意味着最好情况命中数也超过阈值，精确扫描要逐点算几万次距离，图搜索更划算。直接 `search_vectors_with_graph_filtered`，它先按选择性挑 HNSW 或 ACORN（`filtered_graph_algorithm`），再调 `resolve_for_query_vectors` 决定是否把过滤条件预先物化成点集——多查询向量时图搜索会重复检查同一批点，先解析可能更省。

### 第七步：第三段——区间跨阈值时采样

两个条件都不成立，说明区间把阈值夹在中间。代码先 `filter_context_for_serial_checks` 把可能读盘的过滤条件预读一遍（几百个样本逐个随机读远不如一次顺序读），再调 `sample_check_cardinality(id_tracker.sample_ids(deleted_bitslice), |idx| filter_context.check(idx), threshold, available_vector_count)`。采样点从可用向量里抽， deleted 的排除在外——与校正后的总点数口径一致。返回 true 走图，false 走扫描，两边都把同一个校正区间传下去。

### 第八步：采样为什么用置信区间而不是简单比例

`sample_check_cardinality` 每检查一个样本就重算 Agresti–Coull 区间。如果只看命中率，前几个样本碰巧全命中就会误判"命中很多"。置信区间把样本量的不确定性算进去：样本少时区间很宽，不会轻易跨过阈值；样本多时区间收窄，判断才果断。z=2 约对应 95% 置信度，是启发式选择而非严格统计检验。1000 个样本上限保证采样本身不会比它要避免的全扫还贵。

### 第九步：估算区间的构造细节

`estimate_field_condition` 先把条件 key 扩展成完整路径（嵌套字段要拼前缀），再在 `field_indexes` 里找该字段的索引，逐个调 `estimate_cardinality`，取第一个返回 Some 的。若字段没建索引，`condition_cardinality` 用 `CardinalityEstimation::unknown(available_points)` 兜底——区间 `{0, total/2, total}` 几乎必然跨阈值，于是自然落到采样段。这正是"没索引的字段过滤慢"的机制根源：估算模糊导致每次都要采样。

### 第十步：主条件如何影响实际取点

估算里的 `primary_clauses` 不只是副产品。`count_primary_candidates` 用各主条件的期望命中数之和估计"先取多少候选再过其余条件"；精确扫描据此决定要不要物化候选集。例如 `has_id` 条件解析出的 `ResolvedHasId` 带排好序的内部偏移数组，精确扫描直接按这些偏移取点，完全不扫全段。估算的价值因此不只是选扫描还是选图，还在于给扫描一条捷径。

### 第十一步：图搜索后的二次决策

走图搜索后，`filtered_graph_algorithm` 用 `exp / available_vector_count` 算选择性，若启用了 ACORN 且选择性不超过 `max_selectivity`（默认 `ACORN_MAX_SELECTIVITY_DEFAULT`），就选 ACORN 算法；否则普通 HNSW。注意这里用的是 `exp` 而不是 `max`：二次决策允许基于期望值，因为它只影响图内游走规则，不会像"扫描 vs 图"那样造成数量级的性能反转。`graph_filter_checks` 还用区间估算图搜索要检查多少点，供多向量查询决定是否预解析过滤。

### 第十二步：估算失真的容错

代码对估算偏差并非无防备。`bounded_by`、`adjust_to_available_vectors` 里的多次 `min`/`clamp`、采样段的兜底判断，都在防止一个错误估算直接导致灾难性策略选择。最坏情况是：估算说"小"实际"大"，走了精确扫描——慢但召回正确；估算说"大"实际"小"，走了图搜索——图上游走会检查很多不合格邻居，仍然能找到合格点，只是慢。两种错误都不丢结果，只亏性能，这正是区间估算 tolerable 的根本原因。

## 一次操作里数据怎么变

### 一条带过滤查询从请求到策略

用户请求"城市=上海，取最近 10 个点"。入口拿到 Filter 对象与 `top=10` → 确认 HNSW 已建、非 exact → `estimate_cardinality(Filter)`：`must` 组里 `city=上海` 的字段索引返回 `{min=8000, exp=12000, max=20000}` → `adjust_to_available_vectors` 发现段内可用向量 90 万、可用点 100 万，deleted=10 万，`min'=0`（8000-10万截断）、`exp'=10800`、`max'=20000` → 与 `full_scan_threshold=10000` 比较：max=20000 不小于，min=0 不大于，落进采样段 → 抽 1000 个可用向量，约 1.1% 命中，置信区间上界仍低于 10000 → 判定走精确扫描。整条链上估算值被改写了一次，区间被缩放了一次，最后由采样拍板。

### 估算明确落在一侧

同一集合查"城市=一个不存在的小镇"：字段索引返回 `{0, 12, 40}`，校正后 max=40 < 10000 → 第一段直接精确扫描，没有采样开销。反之查"城市非空的所有点"：`{min=800000, exp=890000, max=900000}`，min 远大于阈值 → 第二段直接图搜索。这两种情况都不付采样成本，体现了区间的价值：能拍板时不加任何额外工作。

### 字段没建索引时

查"标签含 VIP"但标签字段没建索引：`estimate_field_condition` 返回 None → `condition_cardinality` 给 `unknown(1000000) = {0, 500000, 1000000}` → 校正后区间仍跨阈值 → 采样段。若过滤实际命中 1% ，采样几百个就能判定走扫描；若命中 60%，采样几十个就判定走图。没索引的代价是每次查询都要采样，而不是每次都全扫——采样上限 1000 让这个代价可控。

### 估算偏高与偏低的实际后果

假设真实命中 2 万、阈值 1 万，但估算给出 max=8 千（偏低）：第一段误判走精确扫描，逐点算 2 万次距离，比图搜索慢几倍，但结果完整。反过来真实命中 5 千、估算给出 min=1.2 万（偏高）：第二段误判走图搜索，图上游走撞到大量不合格邻居被 `Bm25Accept`/过滤挡掉，检查次数暴涨，但仍能游走到合格点，召回不丢。这就是为什么代码敢用区间快速拍板：错误只伤延迟，不伤正确性。

### 主条件被复用

查询同时带"id 在给定集合里"与"城市=上海"：`has_id` 的 `condition_cardinality` 把外部 id 解析成内部偏移，返回 exact 区间并附 `PrimaryCondition::Ids(ResolvedHasId)`。后续精确扫描直接用这些偏移取点，城市条件只在这几个点上校验。估算阶段做的 id 解析在这里被复用，避免了两次哈希查找。

## 关键取舍

**区间宽度 vs 采样成本。** 估算越精确（区间越窄），越可能直接拍板、省掉采样；但要精确就得维护更细的分档统计。qdrant 选择用粗粒度区间加 1000 样本兜底，把复杂度放在"聪明的兜底"上，而不是"昂贵的统计"上。

**阈值两侧的非对称代价。** 误判"小"走扫描慢但结果准；误判"大"走图搜索检查多但也结果准。两者都不丢召回，所以可以用较激进的区间判断，不必为小概率误判预留过大余量。

**校正的保守性 vs 浪费。** `adjust_to_available_vectors` 用最坏假设（删的全命中或全不命中）撑开区间，可能让本可拍板的查询落进采样段；换来的是删除密集段不会选错策略。这是"宁可多采样，不可选错路"的取舍。

**预读过滤 vs 逐个随机读。** 采样段先 `filter_context_for_serial_checks` 预读冷索引，把几百次潜在随机读变成一次顺序读；代价是预读可能白做——若前几个样本就拍板了。用一次顺序读换采样路径的稳定延迟，是划算的。

**估算复用 vs 代码分层。** `estimate_cardinality` 的结果既喂给策略选择，也喂给精确扫描的候选数估计与图搜索的选择性判断；一个估算横跨三层。好处是只算一次，坏处是任何一层对区间语义的误解都会连带影响其他层——所以 `CardinalityEstimation` 的字段注释写得格外详细。

## 边界与常见误解

- **以为估算返回的是一个数字。** 不是。返回 `{min, exp, max}` 区间加 `primary_clauses`；三段判定正是靠区间的两端与阈值比较，中间落空才采样。
- **以为 `exp` 就是命中数。** `exp` 假设数据均匀分布，倾斜数据下可能差很远；代码决策主要看 min/max 两端，exp 只用于选择性计算与主条件候选数估计。
- **以为有 HNSW 就一定走图搜索。** 不是。三种情况走扫描：exact 请求、HNSW 被禁用（m=0 且 payload_m=0）、命中集合估算上限低于 `full_scan_threshold`。
- **以为采样越多越准就无限采。** 有 `MAX_ESTIMATED_POINTS=1000` 硬上限，且每检查一个样本就重算置信区间，一旦区间整体跨过阈值立即停止。
- **以为 `adjust_to_available_vectors` 只是缩放 exp。** 它还重算 min（减去可能全被删的向量数）与 max（三者取最小），并对 `min>max` 与向量数超点数两种反常输入做钳位。
- **以为没建索引的字段过滤会退化成全表逐点。** 估算层给 `unknown` 区间，采样能快速判断走哪条路；真正的逐点校验只发生在精确扫描路径，且频率受采样控制。
- **以为估算偏高会丢结果。** 不会。错误估算只影响选扫描还是选图，两条路都返回完整结果；图搜索即使撞到大量不合格邻居也会继续游走，不会提前截断。
- **以为 `full_scan_threshold` 只管小段。** 它同时是无过滤路径的"小段不建图"线，与带过滤路径的"命中少就扫描"线，两者共用同一配置。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/field_index/mod.rs` | `CardinalityEstimation` / `PrimaryCondition` / `bounded_by` | 区间结构与主条件表示 |
| `lib/segment/src/index/query_estimator.rs` | `estimate_filter` / `combine_must_estimations` / `adjust_to_available_vectors` | 区间组合与向量维度校正 |
| `lib/segment/src/index/struct_payload_index/read_view/filtering.rs` | `condition_cardinality` / `estimate_field_condition` | 按条件类型分派估算 |
| `lib/segment/src/index/hnsw_index/hnsw/read_view/dispatch.rs` | `search` / `sample_check_cardinality` | 三段判定与策略分叉 |
| `lib/segment/src/index/sample_estimation.rs` | `sample_check_cardinality` / `confidence_agresti_coull_interval` | 置信区间采样裁判 |
| `lib/segment/src/index/hnsw_index/hnsw/read_view/filter_checks.rs` | `filter_checks` / `graph_filter_checks` | 估算预期过滤检查次数 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`query_estimator.rs` 与 `hnsw/read_view/dispatch.rs` 的直接出处。
- [Agresti–Coull 置信区间](https://en.wikipedia.org/wiki/Binomial_proportion_confidence_interval#Agresti%E2%80%93Coull_interval)：采样裁判所用的区间公式背景。
- [Qdrant 过滤与索引文档](https://qdrant.tech/documentation/concepts/filtering/)：用户侧过滤条件与索引配置的说明。

## 与主核 / AI 的关系

主核（`engine/db/`）要给 agent 的带条件向量检索做策略选择，这一页给出四条可迁移经验。

1. **估算返回区间而不是点。** `{min, exp, max}` 让调用者知道估算有多可信；区间跨阈值时明确承认不确定、转去采样，比硬给一个数字再赌一把稳健得多。
2. **估算要校正到与决策同一口径。** payload 层数点、搜索层用向量，两者因删除而不同；不校正就会拿错尺子量错对象。
3. **错误估算不能伤正确性。** 选错扫描或图只亏延迟不丢召回，这种非对称性允许用便宜的估算快速拍板，把精度预算留给真正需要的环节。
4. **采样要有上限与提前止损。** 1000 样本上限与逐样本置信区间让采样代价可控，不会因为"想更准"而把优化变成新的瓶颈。
