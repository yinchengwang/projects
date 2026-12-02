---
project: usearch
feature: io-checkpoint
title: 检查点保存与加载计划
page_type: feature
schema_version: 1
refs:
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [save, load, finish, part_column_sources_t]
  - path: include/usearch/basic/shard_checkpoints.hpp
    symbols: [shard_columns, save_plan_t, load_plan_t]
---
## 一句话职责

把 RAM/VRAM 索引冻结成 SafeGraphs 格式的分区检查点，用「先写数据、最后提交头/清单」的顺序让失败保存读起来像从未存在。

## 机制是什么

`shard_save_plan` 的 `open()` docstring（第 291–318 行）说：「Every part is framed, sized and mapped here, and every header is written in finish, so a failed or cancelled save reads as absent.」——打开时只框定、 sizing、映射，头在 `finish` 才写，所以失败保存不会留下半个索引。

`finish()` 的注释（第 401–404 行）进一步说明：「every shard plan closes, its header goes into its part beside the rows and keys its tasks wrote, and a save of several parts commits with its manifest - the commit record, so a failed save leaves parts and no checkpoint.」——单 part 的头就是提交记录；多 part 用 manifest 做提交记录。

`shard_columns<shards_type_, residency_type_>` 是基本层的列视图，它把每个分片包装成 `columns<key_t, node_id_t, byte_t, u64_t>`，内含 `save_plan_t::save(range, codec)` 与 `load_plan_t::load(range, codec)`。`load_plan_t::finish()` 先 `plan.finish()` 再 `shards.reset_routing(shards.entries())`——加载完需要重建路由。

## 怎么实现的

`save(task_t const& task)` 的关键（第 381–399 行）：

```cpp
std::size_t const part = task.shard - shards_->retired_shards();
if (task.shard < shards_->retired_shards() || part >= plans_.size()) return config_mismatch_k;
if (status_t const saved = plans_[part].save(task.inner); failed(saved)) return saved;
iota_view<node_id_t> const rows = task.inner.index_nodes;
bytes_span_t const key_rows = header.rows_of(target_(part), header.key, rows.first, rows.size());
shards_[task.shard].index->keys().column().for_each_span(
    {rows.first, rows.bound}, [&](std::span<key_t const> run) {
        wrote = copy_bytes(key_rows.subspan(written, run.size_bytes()), bytes_of(run.data(), run.size()));
    });
```

键列是分块的，所以按 run 逐段拷贝到 header 预留的 key 列。注释说「The key column is chunked, so the task's keys go run by run beside its rows」。

`finish()` 里：每个 part 先 `plans_[part].finish()`，多 part 再 `frame_part_(part, fields)` 写头；任何 `on_saved` 回调返回 `cancel_k` 就停止并报 `cancelled_k`；最后多 part 走 `write_manifest_()`，单 part 走 `frame_part_(0, fields)`，然后 `residency_.end_save(...)`。

加载侧 `part_column_sources_t` 是分片列的来源描述，`load` 先把 part 的形状校验（`vetted_part_` 检查 catalog part 与 header），再 `open_shards_` 预留、`stage_keys_` 暂存，最后 `finish()` 发布。保存/加载都带状态枚举：`uninitialized_k`（计划为空）、`config_mismatch_k`（task 覆盖不全）、`contended_k`（RAM 下计数器变动）、`overflow_k`（part 短于 header）。

## 关键取舍

**源码事实：** `include/usearch/dense/shard_checkpoints.hpp` 第 291–318 行 `open()` 注释「every header is written in finish, so a failed or cancelled save reads as absent」；第 381–399 行 `save()` 用 `for_each_span` 逐 run 拷贝键列；第 417–435 行 `finish()` 多 part 以 `write_manifest_()` 提交、单 part 以 `frame_part_(0, fields)` 提交，并支持 `cancel_k`；`include/usearch/basic/shard_checkpoints.hpp` 第 63–123 行 `save_plan_t` / `load_plan_t`，后者 `finish()` 调 `reset_routing`。

**架构推论：** 「头最后写」把提交点缩到一次写头/清单操作，失败即无检查点——这是存储系统经典的 write-ahead 提交纪律。

**架构推论：** 「键列分块逐段拷贝」避免一次性收集所有键，代价是 save 任务要在 header 里预留精确的 key 行区间。

**架构推论：** 「取消回调在提交前」让长保存可中止而不留残骸，但取消后的临时 part 文件清理依赖实现。

**架构推论：** 「加载后重置路由」把索引结构重建与数据加载分离，避免加载期间维护路由的开销。

**而有一处主核明显更强：PostgreSQL 的 `WAL` + `CHECKPOINT` 有崩溃恢复与 `pg_locks`/`wal_level` 可查，且 `VACUUM FULL` 重写表时保持原子可见；这里只保证「保存失败读起来不存在」，没有跨检查点的增量日志或恢复点查询。**

对 agent 工程的启示：其一，**提交记录最后写**；其二，**大列分块拷贝**；其三，**长操作支持取消且不留半成品**；其四，**加载后重建派生结构**；其五，**持久化要有可查询的恢复点**（对应 `CHECKPOINT`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/shard_checkpoints.hpp` | `save` / `load` / `finish` | 分片检查点计划与提交 |
| `include/usearch/dense/shard_checkpoints.hpp` | `part_column_sources_t` | 分片列来源描述 |
| `include/usearch/basic/shard_checkpoints.hpp` | `shard_columns` | 分片列视图 |
| `include/usearch/basic/shard_checkpoints.hpp` | `save_plan_t` / `load_plan_t` | 保存/加载任务计划 |

## 参考

- [USearch dense shard_checkpoints.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/shard_checkpoints.hpp)
- [SafeGraphs 序列化格式](https://github.com/unum-cloud/safegraphs)
- [PostgreSQL WAL 与检查点文档](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系

检查点计划，与主核（多模态数据库内核）在「**一次持久化如何定义提交点、如何处理失败与取消**」这个问题上是同构的。

**「头最后写」对应主核的 WAL 提交记录**——数据页可以先落盘，只有提交记录落盘才事务可见；`finish()` 的 `frame_part_` / `write_manifest_` 正是提交点。

**「取消回调在提交前」对应主核 `VACUUM FULL` 可被取消且不破坏表**——中途取消不留可见残骸。

**「键列分块逐段拷贝」对应主核 TOAST 的分块存储**——大列按 chunk 处理，避免一次性物化。

**差距**：主核有 `pg_stat_progress_vacuum` 与 `pg_locks` 可查持久化进度和持有锁，`shard_save_plan` 只有 `on_saved` 回调，没有可查询状态面。

对 agent 工程的五条启示：其一，**提交点收敛到最后一步**；其二，**大对象分块拷贝**；其三，**取消要在提交前生效**；其四，**派生结构加载后重建**；其五，**持久化进度可观测**。
