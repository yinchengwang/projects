---
project: chroma
feature: distributed-hnsw-shard-merge
title: 分布式 HNSW 分片查询合并：扇出、两级归并到全局 Top-k
page_type: feature
schema_version: 2
refs:
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [fan_out_knn, num_shards, shard_index, try_join_all, merged_results, truncate, strip_distance]
  - path: rust/worker/src/execution/orchestration/knn.rs
    symbols: [KnnOrchestrator, batch_distances, try_start_knn_merge_operator, KnnMergeOperator]
  - path: rust/worker/src/execution/operators/knn_merge.rs
    symbols: [KnnMergeInput, KnnMergeOutput, Merge, Reverse]
  - path: rust/types/src/execution/operator.rs
    symbols: [Merge, merge, RecordMeasure, KnnOutput, HashSet, BinaryHeap]
  - path: rust/frontend/src/executor/distributed.rs
    symbols: [knn, resolve_clients, choose_query_client_weighted, replan_closure]
  - path: rust/worker/src/server.rs
    symbols: [orchestrate_knn, shard_index, num_shards, KnnFilterOrchestrator]
---

# 分布式 HNSW 分片查询合并：扇出、两级归并到全局 Top-k

## 先讲个场景

你在一个有很多记录的 chroma 集合上做向量查询，请求 `fetch=10`。前端拿到 plan 后并不直接发给一个 worker，而是先问 record segment 有几个分片：`num_shards()`。如果大于 1，它把同一份 plan 复制成 N 份，每份改掉 `scan.shard_index` 与 `scan.num_shards`，并发送到各个分片所在的 worker。每个 worker 在自己的段里搜出候选，前端再把 N 批结果按距离排序、截断到 10 条，返回给用户。

听起来直白，但有三个细节值得停一下。第一，前端在扇出前会把 `plan.proj.distance` 强制改成 `true`——即使调用方没要距离也要算，因为跨分片合并必须靠距离排序；结果合完以后再把不需要的距离字段抹掉。第二，合并不是简单首尾相接：各分片内部先做一次归并（日志候选 + 图候选），前端再做一次跨分片归并，两级用的是同一个 `Merge` 算子。第三，每个分片只看到自己的 offset_id 空间，`merge` 靠 `HashSet` 按 offset_id 去重——重复的 id 只留一份。

还有一个容易被忽略的点：分片数不是配置出来的，而是从 record segment 的 `num_shards()` 读出来的。`fan_out_knn` 里只处理 `num_shards <= 1` 与 `> 1` 两种情况；等于 1 时走单分片快路径，完全跳过扇出与合并。这条快路径和扇出路径共用同一个 executor，因此重试、重规划逻辑也一致。

这一页要把两级归并把什么状态搬来搬去讲清楚：worker 内部的日志/图两批候选如何合成一批，前端如何把 N 批合成最终 top-k，去重与排序的方向为什么是反的，以及"分段越多召回越难保证一致"到底由哪一步决定。

## 一句话职责

分布式 HNSW 查询把同一个 Knn plan 按 `record_segment.num_shards()` 扇出到各分片，每个分片的 `KnnOrchestrator` 先归并日志与图两批候选，前端 `fan_out_knn` 再用 `Merge { k: fetch }` 把各分片的 top-k 按距离二路/多路归并、去重并截断到全局 k，最后按需抹掉距离字段。

## 机制是什么

### 它解决什么

**一、让一个查询覆盖所有分片。** `fan_out_knn` 从 `plan.scan.collection_and_segments.record_segment.num_shards()` 取分片数，用 `(0..num_shards).map(|shard_index| ...)` 生成 N 个 future，每个 future 克隆 plan 后设置 `shard_plan.scan.shard_index = shard_index` 与 `shard_plan.scan.num_shards = num_shards`，再调 `executor.knn(shard_plan, replan_closure)`。所有 future 用 `futures::future::try_join_all` 并发等待——N 个分片同时查，延迟由最慢的分片决定，而不是累加。

**二、把"分片内候选"与"跨分片候选"分开处理。** worker 侧 `KnnOrchestrator` 同时跑 `KnnLogOperator` 与 `KnnHnswOperator`，各产出一批 `Vec<RecordMeasure>`；两批都到齐后由 `KnnMergeOperator` 合成一批。这一步归并的是"同一 id 空间里、来自日志与来自图"的候选。前端 `fan_out_knn` 再对 N 个分片的产物做第二次归并，这次归并的是"不同 id 空间、各自已成 top-k"的候选。

**三、用距离排序保证全局最近邻。** 各分片的 top-k 只在本分片内最优，全局最近 k 条必须按距离重排。前端扇出前强制 `plan.proj.distance = true`，复用 `strip_distance` 记住调用方原本要不要距离；合并完成后 `output.records.sort_by(|a, b| a.distance.partial_cmp(&b.distance).unwrap_or(Equal))`，再 `truncate(fetch)`。

**四、按 offset_id 去重。** `Merge::merge` 内部维护 `HashSet`，`seen.insert(m.clone())` 为 false 时跳过。由于 `RecordMeasure` 的 `Eq`/`Hash` 只看 `offset_id`，同一条记录即使出现在多个分片的候选里也只保留一份。

### 它不解决什么

**不重新分片。** `fan_out_knn` 只读 `num_shards()`，不决定数据怎么分布；分片分配由 `SegmentShard` 与 rendezvous hashing 在写入与 plan 构造阶段完成。

**不做跨分片的全局向量比较。** 每个 worker 只看自己的段，前端合并时也不重新计算距离，只按分片返回的距离值排序。距离函数的一致性由所有分片共用同一份 `distance_function` 保证。

**不保证召回率等于单分片查询。** 每个分片只返回自己的 fetch 条（worker 的 `Merge { k: fetch }` 已截断），前端再合并截断到 fetch。如果真正的最近 k 条集中在某个分片而该分片只交出 fetch 条，理论上不会漏——因为全局 k 条里来自任一分片的数量不超过 k；但实际实现中过滤、删除与允许集会让各分片的候选池不同，分段越多、过滤越碎，召回越难与单分片一致。

**不做距离回填。** 前端只把 `distance` 字段用于排序，不重新算分；`strip_distance` 为 true 时直接置 `None`，用户看不到排序依据。

### 上下游是谁

- **上游**：`ServiceBasedFrontend::fan_out_knn` 收到一个 `Knn` plan；`DistributedExecutor::knn` 负责把 plan 转成 proto、按 scan 解析目标客户端、带重试与重规划发送。
- **中间**：worker 的 `orchestrate_knn` 解析出 `scan.shard_index` / `scan.num_shards`，建 `KnnFilterOrchestrator`，再按向量段类型分派到 HNSW、SPANN 或量化 SPANN 编排器。
- **下游**：`KnnOrchestrator` → `KnnMergeOperator` → `Merge::merge`；前端 `merged_results` → `sort_by` → `truncate` → `KnnBatchResult`。

## 数据结构长什么样

### Knn plan 里的扇出字段

`Knn` plan 携带 `scan`、`filter`、`knn`、`proj` 四部分。`scan` 里有 `collection_and_segments`、`shard_index`、`num_shards`、`log_upper_bound_offset`；`knn` 里有 `embeddings` 与 `fetch`。`fan_out_knn` 只改 `scan.shard_index` 与 `scan.num_shards`，其余字段原样克隆。worker 的 `orchestrate_knn` 把这两个字段传给 `KnnFilterOrchestrator`，后者借此只在本分片的 record segment 与向量段上做过滤与近邻。

### RecordMeasure：排序与去重的载体

```
pub struct RecordMeasure {
    pub offset_id: u32,
    pub measure: f32,
}
```

两个字段。`PartialEq`/`Eq`/`Hash` 只比较 `offset_id`，`Ord` 用 `measure.total_cmp(&other.measure)` 再以 `offset_id` 打破平局。这个设计让同一条记录跨批次出现时能被 `HashSet` 认出来，同时让 `BinaryHeap` 按距离排序。注意 `measure` 参与排序但不参与相等判断——两条距离不同、id 相同的记录被视为同一条，谁先被 `seen` 收进去就留谁。

`KnnOutput { distances: Vec<RecordMeasure> }` 是日志算子与图算子的共同输出形态，因此两条路径的产物可以直接塞进同一个 `batch_distances`。

<figure class="wiki-viz" data-viz="chroma-dhs-space" data-kind="space-scale" data-title="各分片候选集在两级归并处按距离截断到 k 的规模变化与去重效果"></figure>

### Merge 算子的两处调用点

`Merge { k: fetch }` 被用在两个层次：worker 的 `KnnOrchestrator::new` 里 `merge: Merge { k: fetch }`，前端 `fan_out_knn` 里 `let fetch = plan.knn.fetch as usize`。两处的 k 都来自同一个 plan 字段，但归并的输入不同——前者是日志与图两批升序候选，后者是 N 个分片各自返回的记录列表。

`Merge::merge` 是泛型实现 `<M: Clone + Eq + Hash + Ord>`，所以既能吃 `RecordMeasure`，也能吃前端的 `KnnProjectionRecord`（后者按 distance 排序）。它不关心记录来自哪个分片，只看 id 与顺序。

### 结果通道与批量槽位

`KnnOrchestrator.result_channel: Option<Sender<Result<Vec<RecordMeasure>, KnnError>>>` 是片内归并结果回到 worker handler 的通道；`terminate_with_result(Ok(output.measures), ctx)` 把归并后的候选送出去，随后由 `ProjectionOrchestrator` 按 offset_id 取回文档与元数据。前端的 `KnnProjectionRecord` 则带着 `distance: Option<f32>` 与可选的 metadata/embedding，正是跨片排序要读的字段。

一次请求可带多个 embedding（`KnnBatch::try_from(knn)` 把一个 plan 拆成多条 `Knn`），因此 `merged_results` 的长度按 `num_embeddings` 初始化。每个槽位独立拼接、独立排序、独立截断——同一个查询里的多个向量不会互相干扰，但共用同一份 `pulled_log_bytes` 统计。

### 距离字段的两副面孔

`RecordMeasure.measure` 与 `KnnProjectionRecord.distance` 是同一数值在不同阶段的载体：前者在 worker 侧参与 `Ord` 与 `Reverse`，后者在前端 `sort_by` 里参与 `partial_cmp`。它们都不参与相等判断——`RecordMeasure` 的 `Hash` 只看 offset_id，前端去重也按记录 id。这个分工贯穿两级归并：距离决定"谁在前"，id 决定"是不是同一条"。所以在阅读 `Merge::merge` 的 `seen.insert(m.clone())` 时，要意识到它丢掉的是"同一条记录的较差副本"，而保留哪一份由堆序（也就是距离序）决定。

### KnnMergeOperator 的 Reverse 技巧

`KnnMergeInput.batch_measures: Vec<Vec<RecordMeasure>>` 是两批按距离升序排列的候选。`Merge::merge` 的文档要求输入按降序排列，于是算子先把每批包一层 `Reverse`：

```
let reversed_distances = input.batch_measures.iter()
    .map(|batch| batch.iter().map(|m| Reverse(*m)).collect())
    .collect();
Merge { k }.merge(reversed_distances)
    .into_iter().map(|Reverse(distance)| distance).collect()
```

`Reverse` 翻转 `Ord`，让"距离最小"变成"最大"，正好符合 `max_heap.pop()` 的取法；最后再解包还原。这是整个合并链里最容易看错的一处：方向不对会得到最远而不是最近的 k 条。

### 前端的 merged_results 结构

```
let mut merged_results = vec![KnnProjectionOutput { records: Vec::new() }; num_embeddings];
```

`KnnBatch` 可以带多个 embedding（一次批量查询），每个 embedding 对应一个输出槽。`fan_out_knn` 遍历 N 个分片结果，对每个结果的每个 embedding 输出 `merged_results[i].records.extend(knn_output.records)`。所有分片的同一 embedding 结果被拼到一个向量里，再排序、截断。

<figure class="wiki-viz" data-viz="chroma-dhs-arch" data-kind="arch-layers" data-title="分布式 HNSW 查询从前端扇出到 worker 分片再到两级归并的分层位置与依赖方向"></figure>

## 怎么实现的

### 第一步：前端读分片数，决定走快路径还是扇出

`fan_out_knn` 先 `plan.scan.collection_and_segments.record_segment.num_shards()`，失败映射成 `ExecutorError::Internal`。若 `num_shards <= 1`，直接 `self.executor.clone().knn(plan, replan closure)`——连距离注入都不做，因为只有一片，不需要跨片排序。重规划闭包在 `NotFound` 时把集合缓存条目移除、重新取 `CollectionAndSegments`，并把 `shard_index` 设为 0、`num_shards` 设为 1，然后重发。

### 第二步：扇出前注入距离

`let strip_distance = !plan.proj.distance; plan.proj.distance = true;`。这行把"用户是否要距离"记成布尔值，强制开启距离返回。没有这步，分片结果的 `distance` 是 `None`，`sort_by` 里的 `partial_cmp` 全返回 `Equal`，合并顺序就退化成拼接顺序。

### 第三步：复制 plan 并发送 N 个请求

`(0..num_shards).map(|shard_index| ...)` 里每份 `shard_plan` 都克隆原 plan，只改 `scan.shard_index` 与 `scan.num_shards`。每份请求都带自己的重规划闭包，`NotFound` 时重新取集合视图后仍保持原来的 shard_index/num_shards，不会错误地把重试请求改成单分片。发送走 `executor.knn`，最终由 `DistributedExecutor::knn` 用 `resolve_clients(&plan.scan)` 解析目标 worker、`choose_query_client_weighted` 选客户端，并套一层 retry 与重规划。

### 第四步：try_join_all 并发等待

`let results = futures::future::try_join_all(futs).await?;`。N 个分片请求并发在飞，任一失败则整体失败——没有"部分成功也返回"的降级。这与"分段越多召回越难保证一致"直接相关：一个分片挂了，整个查询报错，而不是少几片继续返回。

### 第五步：worker 侧的分片内归并

worker 的 `orchestrate_knn` 解析出 `scan.shard_index` / `scan.num_shards`，传给 `KnnFilterOrchestrator`。过滤完成后按向量段类型分派；HNSW 段走 `KnnOrchestrator`。它的 `initial_tasks` 同时投递 `KnnLogOperator` 与 `KnnHnswOperator`（后者仅当 `hnsw_reader` 存在），两条任务的产物分别 push 进 `batch_distances`。`try_start_knn_merge_operator` 在长度达到 2 时启动 `KnnMergeOperator`，后者用 `Merge { k: fetch }` 把两批升序候选归并截断，结果经 `result_channel` 返回。

### 第六步：Merge::merge 的多路归并细节

`Merge::merge` 把每批 `Vec` 变成迭代器，取每批第一个元素（配 `Reverse` 后是距离最小的）塞进 `BinaryHeap`。循环里 `max_heap.pop()` 取出当前全局最小，若 `seen` 已含该 id 则跳过；否则从同一批取下一个元素继续推进。循环在 `fusion.len() >= k` 时 break。这就是标准 k 路归并加去重：每批内部有序，堆保证跨批有序，HashSet 保证 id 唯一。

### 第七步：前端跨分片合并

`fan_out_knn` 拿到 N 个 `KnnBatchResult` 后，先累加 `pulled_log_bytes`，再把每个结果的每个 embedding 产物 `extend` 到 `merged_results[i].records`。接着对每个输出槽：按 `distance` 升序 `sort_by`，`truncate(fetch)`，若 `strip_distance` 为 true 则把每条记录的 `distance` 置 `None`。排序用 `partial_cmp(...).unwrap_or(Equal)`——浮点比较遇到 NaN 时退化为相等，不会 panic。

### 第八步：批量 embedding 的对齐

`num_embeddings = results[0].results.len()` 假设所有分片返回相同数量的 embedding 槽；循环里 `if i < merged_results.len()` 做长度保护，某个分片少返回槽位时忽略多余部分。最终 `KnnBatchResult.results` 的长度等于第一个分片的槽位数，而不是 plan 里的 embedding 数——这是个隐含假设，正常路径下两者相等。

### 第九步：单分片快路径为何跳过整套机制

`num_shards <= 1` 时前端直接把原 plan 交给 executor，不注入距离、不克隆、不合并。这不是优化小聪明，而是因为整套两级归并解决的是"多个 id 空间的结果合并"问题——只有一片时，worker 返回的候选本来就来自单一 id 空间，片内 `Merge` 已经完成去重与截断，前端再做一次排序既无必要又可能因为 `distance=None` 把顺序打乱（这正是强制注入距离要防的事）。理解这条快路径，就能反推出扇出路径里每一步存在的理由。

### 第十步：重规划闭包如何保持分片身份

扇出的每一份请求都带自己的重规划闭包。`NotFound` 时闭包重新取 `CollectionAndSegments`，然后仍把 `replan.scan.shard_index = shard_index`、`replan.scan.num_shards = num_shards` 写回——它不会因为在重试而退化成单分片。这一点很关键：重试改变的是集合视图（可能刚发生过 compaction，段文件路径变了），不改变这次请求负责哪个分片。如果这里写错，重试后多个请求会全部落到分片 0，合并出来的 top-k 就不再覆盖全集合。

<figure class="wiki-viz" data-viz="chroma-dhs-sequence" data-kind="sequence-diagram" data-title="一次查询在前端、分布式执行器、多 worker 与归并算子之间的往返时序"></figure>

## 一次操作里数据怎么变

拿一个 3 分片集合、`fetch=10`、单个 embedding 的查询走完整条链。

| 步 | 经过什么 | 产生的状态变化 | 谁持有值 |
|---|---|---|---|
| 1 | `fan_out_knn` 读 `num_shards()` | 得到 3 | 前端局部变量 |
| 2 | 注入距离 | `plan.proj.distance` 从 false 变 true，`strip_distance=true` | plan + 布尔标记 |
| 3 | 复制 plan ×3 | 三份 `shard_index` 分别为 0/1/2，`num_shards=3` | 三个 future |
| 4 | 三 worker 各自过滤 | 每片得到自己的 allowed/disallowed 集合 | `KnnFilterOutput` |
| 5 | 每片日志+图两批候选 | 每批至多 10 条 `RecordMeasure` | `batch_distances` |
| 6 | 每片 `KnnMergeOperator` | 归并去重后每片 10 条 | `Vec<RecordMeasure>` |
| 7 | 前端 `try_join_all` | N 个结果回到前端，共 30 条 | `results` |
| 8 | `extend` + `sort_by` + `truncate(10)` | 30 条按距离排序后截断到 10 | `merged_results[0]` |
| 9 | `strip_distance` | 10 条记录的 `distance` 置 `None` | `KnnBatchResult` |

三点值得单独记。第一，第 6 步每片已经截断到 10，所以第 8 步的输入上限是 30 条而不是全集合向量数——迁移成本与分片数线性相关，与集合大小无关。第二，第 2 步的距离注入是排序正确性的前提，第 9 步才抹掉，用户在最终结果里看不到但排序真的用了它。第三，第 7 步是全有或全无：3 个分片任一失败，整个查询返回错误。

如果某个分片的 `hnsw_reader` 为空，`KnnOrchestrator::new` 把 `batch_distances` 初始化为 `vec![Vec::new()]`，只投递日志任务；日志产物到齐后仍会触发 merge，只是其中一批为空。这条分支保证"未建图的段也能返回日志里的候选"。

再看一个反例：把上例的 `fetch` 从 10 改成 25，第 6 步每片只交出 25 条中的前 25（若日志与图各 25，片内截断到 25），前端汇总上限是 75 条，第 8 步仍截断到 25。整个链路搬运的记录数始终等于 `分片数 × fetch`，不会随集合总量增长——这正是"迁移成本可控"的量化含义。反过来，`fetch` 越大，每片候选池越深，跨片合并的召回越接近全局最优，但前端排序的代价线性上升。这个旋钮是召回与延迟之间最直接的杠杆，而且它就在 plan 的 `knn.fetch` 字段里，不需要重新部署就能按请求调整。

还有一个细节藏在第一步：`num_shards()` 是从 record segment 读出来的，如果查询期间正好发生 compaction 让分片数从 3 变成 4，前端已经复制了 3 份 plan，不会中途补发第 4 份；重试闭包只在 `NotFound` 时重新取集合视图并沿用原分片身份。也就是说，一次查询所见的分片布局在扇出那一刻就冻结了，这与"plan 是一次查询的快照"这一整体设计一致。

## 关键取舍

### 取舍一：扇出用 try_join_all，全有或全无

**拿到的是**：实现简单，延迟由最慢分片决定；结果完整覆盖所有分片，不会出现"少几片但用户不知道"的静默错误。

**付出的是**：任一分片超时或报错，整个查询失败；分片越多，命中慢节点的概率越高。**用"结果完整性"换掉了"部分可用性"**。

### 取舍二：两级归并复用同一个 Merge 算子

**拿到的是**：去重与截断逻辑只有一份，worker 内部与前端跨片行为一致；`RecordMeasure` 的 `Ord`/`Hash` 实现让同一套堆+Set 代码适用于两个层次。

**付出的是**：方向约定必须层层对齐——算子输入要求降序，而各路产物是升序，靠 `Reverse` 翻转；任何一层忘了翻转就会取到最远记录。**用"逻辑复用"换掉了"方向约定隐蔽"**。

### 取舍三：强制注入距离再抹掉

**拿到的是**：合并排序一定能拿到数值，不必为"用户没要距离"单独写一条无距离排序路径。

**付出的是**：用户没要距离时仍要算距离、传距离、排序后再抹掉；`plan.proj.distance` 在扇出路径里被改写，读 plan 时要知道这是临时值。**用"路径统一"换掉了"少量无效计算"**。

### 取舍四：每片先截断到 fetch 再跨片合并

**拿到的是**：前端只处理 `num_shards × fetch` 条记录，迁移与排序成本与集合总量无关。

**付出的是**：每片返回的候选数被 k 卡死，跨片合并的召回依赖"每片都交出足够的局部近邻"；过滤越碎、删除越多，各片候选池越不均衡，全局结果与单分片语义越难一致。**用"带宽可控"换掉了"召回一致性保证"**。

## 边界与常见误解

**误解一：以为分片数是配置项。** 它来自 `record_segment.num_shards()`，由段的分布决定，不是查询参数。

**误解二：以为 `num_shards <= 1` 也走扇出。** 等于 1 时走单分片快路径，不注入距离、不合并。

**误解三：以为前端把各片结果首尾相接就返回。** 它按距离排序、截断到 fetch，还要去重。

**误解四：以为去重按距离值。** `RecordMeasure` 的 `Eq`/`Hash` 只看 `offset_id`，距离相同但 id 不同仍算两条。

**误解五：以为 `Merge::merge` 吃升序输入。** 它要求降序；`KnnMergeOperator` 用 `Reverse` 适配。

**误解六：以为用户没要距离就不算距离。** 扇出时强制 `proj.distance = true`，合并后才 strip。

**误解七：以为一个分片失败可以降级返回。** `try_join_all` 是全有或全无，没有部分成功路径。

**误解八：以为跨片合并会重新计算向量距离。** 它只按各片返回的距离数值排序，距离函数一致性靠所有片共用同一配置。

**误解九：以为 `KnnOrchestrator` 总会建图候选。** `hnsw_reader` 为 `None` 时只投递日志任务，`batch_distances` 预填一个空批。

**误解十：以为重试会退化为单分片查询。** 重规划闭包在取回新集合视图后仍写回原来的 shard_index/num_shards，只换视图不换分片身份。

**误解十一：以为多 embedding 查询会共享一个截断窗口。** `merged_results` 按 embedding 数量开槽，每个槽位独立拼接、排序、截断。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/frontend/src/impls/service_based_frontend.rs` | `fan_out_knn` | 读分片数、注入距离、扇出、跨片排序截断 |
| `rust/frontend/src/executor/distributed.rs` | `knn` / `resolve_clients` | plan 转 proto、选客户端、重试重规划 |
| `rust/worker/src/server.rs` | `orchestrate_knn` | 解析 shard_index/num_shards 并分派编排器 |
| `rust/worker/src/execution/orchestration/knn.rs` | `KnnOrchestrator` | 分片内日志与图候选两批归并 |
| `rust/worker/src/execution/operators/knn_merge.rs` | `KnnMergeInput` / `Reverse` | 升序转降序以适配 Merge |
| `rust/types/src/execution/operator.rs` | `Merge::merge` / `RecordMeasure` | k 路归并、HashSet 去重、 Ord 定义 |

## 参考

- [chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/frontend/src/impls/service_based_frontend.rs`、`rust/worker/src/execution/orchestration/knn.rs`、`rust/types/src/execution/operator.rs` 是本页所有符号的出处。
- [Rust BinaryHeap 文档](https://doc.rust-lang.org/std/collections/struct.BinaryHeap.html)：`Merge::merge` 用它做 k 路归并的堆操作，解释 `Reverse` 与 `Ord` 的作用。
- [futures try_join_all 文档](https://docs.rs/futures/latest/futures/future/fn.try_join_all.html)：解释扇出路径的并发等待与全有或全无的错误传播。

## 与主核 / AI 的关系

主核把近邻搜索当单次扫描，chroma 把它拆成"分片内两级候选归并 + 前端跨片归并"。对 agent 工程的五条启示：

1. **扇出前先注入排序依据。** 用户不需要距离不代表内部不需要；强制开启再在出口抹掉，比维护两条排序路径更稳。
2. **复用归并算子时要显式对齐方向。** 同一套 `Merge` 在两层使用，输入方向靠 `Reverse` 适配；方向约定必须在注释里写清，否则取到的是最远记录。
3. **去重键与排序键可以不同。** `RecordMeasure` 用 id 去重、用距离排序，这让同一条记录跨批出现时能合并，也让堆按距离取最小。
4. **全有或全无的扇出更容易推理。** `try_join_all` 让错误不被静默吞掉；如果将来要部分返回，必须在结果里显式标注哪些分片缺失。
5. **每片先截断能控住带宽，但会改变召回语义。** 分片越多、过滤越碎，局部 top-k 的并集越难等于全局 top-k；这是分布式近邻搜索的固有取舍，要写进文档而不是藏实现里。
