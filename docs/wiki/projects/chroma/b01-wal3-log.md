---
project: chroma
feature: wal3-log
title: WAL3 追加写与读取日志
page_type: feature
schema_version: 1
refs:
  - path: rust/wal3/src/writer.rs
    symbols: [LogWriter, EpochWriter, append, OnceLogWriter, open_or_initialize, ensure_open]
  - path: rust/wal3/src/reader.rs
    symbols: [LogReader, scan_from_manifest, Limits, scan]
  - path: rust/wal3/src/lib.rs
    symbols: [Manifest, Fragment, LogPosition]
---
## 一句话职责

在对象存储上提供不可变 fragment + manifest 形式的写前日志，支持带争用恢复的追加与按 log position 的裁剪扫描。

## 机制是什么

**WAL3 不是本地日志文件，而是「S3 上的 parquet fragment 序列 + 一个 manifest」。** `rust/wal3/src/lib.rs` 第 44-47 行 re-export 了 `Manifest` / `ManifestBounds` / `Snapshot` / `SnapshotPointer`，第 51 行 re-export `LogWriter` / `now_micros` / `MarkDirty`，第 49 行是 `LogReader` 与 `scan_from_manifest`，第 48 行是 `write_quorum`。错误枚举 `Error`（第 57 行）把日志语义表达得很细：`UninitializedLog`、`AlreadyInitialized`、`GarbageCollected`、`LogContentionDurable/Retry/Failure`、`LogFull`、`LogClosed`、`EmptyBatch`、`AdmissionRejected`、`Backoff`、`CorruptManifest/CorruptFragment/CorruptCursor`。**光看这组错误就能读出设计意图：日志争用是三态的，不是简单的成功/失败。**

**`LogWriter` 是带泛型的门面。** 它有三个参数：`P: FragmentPointer`、`FP: FragmentManagerFactory`、`MP: ManifestManagerFactory`，内部持 `options`、`writer`、`new_fragment_publisher`、`new_manifest_publisher`、`inner: Mutex<EpochWriter<...>>`、`reopen_protection: tokio::sync::Mutex<()>`、`cmek`。注释解释 epoch 的生命周期：「Every epoch exists. An epoch goes unused→used→discarded」，epoch 用来判断何时该因争用创建新 writer。

**`OnceLogWriter` 才是真正干活的世代。** `EpochWriter`（writer.rs 第 37 行）持有 `epoch: u64` 与 `writer: Option<Arc<OnceLogWriter<...>>>`；每次争用都通过 `shutdown_epoch` 把旧世代标记为 done，下一次 `ensure_open` 发现 `done` 就 `inner.epoch += 1` 并重建。这就是「日志写入器可按世代回收」的核心。

## 怎么实现的

**打开日志有两条路径。** `initialize(&MP, writer)` 用 `Manifest::new_empty(writer)` 调 `init_manifest`；`open` 只调 `ensure_open()`，未初始化就返回 `UninitializedLog`；`open_or_initialize` 循环最多 3 次，`UninitializedLog` 时尝试 initialize（`AlreadyInitialized` 视为可接受），`LogContentionRetry` 时重试。这个 3 次循环在整个 writer 里反复出现。

**append 链路是逐层收窄的。** `append(message)` → `append_with_options(message, None)` → `append_many_with_options(vec![message], options, None)`。核心在 `append_many_with_options`：`retry_contention_internally = pin.is_none() && options.required_fragment_start.is_none()`；它构造一个闭包 `once_log_append_many` 捕获 messages/options/pin，调用 `self.handle_errors_and_contention(closure, retry_contention_internally)`。注释明确说明：**传入 `pin` 会消耗它并禁用透明争用重试**，因为 pin 无法转移到恢复后的 writer 世代——这是一条很硬的语义边界。

**`handle_errors_and_contention` 是三态争用的落点。** 循环 3 次：`LogContentionDurable` 时 shutdown 当前 epoch，再 `ensure_open()` 成功则返回 `LogContentionDurable`（数据已落盘但 manifest 争用），失败则返回 `LogContentionFailure`；`LogContentionFailure` 直接 shutdown 并返回；`LogContentionRetry` 在允许内部重试时继续循环，否则返回；`Backoff` 直接返回；其它错误 shutdown 后返回。注释在 Error 枚举里写了「manifest contention on the write path is always LogContentionDurable. If you change the write path you need to audit where it gets returned」——**这是一条留给维护者的不变量**。

**读取端区分「无 I/O 一致陈旧读」与「需要加载快照」。** `scan_from_manifest(manifest, from, limits) -> Option<Vec<Fragment>>` 是纯内存函数：范围用半开区间 `[from, from + max_records)`；若没有任何 fragment 起点 ≤ from，或没有 fragment 终点 ≥ 上界，就返回 `None` 表示需要读快照/更新的 manifest；再把重叠 fragment 排序、检查覆盖连续性，最后按 `max_bytes` 做饱和加总裁剪——超出就把最后一个 fragment pop 掉并置 `short_read = true`。

**`LogReader::scan` 走完整路径。** 它先 `manifest_load()`，失败返回 `UninitializedLog`，再 `scan_with_cache(&manifest, from, limits, &mut short_read)`。`scan_with_cache` 与 `scan_from_manifest` 的差别（源码注释）是「会加载 snapshots」。`LogReader` 还持有可选 `Arc<dyn SnapshotCache>`，通过 `with_cache` 注入。

## 关键取舍

**源码事实：** `rust/wal3/src/writer.rs`（2085 行）第 37 行 `pub struct EpochWriter`，第 32-35 行注释「An epoch goes unused→used→discarded」；第 287-290 行 `append_many_with_options` 注释原文「A supplied pin is consumed by this call and disables transparent contention retries because it cannot be transferred to a recovered writer generation」；第 426-466 行 `handle_errors_and_contention` 三态分支；第 478 行 `ensure_open` 用 `reopen_protection.lock().await` 串行化。`rust/wal3/src/reader.rs` 第 49 行 `scan_from_manifest` 是纯函数，第 41-43 行注释「Do a consistent stale read of the manifest. If the read can be returned without I/O, return Some...」。

**架构推论：** 「不可变 fragment + manifest」把并发写入变成 manifest CAS，读端可用陈旧 manifest 做无 I/O 判断——典型的 copy-on-write 日志。

**架构推论：** 「三态争用」把「数据已落盘但元数据未更新」单独表达，避免上层误判为写入失败而重复写。

**架构推论：** 「pin 禁用重试」说明跨世代的 fragment 预留无法转移，正确性优先于便利性。

**架构推论：** 「按字节裁剪时 pop 最后一个 fragment」接受短读而非超额返回，让调用方明确知道 `short_read`。

**而有一处主核明显更强：WAL 与 buffer pool 的协同。** PG 的 WAL 有 LSN、checkpoint、`pg_current_wal_lsn()`，且 buffer pool 页有 dirty bit 与 `wal_level` 协同刷盘；WAL3 的 `LogPosition` 有 offset 语义但没有与内存页的脏标记体系，读路径靠 fragment/manifest 覆盖判断补齐。

对 agent 工程的五条启示：其一，**把不可变数据与可变元数据分离**，并发写就收敛成元数据更新；其二，**失败要区分「已生效/不确定/未生效」三态**，别用布尔；其三，**跨世代的资源句柄不要自动转移**，显式禁用更安全；其四，**读路径要区分「纯内存可答」与「需要 I/O」**，让调用方控制成本；其五，**短读要显式标记**，不要悄悄截断。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/wal3/src/writer.rs` | `LogWriter` | 泛型日志写入门面，3 次争用重试 |
| `rust/wal3/src/writer.rs` | `EpochWriter` | 世代容器 unused→used→discarded |
| `rust/wal3/src/writer.rs` | `OnceLogWriter` | 单世代真正执行 append 的对象 |
| `rust/wal3/src/writer.rs` | `append` | 单条追加入口 |
| `rust/wal3/src/writer.rs` | `open_or_initialize` | 打开或初始化 manifest |
| `rust/wal3/src/writer.rs` | `ensure_open` | 确保世代可用，必要时重建 |
| `rust/wal3/src/reader.rs` | `LogReader` | 带可选快照缓存的读取器 |
| `rust/wal3/src/reader.rs` | `scan_from_manifest` | 纯内存半开区间扫描 |
| `rust/wal3/src/reader.rs` | `Limits` | max_records/max_files/max_bytes 限制 |
| `rust/wal3/src/lib.rs` | `Manifest` / `Fragment` / `LogPosition` | 日志核心数据类型 |

## 参考

- [Chroma 源码：rust/wal3](https://github.com/chroma-core/chroma/tree/main/rust/wal3)
- [WAL 原理介绍（PostgreSQL 文档）](https://www.postgresql.org/docs/current/wal-intro.html)
- [Apache Parquet 文档](https://parquet.apache.org/docs/)
- [Rust tokio Mutex 文档](https://docs.rs/tokio/latest/tokio/sync/struct.Mutex.html)

## 与主核 / AI 的关系

WAL3 与主核（多模态数据库内核 `engine/db/`）在「**日志如何成为一致性的单一真相**」上高度同构，但实现取向不同：主核的 WAL 与 buffer pool 紧耦合，WAL3 则是对象存储上的独立不可变日志。

**其一，LogPosition vs LSN。** `LogPosition::from_offset` 表达日志偏移，对应 PG 的 LSN；两者都是可比较、可持久化的单调位置。PG 有 `pg_current_wal_lsn()` 可查，WAL3 的位置只存在于 manifest 里。

**其二，manifest CAS vs WAL 段文件。** 不可变 fragment + manifest 对应 PG 的 WAL segment + control file；区别在于 WAL3 把「提交点」显式放在 manifest，PG 放在共享内存与 control file 的 LSN 协同中。

**其三，三态争用 vs MVCC 冲突。** `LogContentionDurable/Retry/Failure` 对应 PG 串行化失败时的 `40001` 与用户可重试语义——**都要区分「事务已提交但客户端不知道」的不确定态**。

**其四，陈旧读 vs MVCC 快照。** `scan_from_manifest` 用旧 manifest 做无 I/O 判断，对应 PG 用 `xmin/xmax` 与 snapshot 判断元组可见性——**读端用「足够旧的视图」换低延迟**。

**其五，短读 vs LIMIT。** `Limits` 的 `max_records/max_files/max_bytes` 与 SQL `LIMIT` 同构，但 WAL3 额外有 `short_read` 标记，PG 的 `LIMIT` 不需要（扫描器内部处理）。

**而有一处主核明显更强：checkpoint 与可见性的协同。** PG 有 `CHECKPOINT`、`pg_current_wal_lsn()`、buffer pool 的脏页刷盘共同定义「哪些数据已持久化」；WAL3 的 `ensure_open` 只保证 writer 世代可用，缺少跨内存页的持久化协同视图。

对 agent 工程的 4-5 条启示：其一，**日志用不可变段 + 可变指针**，简化并发与回溯；其二，**失败分类至少三态**，让 agent 知道能否安全重试；其三，**读路径区分内存可答与需 I/O**，agent 可按延迟预算选路径；其四，**跨代资源转移要显式拒绝**，避免隐藏的状态泄漏；其五，**截断要带标记**，让调用方知道结果不完整。
