---
project: chroma
feature: wal3-gc
title: WAL3 垃圾回收与仲裁写
page_type: feature
schema_version: 1
refs:
  - path: rust/wal3/src/gc.rs
    symbols: [GarbageCollector, GarbageCollectionState, ScrubError]
  - path: rust/wal3/src/quorum_writer.rs
    symbols: [write_quorum]
  - path: rust/wal3/src/cursors.rs
    symbols: [CursorStore, INTRINSIC_CURSOR, CursorWitness]
---
## 一句话职责

用三阶段协议安全删除对象存储上的旧 fragment 与 snapshot，并用仲裁写和 ETag 游标保证并发安全。

## 机制是什么

**垃圾回收在 WAL3 里不是「删文件」，而是一个带 token 的三阶段协议。** `rust/wal3/src/gc.rs` 第 22 行 `const GARBAGE_PATH: &str = "gc/GARBAGE"`；第 26-31 行注释解释 `GarbageCollectionState`：「Token produced by GC phase 1 and consumed by phase 3. Pins the deletion plan and its ETag so an overlapping run cannot substitute another plan.」——**阶段 1 产出的 token 绑定了删除计划和 ETag，阶段 3 只认这个 token，防止并发 GC 互相替换计划**。

**`Garbage` 描述「删什么」，`GarbageCollectionState` 描述「谁授权删」。** `Garbage`（第 75 行）含 `snapshots_to_drop`、`snapshots_to_make`、`snapshot_for_root`、`fragments_to_drop_start/limit`、`fragments_to_drop_uuid_limit: Option<FragmentUuid>`、`fragments_are_uuids: bool`、`setsum_to_discard: Setsum`、`first_to_keep: LogPosition`。其中 `setsum` 是对被丢弃内容的校验和集合（来自 `setsum` crate），意味着 GC 不仅删除还记录「删掉了哪些内容」。

**`GarbageCollectionState` 还携带「已确认收集」的 UUID 集合。** 注释说明：阶段 3 对这些 UUID 无条件删除，而对存储上其它未列出的 fragment 施加宽限期（grace period）。这是针对「客户端复制到 S3 但没写进 Spanner」的孤儿 fragment 的专门处理——`fragments_to_drop_uuid_limit` 注释原文「including orphaned fragments from clients that replicated but could not write to Spanner」。

## 怎么实现的

**三阶段入口在 `GarbageCollector` 上。** 第 561 行 `pub struct GarbageCollector<P, FP, MP>` 只持有 `log: Arc<OnceLogWriter<...>>`；`open` 用 `OnceLogWriter::open_for_read_only_and_stale_ops` 打开只读 writer。三个方法：`garbage_collect_phase0_reset_garbage`（第 593 行，把 pending gc/GARBAGE 状态清空）、`garbage_collect_phase1_compute_garbage`（第 600 行，返回 `Option<GarbageCollectionState>`）、`garbage_collect_phase3_delete_garbage`（第 610 行，消费 token）。另有 phase2 更新 manifest 的入口在 `LogWriter` 上（writer.rs 第 377 行），四步严格顺序：**reset → compute → update manifest → delete**。

**phase1 先算快照与 fragment 的边界。** `Garbage::new` 把 manifest 里的 snapshot 按 `snap.limit <= first_to_keep` 分为丢弃、`(start..limit).contains(first_to_keep)` 分为需替换；若需替换的 snapshot 多于一个就返回 `Error::CorruptGarbage("More than one snapshot needs replacing")`。fragment 则按 `frag.limit <= first_to_keep` 过滤。`from_manifest_and_garbage` 在 phase2 之前从 manifest 提取 `f.limit <= garbage.first_to_keep` 的 fragment UUID，绑定到 token。

**仲裁写是独立原语。** `write_quorum(futures, min_futures_to_wait_for, timeout) -> Vec<Option<Result<S, E>>>`（quorum_writer.rs 第 34 行）：第一阶段等到 `ok_count >= min_futures_to_wait_for` 就停；第二阶段在剩余 timeout 内尽量收集其它结果；最后 drop `pending` 取消剩余 future。注释明确「The results are returned in the same order as the input futures」，`None` 表示因超时被取消。这是「多副本写入只要满足 quorum 就返回」的标准实现，且**保留了每个副本的独立结果**便于诊断。

**游标是有条件的 CAS。** `CursorStore`（cursors.rs 第 100 行）持 `storage`、`prefix`、`writer`、`semaphore: tokio::sync::Semaphore`，注释「This semaphore keeps the cursor store to a percentage of all traffic」。`load` 用 `get_with_e_tag` 读，缺 ETag 返回 `Error::CorruptCursor`；`init` 用 `PutMode::IfNotExist`；`save` 用 `PutMode::IfMatch(witness.e_tag.clone())`——**用 ETag 做乐观并发控制**。有名游标 `INTRINSIC_CURSOR`（第 13 行）是 `unsafe { CursorName::from_string_unchecked("compaction") }`，注释解释这是 compaction offset 的 well-known cursor；`CursorName::validate` 要求非空 ASCII 字母数字加下划线。

## 关键取舍

**源码事实：** `rust/wal3/src/gc.rs` 第 28-31 行注释原文「Pins the deletion plan and its ETag so an overlapping run cannot substitute another plan」；第 81-85 行描述 `fragments_to_drop_uuid_limit` 时提到「orphaned fragments from clients that replicated but could not write to Spanner」；第 561 行 `GarbageCollector` 只包一个 `Arc<OnceLogWriter>`；第 593/600/610 行三阶段方法。`rust/wal3/src/quorum_writer.rs` 第 60-71 行 Phase 1 等到 `ok_count < min_futures_to_wait_for` 停止，第 73-99 行 Phase 2 在 timeout 内收集，第 101 行「Dropping pending cancels any remaining futures」。`rust/wal3/src/cursors.rs` 第 180 行 `PutMode::IfMatch(witness.e_tag.clone())`。

**架构推论：** 「token 绑定 ETag」把 GC 从「看起来该删就删」升级为「只有拿到授权才能删」，避免两轮 GC 交叉造成误删。

**架构推论：** 「孤儿 fragment 宽限期」承认分布式写入的不确定性：S3 成功但 Spanner 失败的对象不能立刻删。

**架构推论：** 「仲裁写保留每副本结果」让上层能区分「多数成功但某副本落后」，为修复提供信息。

**架构推论：** 「游标 CAS + semaphore」把并发控制分成乐观锁（正确性）与信号量（资源保护）两层。

**而有一处主核明显更强：Vacuum 的可观测性与可取消性。** PG 的 `VACUUM FULL` 有 `pg_stat_progress_vacuum` 显示阶段与进度，且可 `pg_cancel_backend`；WAL3 的三阶段 GC 只有代码层阶段方法，没有运行期进度视图或取消点。

对 agent 工程的五条启示：其一，**多阶段副作用操作要用 token 绑定计划**，拒绝过期授权；其二，**分布式删除要处理孤儿对象**，给宽限期而非立即删；其三，**仲裁写要保留每个副本的结果**，便于定位落后副本；其四，**乐观锁用 ETag/CAS**，别用读-改-写裸写；其五，**长任务要有阶段进度可观测**，agent 才能监控和取消。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/wal3/src/gc.rs` | `GarbageCollectionState` | 阶段 1 产出、阶段 3 消费的删除授权 token |
| `rust/wal3/src/gc.rs` | `GarbageCollector` | 三阶段 GC 的入口容器 |
| `rust/wal3/src/gc.rs` | `ScrubError` | 日志 scrub 校验错误类型 |
| `rust/wal3/src/quorum_writer.rs` | `write_quorum` | 两阶段仲裁写原语 |
| `rust/wal3/src/cursors.rs` | `CursorStore` | ETag CAS 游标存储，带信号量限流 |
| `rust/wal3/src/cursors.rs` | `INTRINSIC_CURSOR` | compaction 专用 well-known 游标名 |
| `rust/wal3/src/cursors.rs` | `CursorWitness` | 游标值 + ETag 的见证对 |

## 参考

- [Chroma 源码：rust/wal3/src/gc.rs](https://github.com/chroma-core/chroma/blob/main/rust/wal3/src/gc.rs)
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)
- [Amazon S3 条件写入文档](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-requests.html)
- [Rust FuturesUnordered 文档](https://docs.rs/futures/latest/futures/stream/struct.FuturesUnordered.html)

## 与主核 / AI 的关系

WAL3 GC 与主核（多模态数据库内核 `engine/db/`）在「**回收空间时如何保证不破坏在途读者**」上对照：PG 用 MVCC + VACUUM，WAL3 用 manifest token + 三阶段协议。

**其一，GC token vs VACUUM 的 xmax 边界。** `GarbageCollectionState` 绑定删除计划与 ETag，对应 PG 用 oldest xmin 决定哪些元组可回收——**都是「用运行期证据界定可删除集合」**。

**其二，三阶段 vs VACUUM 阶段。** reset→compute→update manifest→delete 对应 vacuum 的 scan heap→vacuum index→truncate；PG 在 `pg_stat_progress_vacuum` 暴露阶段，WAL3 只有代码方法。

**其三，孤儿 fragment vs 两阶段提交悬空。** 「S3 复制成功但 Spanner 未写入」对应 PG 的 prepared transaction 悬空（`pg_prepared_xacts`），两者都要给疑似悬挂对象宽限期。

**其四，仲裁写 vs 同步复制。** `write_quorum` 的 `min_futures_to_wait_for` 对应 PG 的 `synchronous_commit` / quorum 提交——**都是「多数成功即可确认」**。

**其五，ETag CAS vs 共享锁。** `CursorStore::save` 的 `IfMatch(e_tag)` 对应 PG 对系统目录行加的 row lock；两者都用乐观/悲观并发控制保护共享状态。

**而有一处主核明显更强：回收进度的运行时可见性。** PG 的 `pg_stat_progress_vacuum` + `pg_stat_activity` 能回答「现在在清理哪张表、扫了多少页」；WAL3 的 GC 没有等价视图，agent 只能从日志推断。

对 agent 工程的 4-5 条启示：其一，**破坏性操作要两段授权**（计算计划 + 消费 token），避免误删；其二，**给分布式孤儿对象留宽限期**；其三，**仲裁写保留逐副本结果**，支撑自愈；其四，**共享状态更新用 ETag/CAS**；其五，**长任务暴露阶段进度与取消点**，让 agent 能安全编排维护操作。
