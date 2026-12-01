---
project: prometheus
page_type: overview
display_name: Prometheus
repo: https://github.com/prometheus/prometheus
license: Apache-2.0
language: Go
stars: 67751
stars_as_of: 2026-11-22
refs:
  - path: ./tsdb/db.go
    symbols: [DB, Head, Open]
  - path: ./promql/engine.go
    symbols: [Engine, exec, EvalStmt]
  - path: ./tsdb/compact.go
    symbols: [Compactor, compact]
---
## 一句话职责

拉取式时序数据库加 PromQL 查询引擎：把「按 series 组织的、append-only 的时间序列」写进本地 TSDB，再按时间区间做向量化查询。

## 机制是什么

Prometheus 的机制可以按三条主线切分：

**写入侧（TSDB）。** `Head` 是内存中最近样本的容器，带 `chunkRange`、`numSeries` 与 native histogram 计数，还有一个 `wal, wbl *wlog.WL` 负责崩溃恢复。样本按 series 写进 `XORChunk` 压缩块；超过 `chunkRange` 后切出新的不可变 `Block` 落盘，`Compactor` 在后台把小块合并成大块并执行保留策略。乱序样本走单独的 OOO 路径（`minOOOTime` / `maxOOOTime` 与 `lastMemoryTruncationTime`）。

**查询侧（PromQL）。** `Parser` 把查询文本解析成 AST；`Engine.exec` 按 `EvalStmt` 逐节点求值，即时查询与范围查询共用同一套求值器。

**采集与远端。** `scrapeLoop` 按目标周期拉取、解析文本协议并写入 TSDB；`storage/remote` 用 `Encode` 把样本编码成远端写协议，支持 fanout 到多个远端。

**这条切分的价值在于「时间维度的存储模型」和 OLTP 完全不同。** 主核 `engine/db/` 的堆表按行组织、按主键 B+ 树索引；Prometheus 按 series（标签集的哈希）组织、按时间追加写入、从不原地更新。查询不是「找一行」，而是「找一段时间内的一个序列」。

## 怎么实现的

本文按 **5 个机制域、共 10 篇机制页** 组织：

**A 时序存储头与 WAL（2 篇）**、**B 块与压缩（2 篇）**、**C 查询引擎（3 篇）**、**D 采集与远端（2 篇）**、**E 数据模型（1 篇）**。

**A 组讲「最新数据放哪」。** 时序存储头那一篇讲 `Head` 的内存结构与 `append` 路径，*native histogram 计数与 OOO 时间边界*，*`zeropool.Pool` 与 `sync.Pool` 的对象复用*。预写日志那一篇讲 `loadWAL` 的并发重放（`WALReplayConcurrency`、`walSubsetProcessor`、按 series ID 分区），*`unknownSeriesRefs` 之类的异常计数*。

**B 组讲「数据怎么冻结与合并」。** 不可变块那一篇讲 `Block` 的索引与 `blockChunkReader`，*`DB.blocks` 与 `lastGarbageCollectedMmapRef` 的可见性边界*。后台压缩那一篇讲 `Compactor` 的 `compact` 流程，*`retentionMtx` 保护运行时可变的保留配置*，*`oooWasEnabled` 决定是否保留 OOO 压缩能力*。

**C 组讲「查询」。** XOR 块编码那一篇讲 `XORChunk` 的时间/值差分与 `Appender` 的写入约束。PromQL 引擎那一篇讲 `Engine.exec` 与 `EvalStmt`，*矩阵选择器与函数节点的求值*。解析器那一篇讲 `ParseExpr` 与 `Parser` 的优先级与错误位置。

**D 组讲「数据怎么进来、怎么出去」。** 拉取采集那一篇讲 `scrapeLoop` 的循环、目标管理、样本入库。远端编解码那一篇讲 `Encode` 的协议转换与 `QueueManager` 的可靠性权衡。

**E 组只剩一篇，讲「series 的身份与直方图样本」。** 标签与直方图那一篇讲 `Labels` 的排序/哈希约定与 `Builder` 的复用，*`Histogram` 的 bucket 表示与 native histogram 的 schema*。

**盘点范围**：769 个 go 文件、约 41.8 万行。`tsdb/` 6.3 万、`storage/remote/` 3.1 万、`promql/` 2.7 万、`web/api/` 2.3 万、`scrape/` 2.2 万、`model/textparse/` 2.1 万、`promql/parser/` 1.65 万、`tsdb/chunkenc/` 1.45 万、`model/histogram/` 1.2 万。`discovery/` 与 `web/` 的 UI 部分不建页。

## 关键取舍

**最重要的取舍是「append-only 而非原地更新」。** Prometheus 的样本一旦写入不再修改，所以**没有事务、没有行锁、不写 undo**——换来的是极高的写入吞吐和「查询只读不可变块」的并发模型。代价是**删除只能靠 tombstone 标记 + 压缩时重写**。

**第二个取舍是「按 series 而非按行组织」。** 主核的堆表把一行所有列放在一起；Prometheus 把**同一 series 的所有样本按时间连续存放**。这让「查一个序列的一段时间」变成顺序读，而「查一个时刻的所有 series」变得昂贵。

**第三个取舍是「内存头 + 定期冻结成不可变块」。** 这是 LSM 思路在时序场景的变体：写走内存与 WAL，读要合并内存头与磁盘块。`DB.blocks` 与 `Head` 的可见性边界就是「哪些数据能被查询看到」。

**第四个取舍是「PromQL 不做通用 SQL」。** 查询语言只表达「对时间序列的向量运算」，没有 join、没有子查询的任意嵌套——换来的是引擎可以假设数据形状，不需要通用优化器。

**与主核（多模态数据库内核）的关系**：两者在「WAL 先行」「不可变块/页 + 后台整理」「保留策略由参数控制」上同构，*但主核面向 OLTP、支持原地更新与 MVCC 快照，Prometheus 只支持 append 与 tombstone*。**主核更强的一处是「可观测性内建」**：`pg_stat_activity`、`pg_stat_progress_vacuum`、`pg_index.indisvalid` 让「现在在做什么、做到哪了」随时可查；Prometheus 的 `Compactor` 只有指标计数器，没有「当前压缩任务执行到哪个块」的进度视图。

**与 AI 工程的关系**：六个机制对 agent 系统直接可用。*其一，**「append-only 简化并发」**——agent 的审计日志/记忆写入要避免原地修改*。*其二，**「按主体组织而非按时间组织」**——agent 的会话记忆要按 session 而非按条存储*。*其三，**「内存头 + 定期冻结」**——agent 的热数据与冷数据要分层*。*其四，**「WAL 先行保证恢复」**——agent 的状态变更要先落日志*。*其五，**「保留策略可运行时变更」**——agent 的记忆遗忘要能动态调参*。*其六，**「异常计数要显式」**——agent 的丢样本/丢消息要计数而非静默*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsdb/db.go` | `DB` / `Open` | TSDB 顶层与前缀初始化 |
| `tsdb/head.go` | `Head` / `append` | 内存头与写入路径 |
| `tsdb/head_wal.go` | `WAL` / `wal` | WAL 重放（并发分区） |
| `tsdb/block.go` | `Block` | 不可变块 |
| `tsdb/compact.go` | `Compactor` / `compact` | 后台压缩与保留 |
| `tsdb/chunkenc/xor.go` | `XORChunk` / `Appender` | 浮点样本压缩 |
| `promql/engine.go` | `Engine` / `exec` / `EvalStmt` | 查询执行 |
| `promql/parser/parse.go` | `ParseExpr` / `Parser` | 查询解析 |
| `scrape/scrape.go` | `scrapeLoop` | 拉取采集循环 |
| `storage/remote/codec.go` | `Encode` | 远端协议编码 |
| `model/labels/labels_common.go` | `Labels` / `Builder` | series 身份 |
| `model/histogram/histogram.go` | `Histogram` | 直方图样本 |

## 参考

- [Prometheus 源码仓库](https://github.com/prometheus/prometheus)
- [Prometheus 存储文档](https://prometheus.io/docs/prometheus/latest/storage/)
- [PromQL 基础文档](https://prometheus.io/docs/prometheus/latest/querying/basics/)
- [Prometheus 远端写规范](https://prometheus.io/docs/specs/remote_write_spec/)

## 与主核 / AI 的关系

Prometheus 与主核（多模态数据库内核）在四个核心问题上给出同构的答案，但适用场景差异明显——**这四个同构点恰好是本组 10 篇机制页的骨架**。

**其一，WAL 先行。** `Head` 的每次写入都先追加到 `wal, wbl *wlog.WL`，崩溃时用 `loadWAL` 重放，与 `engine/db/wal/` 的预写日志同构——**「先落日志再改内存」**。**主核更强的部分在于组提交与 checkpoint**（`wal_group.c`），Prometheus 的 WAL 是分段追加 + 定期截断。

**其二，不可变块 + 后台整理。** `Block` 一旦落下不再修改，`Compactor` 后台合并小块并执行保留，与主核的 `storage/heap_compact.c` + `txn/vacuum.c` 同构——**「写入产生新结构、后台归并旧结构」**。**差异是主核要维护 MVCC 可见性，Prometheus 只需 tombstone 标记。**

**其三，内存层与磁盘层的可见性边界。** `DB.blocks` 与 `Head` 共同构成「查询能看到什么」，与主核的 `Snapshot` 语义同构。

**其四，参数化保留策略。** `retentionMtx` 保护运行时可变的保留配置，与主核的 `pg_settings` 同构——**「策略要能运行时改，且改动要有锁保护」**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「长任务要有进度视图」。** **主核有 `pg_stat_progress_vacuum` / `pg_stat_progress_create_index` / `pg_stat_progress_copy`**；**Prometheus 的 `Compactor` 只有指标计数器，没有「当前合并哪个块、进度到哪」的视图**。**agent 的后台任务（索引重建、记忆整理、批量重排）同样需要这种进度视图**。

**另一个值得注意的差异是「异常要显式计数」。** Prometheus 的 `unknownSeriesRefs` / `unknownSampleRefs` / `mmapOverlappingChunks` 用独立计数器统计「本该出现却缺失的引用」——**「静默丢数据是最难查的 bug」**。**这与主核的 `pg_stat_io` 统计读/写/扩展错误是同一纪律**，**值得 agent 在消息丢弃、工具超时、上下文裁剪时照做**。

**对 AI 工程，Prometheus 的六个机制直接可用。** 其一，**「append-only 简化并发」**：agent 的审计日志与记忆写入应避免原地修改。其二，**「按主体组织而非按条组织」**：agent 的会话记忆按 session 存。其三，**「内存头 + 定期冻结」**：agent 的热数据与冷数据分层。其四，**「WAL 先行保证恢复」**：agent 的状态变更先落日志。其五，**「保留策略可运行时变更」**：agent 的记忆遗忘要能动态调参。其六，**「异常计数要显式」**：agent 的丢样本要计数而非静默。**
