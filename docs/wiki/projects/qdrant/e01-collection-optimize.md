---
project: qdrant
feature: collection-optimize
title: 集合状态与 Segment 合并优化
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/collection_state.rs
    symbols: [State, ShardInfo]
  - path: lib/collection/src/collection_manager/optimizers/merge_optimizer.rs
    symbols: [MergeOptimizer]
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [SegmentOptimizer, OptimizationPlanner]
---

<figure class="wiki-viz" data-viz="qdrant-e01-collection-optimize" data-kind="flow-chart" data-title="Qdrant 集合状态与 Segment 合并优化：State 快照与贪心分批"></figure>

## 一句话职责

把集合的完整状态（配置/shard/转移/索引 schema）持久化成 `State`，并在后台按阈值把小 segment 合并成更大的优化后 segment。

## 机制是什么

**`State`（`collection_state.rs`，30 行）** 是一个集合的完整快照，字段只有六个：`config: CollectionConfigInternal`、`shards: AHashMap<ShardId, ShardInfo>`、`resharding: Option<ReshardState>`、`transfers: HashSet<ShardTransfer>`、`shards_key_mapping`、`payload_index_schema`。`ShardInfo` 只含 `replicas: HashMap<PeerId, ReplicaState>`。注释强调整个结构是 `Serialize + Deserialize + Clone + PartialEq`——它是共识状态机里可复制、可比较的一等对象（Raft snapshot 就是它的序列化结果）。

**优化器骨架**（`segment_optimizer.rs`，509 行）：`SegmentOptimizer` trait 的 docstring 说「provides functions which allow to re-build specified segments into a new, better one」，且「Process of the optimization is same for all optimizers. The selection of candidates and configuration of resulting segment are up to concrete implementations」。具体优化器只需实现 `name()` / `plan_optimizations()` / 配置访问器，公共的 `temp_segment()` / `optimized_segment_builder()` / `num_indexing_threads()` 由 trait 默认方法提供。

**`MergeOptimizer`**（`merge_optimizer.rs`，165 行）负责减少 segment 数量；同目录的 `indexing_optimizer.rs`（220 行）负责把小 segment 的 plain 索引转成 HNSW；还有 `vacuum_optimizer`（清理删除点）、`config_mismatch_optimizer`（配置变更后的重建）。`lib/collection/src/collection_manager/optimizers/` 下这些文件多是 `pub use shard::optimizers::...` 的再导出，真正的实现在 `lib/shard/src/optimizers/`。

### 为什么分批而不是全部一次合

一次合太多会超出内存与时间预算 —— 分批可控。

### 为什么需要 proxy

优化期间还有读写 —— proxy 把写分流。

### 为什么合并能加快查询

段少了，每个查询要访问的段数就少 —— 一次优化长期受益。

### 为什么计算 last_candidate

尽量多合几批但不超期望 —— 控制批次数。

### 为什么优化是后台的

不能阻塞前台读写 —— 后台做、完成后替换。

### 为什么按向量名分别合并

不同向量的压缩与索引不同 —— 不能混为一谈。

### 为什么先排序

贪心从最小的开始 —— 小段优先合并。

## 怎么实现的

**`MergeOptimizer::plan_optimizations`** 的算法在 docstring 里用 ASCII 图讲得很清楚：把可合并 segment 按大小排序，贪心地按阈值分批 `[A B C D] [E F G] [H I J]`，合并后变成 `∅ X Y Z`（`∅` 是新创建的 appendable segment）。

代码里有一个精妙的「保证 segment 数真的减少」的逻辑：`last_candidate = (expected_segments_number + 2) - default_segments_number`；用 `.scan(0, |size_sum, ...| ...)` 累加大小，`*size_sum < threshold` 才纳入批次。若首批只有 2 个 segment（`batch.len() < 3`），就先存进 `first_batch` 不提交，等到找到第二批才一起 plan——注释解释「`[A B]` → `∅ X` 数量不变（bad），`[A B C]` 或 `[A B] [C D]` 才减少（good）」。

**`plan_optimizations_for_test`**（测试专用）做一致性校验：对每一批，把已选 segment 从 `remaining` 移除后重新规划，断言剩余规划结果等于原结果的尾部。对 merge 有一个特例：`[A B] [C D]` 允许但单独 `[C D]` 不允许。这保证规划器的**前缀不变性**——先选的批不影响后续选择。

**`optimized_segment_builder`** 的注释举了例子：S1 有 text_vectors 10000 / image_vectors 100，S2 反过来，按 vector name 统计字节数——优化时要按向量名分别合并，避免一个 segment 的多种向量互相干扰。`num_indexing_threads` 用 `max_num_indexing_threads` 取所有向量配置里最大的 `max_indexing_threads`，无向量则 auto。

**`temp_segment(save_version)`** 在 temp 目录建新段，返回 `NewSegmentToken`——优化期间写入走 proxy segment，新段建好后原子替换，读请求不中断。

### 为什么 collection 里是再导出

真正实现在 lib/shard —— collection 只是重新导出。

### 为什么用 scan

累加式切批 —— 超标就结束这一批。

### 为什么用 test 做前缀检查

规划器的性质需要验证 —— 测试断言。

### 为什么用 test 名字

规划器的性质通过测试固化 —— 回归时能查。

## 关键取舍

**源码事实：** `lib/collection/src/collection_state.rs`（30 行）的 `State` 有六个字段，`transfers: HashSet<ShardTransfer>` 与 `payload_index_schema` 都带 `#[serde(default)]`（向后兼容旧快照）；`segment_optimizer.rs`（509 行）的 trait docstring 说「Process of the optimization is same for all optimizers」，具体优化器只决定候选选择与结果配置；`merge_optimizer.rs`（165 行）的 `first_batch` 逻辑保证「either merge a batch of at least 3 segments, or merge at least two batches」，`scan` 用 `*size_sum < threshold` 分批。`plan_optimizations_for_test` 的前缀一致性断言含 merge 特例注释「`[A B] [C D]` is allowed, but `[C D]` is not」。

**架构推论：** 「State 是纯数据 + serde」让**共识状态机可以对它做快照与相等比较**：Raft 的确定性复制要求状态是可序列化且无副作用的对象。

**架构推论：** 「优化流程统一、候选选择各异」是**模板方法模式**：新增优化器（如 vacuum）只需实现选择逻辑，重建/替换/回滚的复杂流程复用一份。

**架构推论：** 「首批 2 个要等第二批」说明**优化必须以「segment 数真的下降」为收敛条件**，否则会出现无限优化循环。

**架构推论：** 「proxy segment + 原子替换」把**重建过程对读隐藏**：优化是后台任务，不阻塞查询——与 LSM 的 compaction 同构。

**而有一处主核明显更强：「后台维护任务要能被观测与控制」。** PG 有 `VACUUM` / `ANALYZE` 的 `pg_stat_progress_vacuum`、`pg_stat_user_tables.last_autovacuum`，能看进度与历史；qdrant 的 optimizer 只有 `telemetry_durations_aggregator` 内部耗时统计，缺少对等的进度视图——**「后台任务跑到哪、效果如何」在主核里可查，在 qdrant 里只聚合耗时。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/collection/src/collection_state.rs` | `State` / `ShardInfo` | 集合持久化状态（30 行） |
| `lib/collection/src/collection_manager/optimizers/merge_optimizer.rs` | `MergeOptimizer` | 贪心分批合并 |
| `lib/shard/src/optimizers/segment_optimizer.rs` | `SegmentOptimizer` | 优化器公共骨架（509 行） |
| `lib/shard/src/optimizers/segment_optimizer.rs` | `OptimizationPlanner` | 候选规划器 |
| `lib/shard/src/optimizers/indexing_optimizer.rs` | `IndexingOptimizer` | plain → HNSW 索引转换 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：优化](https://qdrant.tech/documentation/concepts/optimizer/)
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)

## 与主核 / AI 的关系

集合状态与 segment 优化对应主核的**catalog 状态管理与后台维护任务**。

**`State` 的纯数据 + serde** 对应 PG 的 catalog 表（`pg_class` / `pg_attribute`）：**状态是可持久化、可复制、可比较的数据**，不掺入行为。

**`MergeOptimizer` 的分批合并** 对应 PG 的 autovacuum 与 LSM compaction：都是**后台把碎片合并成更大更规整的单位**，减少元数据与随机 IO。

**「首批 2 个等第二批」的收敛保证**对应 PG autovacuum 的阈值触发：维护任务必须有明确的「做完就停」条件，否则会空转。

**`proxy segment + 原子替换`**对应 PG 的 `CREATE INDEX CONCURRENTLY`：重建期间旧结构继续服务，新结构建好后原子切换。

**「后台任务缺进度视图」的差距**对应 PG 的 `pg_stat_progress_vacuum`——**进度可观测是运维成熟度的标志**。

对 agent 工程最直接的价值有五条。其一，**「状态即纯数据」**——agent 的持久化状态要可序列化、可比较，便于快照与恢复。其二，**「模板方法复用流程」**——agent 的多类维护任务共用骨架，只差异化选择逻辑。其三，**「收敛条件要明确」**——agent 的后台优化要保证每轮有实际进展。其四，**「重建期间旧结构继续服务」**——agent 的索引/缓存重建不能阻塞在线请求。其五，**「后台任务进度可观测」**——agent 的长任务要能报告进度与效果。

## 先讲个场景

### 场景一：快照里有全部集合状态

config、shards、resharding、transfers、shards_key_mapping、payload_index_schema —— 一个 State 就是集合的完整快照。

### 场景二：合并小段

后台按阈值把可合并的 segment 按大小贪心分批，合并成更大的段 —— 段越少读取越省。

### 场景三：保证段数真的减少

[A B] 合成 ∅ X 数量不变 —— 所以首批只有 2 个时先存不提交，等凑够再一起 plan。

### 场景四：优化期间读不中断

temp_segment 建新段、写入走 proxy segment —— 建好后原子替换。

### 场景五：优化器有四种

merge、indexing、vacuum 与 config_mismatch —— 各管一类优化，共用公共流程。

### 场景六：配置变更后重建

config_mismatch_optimizer 在配置变更后重建 segment —— 让新配置生效。

### 场景七：优化器文件的行数

merge_optimizer.rs 165 行、indexing_optimizer.rs 220 行 —— 具体优化器都不长。

### 场景八：优化分为选择与执行两段

选段与配置由具体优化器给 —— 执行由公共流程做。

### 场景九：vacuum 与 indexing 的时机

vacuum 清删除点、indexing 把 plain 转 HNSW —— 两类优化的触发条件由各自优化器定。

## 数据结构长什么样

### State 的六个字段

config: CollectionConfigInternal、shards: AHashMap<ShardId, ShardInfo>、resharding: Option<ReshardState>、transfers: HashSet<ShardTransfer>、shards_key_mapping、payload_index_schema。

### ShardInfo

只含 replicas: HashMap<PeerId, ReplicaState> —— 一个分片的副本状态。

### 可复制的共识对象

Serialize + Deserialize + Clone + PartialEq —— Raft snapshot 就是它的序列化结果。

### 向后兼容

transfers 与 payload_index_schema 都带 #[serde(default)] —— 旧快照里没有这两个字段也能读。

### SegmentOptimizer trait 的默认方法

temp_segment()、optimized_segment_builder()、num_indexing_threads() —— 公共流程由 trait 默认实现。

### 优化器的注册

OptimizationPlanner 把选段与计划组合起来 —— 每类优化器有自己的 plan_optimizations。

### 各类优化的职责

merge 减少段数；indexing 把 plain 索引转 HNSW；vacuum 清删除点；config_mismatch 配置变更后重建。

### ReshardState

resharding 字段是 Option<ReshardState> —— 可选，平时为空。

### ShardTransfer

transfers 是 HashSet<ShardTransfer> —— 当前在进行的转移。

### payload_index_schema

集合的载荷索引 schema —— 以字段名索引索引定义。

### shards_key_mapping

分片与 shard key 的映射 —— 路由时用。

### State 是一个快照

集合的全部状态 —— 一个对象，可以序列化、可以比较。

### 为什么用 AHashMap

shards 用 AHashMap（可哈希）—— 按 ShardId 快速查找。

### CollectionConfigInternal

集合配置（参数、schema 等）—— State 的第一个字段。

### ReplicaState

副本的状态（Active、Dead 等）—— 按 PeerId 记录。

### SegmentOptimizer 的三个配置访问器

name()、配置访问器 —— 具体优化器必须给。

### plan_optimizations 的作用

给出候选段与配置 —— 公共流程负责执行。

### State 的重量

30 行代码、六个字段 —— 但它是 Raft 快照的全部内容。

### 为什么可以 PartialEq

状态机里要比状态相等 —— 派生 PartialEq。

### 为什么 Clone

快照要能复制 —— Raft 里传的就是副本。

### 优化中段的形态变化

段被合并后变少、变大 —— 段列表在 mem 里更新一次。

### 为什么不把对象放 State 里

State 只存标识与少量状态 —— 段与索引数据不在这。

### 为什么不用 BTreeMap

shards 直接按 id 哈希 —— 不需要有序。

### 每个字段的来源

config 来自集合参数、shards 来自分片管理、transfers 来自共识。

### info 与 state 的命名

ShardInfo 是分片信息 —— 名字里只有副本。

### OptimizationPlanner 的作用

把候选与阈值组合成分批计划 —— 规划的结果是执行顺序。

### 为什么 State 带 payload_index_schema

集合的载荷索引 schema 随快照一起走 —— 恢复后索引结构不用另找。

### 为什么带 shards_key_mapping

分片与 shard key 的映射在快照里 —— 路由关系一起恢复。

### 为什么用 Option 的 resharding

reshard 进行中才有值 —— 平时为 None。

### 为什么可以比较相等

快照相等 = 集合状态一致 —— 共识判断。


### 结构小结

State 六个字段加优化器 trait 与四类实现 —— 数据结构对后台优化够用。

### 为什么 trait 只有三个方法

name()、plan_optimizations() 与配置访问器 —— 其余默认实现。


### 为什么用 HashSet 存 transfers

同一个转移只能有一个 —— HashSet 去重。

## 一次操作里数据怎么变

### 一次 MergeOptimizer::plan_optimizations

可合并 segment 按大小排序 → 贪心按阈值分批 → [A B C D] [E F G] [H I J] 变成 ∅ X Y Z。

### 一次保证数量的逻辑

last_candidate = (expected_segments_number + 2) - default_segments_number；scan(0, ...) 累加大小，*size_sum < threshold 才纳入；首批只有 2 个先存进 first_batch。

### 一次前缀不变性

plan_optimizations_for_test：对每批把已选 segment 从 remaining 移除后重新规划，断言剩余结果等于原结果尾部。

### 一次向量名合并

optimized_segment_builder 按 vector name 统计字节数 —— S1 的 text_vectors 10000 与 image_vectors 100，S2 反过来，要按名分别合并。

### 一次 temp_segment

temp_segment(save_version) 在 temp 目录建新段，返回 NewSegmentToken —— 优化期间写入走 proxy segment。

### 一次 num_indexing_threads

用 max_num_indexing_threads 取所有向量配置里最大的 max_indexing_threads，无向量则 auto。

### 一次 last_candidate

(expected_segments_number + 2) - default_segments_number —— 决定最多能合出多少批。

### 一次 scan 的累加

scan(0, |size_sum, ...| ...) 累加段大小，*size_sum < threshold 才纳入批次 —— 谁先超阈谁退出。

### 一次 ∅ X Y Z

合并后是新的 appendable segment 加若干结果段 —— ∅ 是新建的那个。

### 一次 proxy segment

优化期间写入走 proxy segment —— 读请求直接读原段与 proxy。

### 一次 原子替换

建好后原子替换 —— 同一时刻只有一个视图。

### 一次 test 断言

剩余规划结果等于原结果的末尾 —— 前缀不变性。

### 一次 batch 的分组

按大小排序后贪心切 —— 每批不超过阈值。

### 一次 加入 first_batch

先存不提交 —— 等第二批判定再一起。

### 一次 建新段

temp_segment 建新段 —— 返回 NewSegmentToken。

### 一次 结束时的替换

原子替换 —— 新旧段切换一次完成。

### 一次 读路径

读请求走原段与 proxy —— 替换后走新段。

### 一次 合批后的数量

[A B C D] [E F G] [H I J] 三批 —— 每批合成一个结果段。

### 一次 default_segments_number

默认段数 —— 与 expected_segments_number 一起算 last_candidate。

### 一次 new 的 appendable

∅ 是新建的 appendable segment —— 用来承载新的写入。

### 一次 max_indexing_threads

各向量配置里的最大值 —— 没有向量则 auto。

### 一次 save_version

temp_segment 接 save_version 参数 —— 新段的版本标记。

### 一次 扫描的退出条件

大小和达到阈值就不再装 —— 结束当前批。

### 一次 首批判定

batch.len() < 3 时存 first_batch —— 等下一批来再决定。

### 一次 合并后的段列表

∅ 加每个结果段 —— 数量减少。

### 一次 初始的候选

plan_optimizations 给出候选 —— 之后排序与分批。

### 一次 阈值

threshold 来自优化器配置 —— 批内总大小上限。

### 一次 核对

prefix 检查确保选了这批后剩下的规划与原尾部相同 —— 与原先选的批无关。

### 一次 跳过

不可合并的段不进入候选 —— 由规划器筛掉。

### 一次 结果

plan_optimizations 返回多批 —— 每批是一个优化任务。

### 一次 计数

批次数量受 last_candidate 约束 —— 不是无限多。

## 边界与常见误解

- 「合并一定减少段数」：不一定 —— ∅ X 数量不变；所以才有 first_batch 的延迟提交。
- 「优化器各写各的流程」：公共流程在 trait 默认方法里 —— 具体实现只配候选与配置。
- 「快照结构改字段会让旧数据读不了」：transfers 与 payload_index_schema 带 A 的 serde default —— 向后兼容。
- 「每种向量一起合并」：按 vector name 分别合并 —— 避免一个 segment 的多种向量互相干扰。
- 「优化期间不能写」：temp_segment 返回 NewSegmentToken，写入走 proxy segment —— 读写都不中断。
- 「线程数固定」：num_indexing_threads 取各向量配置的最大值，无向量则 auto。
- 「plan_optimizations_for_test 只是测试」：它做一致性断言 —— 前缀不变性是规划器的性质。
- 「单批 CD 不允许却 AB CD 允许」：merge 的特例 —— 两批一起才减少段数，单独就不。
- 「优化只是合并」：还有 indexing_optimizer（plain 转 HNSW）、vacuum_optimizer（清删除点）、config_mismatch_optimizer（配置变更后重建）。

- 为什么按大小排序：从小到大贪心合到阈值 —— 尽量让所有段都能进批。
- 为什么阈值是 size_sum < threshold：满了就切批 —— 批内总大小有上界。

- 为什么用 ∅ 表示：新建的 appendable segment —— 占位概念。
- 为什么要保证段数减少：段数多了每次查询要扫更多段 —— 优化反而变慢。

- 为什么不在一个事务里：优化是后台长期任务 —— 分段执行。
- 为什么只优化可合并段：段不可合并条件由 optimizers 判断。
