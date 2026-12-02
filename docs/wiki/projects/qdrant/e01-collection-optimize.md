---
project: qdrant
feature: collection-optimize
title: 集合状态与 Segment 合并优化
page_type: feature
schema_version: 1
refs:
  - path: lib/collection/src/collection_state.rs
    symbols: [State, ShardInfo]
  - path: lib/collection/src/collection_manager/optimizers/merge_optimizer.rs
    symbols: [MergeOptimizer]
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [SegmentOptimizer, OptimizationPlanner]
---
## 一句话职责

把集合的完整状态（配置/shard/转移/索引 schema）持久化成 `State`，并在后台按阈值把小 segment 合并成更大的优化后 segment。

## 机制是什么

**`State`（`collection_state.rs`，30 行）** 是一个集合的完整快照，字段只有六个：`config: CollectionConfigInternal`、`shards: AHashMap<ShardId, ShardInfo>`、`resharding: Option<ReshardState>`、`transfers: HashSet<ShardTransfer>`、`shards_key_mapping`、`payload_index_schema`。`ShardInfo` 只含 `replicas: HashMap<PeerId, ReplicaState>`。注释强调整个结构是 `Serialize + Deserialize + Clone + PartialEq`——它是共识状态机里可复制、可比较的一等对象（Raft snapshot 就是它的序列化结果）。

**优化器骨架**（`segment_optimizer.rs`，509 行）：`SegmentOptimizer` trait 的 docstring 说「provides functions which allow to re-build specified segments into a new, better one」，且「Process of the optimization is same for all optimizers. The selection of candidates and configuration of resulting segment are up to concrete implementations」。具体优化器只需实现 `name()` / `plan_optimizations()` / 配置访问器，公共的 `temp_segment()` / `optimized_segment_builder()` / `num_indexing_threads()` 由 trait 默认方法提供。

**`MergeOptimizer`**（`merge_optimizer.rs`，165 行）负责减少 segment 数量；同目录的 `indexing_optimizer.rs`（220 行）负责把小 segment 的 plain 索引转成 HNSW；还有 `vacuum_optimizer`（清理删除点）、`config_mismatch_optimizer`（配置变更后的重建）。`lib/collection/src/collection_manager/optimizers/` 下这些文件多是 `pub use shard::optimizers::...` 的再导出，真正的实现在 `lib/shard/src/optimizers/`。

## 怎么实现的

**`MergeOptimizer::plan_optimizations`** 的算法在 docstring 里用 ASCII 图讲得很清楚：把可合并 segment 按大小排序，贪心地按阈值分批 `[A B C D] [E F G] [H I J]`，合并后变成 `∅ X Y Z`（`∅` 是新创建的 appendable segment）。

代码里有一个精妙的「保证 segment 数真的减少」的逻辑：`last_candidate = (expected_segments_number + 2) - default_segments_number`；用 `.scan(0, |size_sum, ...| ...)` 累加大小，`*size_sum < threshold` 才纳入批次。若首批只有 2 个 segment（`batch.len() < 3`），就先存进 `first_batch` 不提交，等到找到第二批才一起 plan——注释解释「`[A B]` → `∅ X` 数量不变（bad），`[A B C]` 或 `[A B] [C D]` 才减少（good）」。

**`plan_optimizations_for_test`**（测试专用）做一致性校验：对每一批，把已选 segment 从 `remaining` 移除后重新规划，断言剩余规划结果等于原结果的尾部。对 merge 有一个特例：`[A B] [C D]` 允许但单独 `[C D]` 不允许。这保证规划器的**前缀不变性**——先选的批不影响后续选择。

**`optimized_segment_builder`** 的注释举了例子：S1 有 text_vectors 10000 / image_vectors 100，S2 反过来，按 vector name 统计字节数——优化时要按向量名分别合并，避免一个 segment 的多种向量互相干扰。`num_indexing_threads` 用 `max_num_indexing_threads` 取所有向量配置里最大的 `max_indexing_threads`，无向量则 auto。

**`temp_segment(save_version)`** 在 temp 目录建新段，返回 `NewSegmentToken`——优化期间写入走 proxy segment，新段建好后原子替换，读请求不中断。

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
