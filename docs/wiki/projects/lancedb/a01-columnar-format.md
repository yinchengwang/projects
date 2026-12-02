---
project: lancedb
feature: columnar-format
title: 版本化列存与一致性包装
page_type: feature
schema_version: 1
refs:
  - path: rust/lancedb/src/table/dataset.rs
    symbols: [DatasetConsistencyWrapper, DatasetState, ConsistencyMode, pinned_version, new_latest, get, update]
  - path: rust/lancedb/src/table.rs
    symbols: [version_as_of, checkout_as_of, manifest, FragmentStatistics]
---
## 一句话职责

把 Lance 的版本化列存数据集包装成「可切换一致性策略、可钉住历史版本」的表句柄，让上层读写不必关心 manifest 的刷新时机。

## 机制是什么

LanceDB 的表不是「一个可变文件」，而是**一串版本化的数据集快照**。每次写入都会产生新的 manifest，manifest 里记录 schema、fragments（分片）、indices 与统计信息。查询与写入并不直接持有 `Dataset`，而是持有 `DatasetConsistencyWrapper`——**一个可廉价克隆的句柄**（源码注释：「This can be cloned cheaply. Callers get an `Arc<Dataset>` from `get()` and call `update()` after writes to store the new version.」）。

包装器内部是 `Arc<Mutex<DatasetState>>`。`DatasetState` 有四个关键字段：

- `dataset: Arc<Dataset>`：当前看到的数据集版本；
- `tracking_branch: Option<String>`：句柄跟随的分支，与钉住的快照分支独立；
- `tracking_branch_identifier: Arc<OnceCell<refs::BranchIdentifier>>`：在时光旅行替换 dataset 之前捕获的分支身份；
- `pinned_version: Option<u64>`：`Some(v)` 表示钉在版本 v，`None` 表示跟随最新；
- `query_snapshot: bool`：区分用户可见的时间旅行与内部只读查询快照。

**一致性策略 `ConsistencyMode` 有三档**，由 `new_latest(dataset, read_consistency_interval)` 按入参选择：

1. `None` → `Lazy`：读时直接返回缓存的 dataset，不主动检查新版本；
2. `Some(0)` → `Strong`：每次 `get()` 都 `refresh_latest`；
3. `Some(d>0)` → `Eventual(BackgroundCache)`：TTL 内直接返回缓存，`d` 到期后后台刷新。源码把窗口写成 `refresh_window = min(3s, TTL/4)`，并在注释里画出表格：`t < TTL - refresh_window` 直接返回值，`t < TTL` 后台刷新并返回值，`t >= TTL` 同步刷新。

这是**「把一致性策略做成句柄状态，而不是调用参数」**的设计：同一张表的不同调用方可以各持一个不同策略的句柄，互不干扰。

## 怎么实现的

`new_latest` 的分支逻辑很直接：

```rust
let consistency = match read_consistency_interval {
    Some(d) if d == Duration::ZERO => ConsistencyMode::Strong,
    Some(d) => {
        let refresh_window = std::cmp::min(Duration::from_secs(3), d / 4);
        let cache = BackgroundCache::new(d, refresh_window);
        cache.seed(dataset.clone());
        ConsistencyMode::Eventual(cache)
    }
    None => ConsistencyMode::Lazy,
};
```

`get()` 先检查 `pinned_version.is_some()`——**一旦钉住版本，无论一致性策略是什么都返回该版本**。否则按模式分派：`Eventual` 先 `bg_cache.try_get()`，命中即返回，未命中则 `bg_cache.get(move || refresh_latest(state))`；`Strong` 直接 `refresh_latest`；`Lazy` 返回锁内 dataset。

`update(dataset)` 处理写入后的状态推进，有两个容易被忽略的边界：其一，**若句柄已经进入时间旅行模式（`pinned_version.is_some()`）或分支已变，则静默忽略更新**——源码注释解释「A concurrent checkout beat us here. The write succeeded in storage, but must not replace a pin or another branch's pointer.」；其二，只在新版本 `>=` 当前版本时才替换（同版本更新允许，用于 manifest 路径迁移这类不改版本的操作），替换后若处于 `Eventual` 模式还要 `bg_cache.invalidate()`。

`new_snapshot()` 与 `new_query_snapshot()` 提供「从现有句柄派生一个钉住版本的新句柄」：前者先 `get()` 确保状态新鲜，再用 `new_time_travel` 构造，并克隆 `tracking_branch` 与 `tracking_branch_identifier`；后者保留 `query_snapshot` 标志，注释明确「a checkout may race after this await, so the dataset and its pin provenance must instead be cloned together from one authoritative state sample」——**必须在同一个锁采样里同时取 dataset 与 pin 来源，否则签出与采样之间会有一个竞态窗口**。

版本与时间的换算在 `table.rs` 的 `version_as_of(versions, timestamp)`：从给定的 `Version` 列表里取「提交时间不晚于 timestamp 的最高版本」，找不到就报「No table version is available at or before {timestamp}」；`checkout_as_of` 先把这个结果算出来，再调用 `checkout`。表级统计 `TableStatistics` 与 `FragmentStatistics` 直接从 manifest 计算：`total_bytes` 从 `manifest().summary().total_files_size` 起算，另加每个 fragment 的 overlay 文件与索引文件的大小——**列存的成本视图也是版本化 manifest 的一部分**。

## 关键取舍

**源码事实：** `rust/lancedb/src/table/dataset.rs`（1050 行）定义 `pub struct DatasetConsistencyWrapper { state: Arc<Mutex<DatasetState>>, consistency: ConsistencyMode, shard_writer: Arc<ShardWriterCache> }`；注释「This can be cloned cheaply」。三种 `ConsistencyMode` 为 `Lazy` / `Strong` / `Eventual(BackgroundCache<Arc<Dataset>, Error>)`，窗口规则「refresh_window = min(3s, TTL/4)」。`get()` 首行锁内判断 `if state.pinned_version.is_some() { return Ok(state.dataset.clone()); }`。`update()` 注释「A concurrent checkout beat us here. The write succeeded in storage, but must not replace a pin or another branch's pointer.」，并以 `dataset.manifest().version >= state.dataset.manifest().version` 为替换条件。`rust/lancedb/src/table.rs`（8094 行）的 `version_as_of` 报错原文为「No table version is available at or before {timestamp}」，`manifest()` 返回 `dataset.manifest().clone()`，`TableStatistics` 从 `manifest().summary().total_files_size` 起算，再逐 fragment 累加 overlay 与索引大小（`rust/lancedb/src/table.rs` 中统计计算处）。

**架构推论：** 「句柄自带一致性策略」让同一张表能同时服务强一致与低延迟两类调用方，代价是策略散落在各句柄上，运维视角难以一句话回答「这张表现在是什么一致性」。

**架构推论：** 「钉住版本优先于一切策略」把时间旅行做成绝对语义——一旦 `pinned_version` 有值，`get()` 短路返回，用户能看到一个稳定的历史视图。

**架构推论：** 「同版本更新允许、旧版本写入静默忽略」是乐观并发下的保守选择：写入已经落到存储，但句柄指针不被并发签出覆盖，避免把用户从历史版本「拽回」最新。

**架构推论：** 「dataset 与 pin 来源必须同一锁采样」说明竞态不只发生在写，也发生在「派生快照」这一读路径——**读快照同样需要一致的状态采样**。

**而有一处主核明显更强：一致性与状态要能被查询。** PG 有 `pg_settings.source`（配置来源）、`pg_stat_activity.wait_event_type`（当前等待事件）与 `EXPLAIN ANALYZE`（真实执行路径），能回答「现在什么策略、在等什么、实际扫了多少行」；LanceDB 的 `ConsistencyMode` 藏在 Rust 结构体字段里，只能从代码推断，没有可观测视图。

对 agent 工程最直接的价值有五条。其一，**「一致性是句柄状态而非全局开关」**：agent 的不同任务可各持一个一致性策略。其二，**「钉住版本优先」**：长任务应钉在快照版本上，避免读到半更新状态。其三，**「并发写不能被并发签出覆盖」**：写成功与句柄推进要分开记账。其四，**「同锁采样多个相关字段」**：派生快照时必须一次性取齐状态。其五，**「状态要可查询」**：agent 系统的一致性/等待/执行路径必须能观测，否则无法自诊断。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/dataset.rs` | `DatasetConsistencyWrapper` | 可克隆的一致性句柄 |
| `rust/lancedb/src/table/dataset.rs` | `DatasetState` / `pinned_version` | 当前版本与钉住版本状态 |
| `rust/lancedb/src/table/dataset.rs` | `ConsistencyMode` | Lazy/Strong/Eventual 三档策略 |
| `rust/lancedb/src/table/dataset.rs` | `get` / `update` | 读取与写后状态推进 |
| `rust/lancedb/src/table/dataset.rs` | `new_snapshot` / `new_query_snapshot` | 派生只读快照 |
| `rust/lancedb/src/table.rs` | `version_as_of` / `checkout_as_of` | 时间到版本的换算 |
| `rust/lancedb/src/table.rs` | `manifest` / `FragmentStatistics` | 版本化 manifest 与统计 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码：dataset.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/dataset.rs)
- [Lance 列存格式项目](https://github.com/lancedb/lance)
- [PostgreSQL `pg_settings` 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

LanceDB 的一致性包装与主核（多模态数据库内核 `engine/db/`）在「**读哪个版本、何时看到新版本**」这个问题上同构，但主核的可见性更完整。

**「`pinned_version` 钉住版本」在主核里有精确对应：MVCC 的 snapshot 可见性。** `engine/db/src/txn/mvcc.h` / `mvcc.c` 用事务 ID 与 `xmin`/`xmax` 决定一行对当前事务是否可见——**PG 风格内核里一次事务看到的是一个一致快照**，与 LanceDB 把句柄钉在某个 `u64` 版本上是同一目的。

**「`ConsistencyMode` 三档」在主核里有对照：隔离级别与 `pg_settings.source`。** PG 的 `READ COMMITTED` / `REPEATABLE READ` 决定何时看到新提交；`pg_settings.source` 说明配置来自默认值、文件还是会话——**LanceDB 的策略藏在 Rust 字段里，主核/ PG 至少把配置来源做成可查询**。

**「`update()` 静默忽略旧版本」在主核里有对应：WAL 重放与 latch 配对。** `engine/db/src/wal/recovery.c` 与 `engine/db/src/common/latch.c` 用显式锁与顺序约束保证恢复/并发时不回退状态——**「写入成功不等于可见指针推进」是两者共同的纪律**。

**「buffer pool 页 vs manifest 中的 fragment」**：主核 `engine/db/src/storage/page.c` 以固定页为单位管理数据，页是 buffer pool 的换入换出单元；LanceDB 的 fragment 是不可变列存分片，由 manifest 引用——**两者都是「物理存储单元」，但 fragment 一旦提交不再改动，版本切换靠换 manifest，不靠原地改页**。

**「状态要能被查询」是主核明显更强的一处。** PG 有 `pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`pg_locks`；主核也有 `lockstat` / `catalog_stats` 等观测接口，而 LanceDB 的一致性策略与 pin 状态只在代码里，agent 无法从运行时查询「这个句柄现在钉在哪个版本、是否正在后台刷新」。

对 agent 工程最直接的价值有五条。其一，**「一致性是句柄状态而非全局开关」**：让不同任务各持策略。其二，**「钉住版本优先」**：长任务钉快照。其三，**「写成功与可见性推进分开记账」**：避免并发签出覆盖写。其四，**「同锁采样相关字段」**：派生快照一次性取齐状态。其五，**「状态与等待事件必须可查询」**：没有可观测性就没有自诊断。**
