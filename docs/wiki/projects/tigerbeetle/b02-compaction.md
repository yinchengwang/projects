---
project: tigerbeetle
feature: compaction
title: 按拍推进的确定性 Compaction
page_type: feature
schema_version: 1
refs:
  - path: src/lsm/compaction.zig
    symbols: [ResourcePoolType, CompactionType, compaction_tables_input_max, compaction_block_count_beat_min]
---
## 一句话职责

`Compaction` 以「拍（beat）」为单位把 LSM 表从 level A 移动或归并到 level B，并把物理 I/O 统计与逻辑进度严格隔离以保证所有副本状态一致。

## 机制是什么

文件头注释给出六步算法：①给定相邻 level A / B（A+1=B）与 A 中一张表；②若 A 的 key 范围与 B 无交集，直接把表移到 B；③否则用 A 与所有相交 B 表的 sort-merge 建迭代器，同 key 取 A 弃 B；④把归并结果写成新表；⑤在 Manifest 里把输入表的 `snapshot_max` 更新为对后续读事务不可见；⑥把新 B 层表插入 Manifest。注释还给出 tombstone 特例 `compaction_must_drop_tombstones`：**当 B 是最后一层或该 key 在更深层不存在时可以丢弃墓碑**。

`ResourcePoolType(Grid)` 是「所有 compaction 共享的资源池」（第 81 行），持有三类 IOPS 队列：`reads: IOPSType(BlockRead, lsm_compaction_iops_read_max)`、`writes: IOPSType(BlockWrite, ...)`、`cpus: IOPSType(CPU, 1)`。注释很直白：「While we don't currently have a CPU pool, we already treat CPU as a resource, by storing it in a ring-buffer of length one」。

`CompactionType(Tree, Storage)` 是单棵树的 compaction 状态机（第 288 行），`stage` 枚举是 `inactive / beat / paused`；Forest 用 `paced to run in an arbitrary amount of beats` 的方式驱动它。

## 怎么实现的

**输入表上界。** `compaction_tables_input_max = 1 + constants.lsm_growth_factor`：注释推导是「+1 from level A, +lsm_growth_factor from level B」，因为输入表选择用 least-overlap，A 表不可能同时与额外的 B 表重叠。输出表上界 `compaction_tables_output_max` 取同一个值（最坏情况无覆盖、无墓碑丢弃）。

**每拍最小块预算。** `compaction_block_count_beat_min = (1+1) + (1+2) + lsm_compaction_queue_read_max`：注释拆解为「一个输出 index + value 块、level A 一个 index 块、level B 两个 index 块（允许预取）、两个输入表各 `queue_read_max/2` 个 value 块」。这是「一拍必须能携带的状态」的下界，保证暂停/恢复不需要额外内存。

**确定性 vs 非确定性严格分离。** 源码注释是最精彩的部分：`counters: CompactionCounters` 跟踪物理 I/O，「not fully deterministic. In particular, in and dropped values can vary between the replicas」；而 `quotas` 跟踪逻辑进度，「determine pacing and must be deterministic」，按已消费的输入值计数。`beat_exhausted()` / `half_bar_exhausted()` 只基于 quotas 判定，**物理 I/O 的快慢不影响副本间一致性**。

**快照与 manifest 更新时序。** `op_min` 是 half-bar 的第一个 op，注释给出公式：完成后 `op_min + half_bar_beat_count - 1` 成为输入表的 `snapshot_max`，`op_min + half_bar_beat_count` 成为输出表的 `snapshot_min`——**输入/输出表的可见性窗口不重叠且无缝衔接**。`manifest_entries` 用 `BoundedArrayType` 缓存 insert/move 操作，注释说「Manifest log appends are queued up until half_bar_complete is explicitly called to ensure they are applied deterministically relative to other concurrent compactions」。

**资源池的块状态机。** `Block.stage` 枚举在 free → build_index/build_value → read_index/read_value → merge → write_value/write_index → free 之间流转，注释逐阶段标明「in the resource pool」「owned by a table builder」「in the read queue and used by merge」等语义——**每块 buffer 的生命周期在类型里显式化**。
## 关键取舍

**源码事实：** `src/lsm/compaction.zig`（2378 行）文件头六步算法与 tombstone 特例 `compaction_must_drop_tombstones`；`ResourcePoolType` 在 81 行，持有 reads/writes/`cpus: IOPSType(CPU, 1)`；`CompactionType` 在 288 行，`stage: enum { inactive, beat, paused }`；`compaction_tables_input_max = 1 + constants.lsm_growth_factor`（61 行）；`compaction_block_count_beat_min = (1+1)+(1+2)+lsm_compaction_queue_read_max`（73 行）；`counters` 注释 "not fully deterministic"，`quotas` 注释 "must be deterministic"（362-369 行）；`manifest_entries` 缓存到 `half_bar_complete`（399 行）。

**架构推论：** 「物理 I/O 计数非确定、逻辑配额确定」是分布式 LSM 的核心纪律——compaction 速度可以因机器而异，状态演进必须逐 op 一致。

**架构推论：** 「每拍最小块预算」把暂停/恢复的内存需求变成编译期常量，便于容量规划。

**架构推论：** 「manifest 追加延迟到 half-bar 完成」把并发 compaction 的写入顺序固定下来。

**架构推论：** 「least-overlap 输入选择」用贪心换取输入表数量上界，使最坏情况可静态计算。

而有一处主核明显更强：**`engine/db/` 用 `VACUUM FULL` / `EXPLAIN ANALYZE` 等运维入口可直接观察重写进度与代价**；TigerBeetle 的 compaction 进度只体现在代码里的 `quotas` 字段与 trace，缺少 SQL 级「当前 compaction 在哪个 level、已消费多少输入值」的查询视图。

对 agent 工程最直接的价值有五条。其一，**确定性进度与非确定性耗时分离**：agent 的调度决策不能依赖本地执行速度。其二，**按拍预算**：长任务切成可暂停的 beat，每拍携带的状态要有下界。其三，**manifest 追加延迟提交**：并发任务的副作用要按固定顺序落盘。其四，**贪心输入选择给上界**：批处理任务的输入规模要可静态界定。其五，**块状态机显式化**：agent 任务队列的每个中间态都应有名字和转移条件。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/lsm/compaction.zig` | `ResourcePoolType` | 所有 compaction 共享的 I/O/块资源池 |
| `src/lsm/compaction.zig` | `CompactionType` | 单棵树 compaction 状态机（2378 行文件） |
| `src/lsm/compaction.zig` | `compaction_tables_input_max` | 输入表数量上界 |
| `src/lsm/compaction.zig` | `compaction_block_count_beat_min` | 单拍最小块预算 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [TigerBeetle 内部文档：LSM compaction](https://tigerbeetle.com/docs/internals/lsm)
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** PG 的 B-tree 通过 `VACUUM` / `VACUUM FULL` 回收死元组，是**就地页面整理**；TigerBeetle 的 compaction 是**把整张表从 level A 归并写到 level B**，`snapshot_min/snapshot_max` 控制可见性切换。PG 有 `pg_stat_progress_vacuum` 可查进度，TigerBeetle 的进度只在 `quotas` 字段里，需读 trace。

**对 agent 工程的启示：** 其一，调度决策依赖确定性配额而非本地耗时；其二，长任务切成可暂停的 beat 且预算可证明；其三，并发副作用延迟到固定检查点统一提交；其四，批处理输入规模用贪心选择给出静态上界；其五，任务队列中间态显式命名。
