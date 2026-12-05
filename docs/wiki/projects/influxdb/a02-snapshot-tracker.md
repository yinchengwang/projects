---
project: influxdb
feature: snapshot-tracker
title: WAL 期间追踪与快照触发的双阈值
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_wal/src/snapshot_tracker.rs
    symbols: [SnapshotTracker, WalPeriod, snapshot, snapshot_in_order_wal_periods, snapshot_all, number_of_periods_to_snapshot_after]
  - path: influxdb3_wal/src/object_store.rs
    symbols: [flush_buffer_into_contents_and_responses, acquire_snapshot_permit, WalFileRemover, remove_snapshot_wal_files, wal_path]
  - path: influxdb3_wal/src/lib.rs
    symbols: [background_wal_flush, SnapshotDetails, force_flush_buffer, unsnapshotted_since, cleanup_snapshot]
---
## 一句话职责

把每个刷出的 WAL 文件登记成一个「期间」，据此决定什么时候把内存缓冲变成 Parquet 文件，并在快照完成后把已经没用的 WAL 文件删掉——它是「什么时候该落盘」这个问题的唯一答案。

## 机制是什么

`snapshot_tracker.rs` 的模块注释先说明它为什么可以脱离 WAL 存在：「The tracker is useful even for setups without a WAL configured as it can be used to ensure that data in the write buffer is persisted in blocks that are not too large and unlikely to overlap.」也就是说，「按时间窗切块、避免块之间重叠」这件事本身是目的，WAL 只是让期间有物理载体。

追踪器的状态只有五样：`last_snapshot_sequence_number`（上次快照序号）、`last_wal_sequence_number`（上次 WAL 序号）、`wal_periods: Vec<WalPeriod>`（还没被快照覆盖的期间）、`snapshot_size`（配置里的批大小）、`gen1_duration`（输出时间窗）。`WalPeriod` 更小：`wal_file_number`、`min_time`、`max_time`，以及 `added_at: Option<Time>`——最后一个字段是墙钟年龄触发器的燃料，注释说明它记录「墙钟时间 the period entered the tracker (written or replayed)」。

触发条件由 `should_run_snapshot` 给出，只有两条：`force_snapshot` 为真，或者 `wal_periods.len() >= number_of_periods_to_snapshot_after()`。后者返回 `snapshot_size + snapshot_size / 2`——**1.5 倍**，默认 `snapshot_size = 600` 时即 900 个文件。注释解释了为什么是 1.5 而不是 1：「to ensure that we don't snapshot before we've buffered up enough data to fill a gen1 chunk」。

真正决定「快照到哪」的是 `snapshot` 方法，它有三档结果：

- 若 `wal_periods.len() >= 3 * snapshot_size`（默认 1800 个文件），走 `snapshot_all`，把所有期间一次性交出；
- 若 `force_snapshot` 为真，同样走 `snapshot_all`；
- 否则走 `snapshot_in_order_wal_periods`，只交出「时间上安全」的那一段。

`snapshot_in_order_wal_periods` 的判据值得逐字读：取**最后一个期间**的 `max_time`，把它向下取整对齐到 `gen1_duration` 得到水位 `t`，然后把所有满足 `period.max_time < t` 的期间切出来。含义是：**正在写入的那个时间窗还没结束，不能落盘**，只落它之前已经封口的窗。注释里还点明了这个选择的代价：「for default config (gen1 duration is 10m / flush interval 1s), it leaves behind 300 wal periods」——即留下约 300 个期间不落盘，换来的是「当前窗不会被切成两半」。

`snapshot_all` 的算法不同：把全部期间 `mem::take` 出来，取所有 `max_time` 的最大值，向上对齐到 `gen1_duration` 的**下一个**边界（`max_time - max_time % gen1 + gen1`），然后把首尾序号一起包进 `SnapshotDetails`。这是「不管窗有没有封口，全都落盘」的路径，用于内存压力与强制快照。

`SnapshotDetails` 是交给下游的完整指令：`snapshot_sequence_number`、`end_time_marker`（「All chunks with data before this time can be snapshot and persisted」）、`first_wal_sequence_number` 与 `last_wal_sequence_number`（「All wal files with a sequence number >= / <= to this can be deleted once snapshotting is complete」）、`forced`。注意 `first` 用 `>=`、`last` 用 `<=`——两个边界都是闭区间，注释的措辞不严谨但代码里 `wal_remover` 的区间计算是一致的。

第三个触发器是年龄，它绕开了「按期间数」的盲区。`unsnapshotted_since` 的注释说得很清楚：「snapshots otherwise trigger on the number of periods, which a trickle or idle node may never reach」——涓流写入或空闲节点可能永远凑不满 900 个期间，于是数据在内存里无限期停留。`oldest_period_added_at` 返回最老未快照期间的入表时间，由 `WalObjectStore` 转成 `unsnapshotted_since` 上报，外层据此强制快照。

## 怎么实现的

调度主体是 `influxdb3_wal/src/lib.rs` 的 `background_wal_flush`：一个 `tokio::spawn` 出来的循环，用 `tokio::time::interval(flush_interval)` 打点，并显式设成 `MissedTickBehavior::Skip`——如果一次刷盘耗时超过间隔，跳过错过的 tick，而不是攒着补刷（补刷会把延迟雪崩成尖峰）。

循环里 `tokio::select!` 两臂：`shutdown.wait_for_shutdown()` 时调 `wal.shutdown().await` 退出；`interval.tick()` 时调 `wal.flush_buffer()`。若返回了 `Some((snapshot_complete, snapshot_info, snapshot_permit))`，它**另起一个 task** 去等快照完成再清理：注释说「since we're using separate executor with unlimited memory, the errors here will never be due to lack of resources. Only OS can OOM kill the whole process」。清理 task 里 `snapshot_complete.await.expect("snapshot failed")` 后先 `assert_eq!(snapshot_info, snapshot_details)` 校验序号一致，再调 `cleanup_snapshot`。

刷缓冲在全仓只有一个实现点：`WalObjectStore::flush_buffer(force_snapshot)`。它先在锁内调 `flush_buffer_into_contents_and_responses`，注释用一张表把四种情形列全：缓冲空 + 强制 → 先补一个 noop 再试快照；缓冲空 + 非强制 → 「should not happen (guarded at call site)」；缓冲非空 + 强制 → 快照；缓冲非空 + 非强制 → 由追踪器决定。表格下面还有一段自省：「snapshot**: These snapshots in theory can still not create snapshot details, because tracker may not have wal periods. But in practice force_snapshot will be called when queryable buffer is full and that means the wal periods should be present」。

`flush_buffer_with_responses` 用 `std::mem::swap` 把填满的 `WalBuffer` 换成一个新的空缓冲（新缓冲的 `wal_file_sequence_number` 已 `next()` 过），这样序列化与 PUT 都在锁外进行。换完再 `add_wal_period` 登记期间（`added_at: Some(self.time_provider.now())`），然后问追踪器要不要快照；要则 `acquire_snapshot_permit` 从信号量取一个许可——**许可即背压**：快照并发数被信号量限死，而这个许可会一路传到 `cleanup_snapshot`，直到 WAL 文件删完才释放。

删除逻辑在 `remove_snapshot_wal_files`。它先 `update_last_and_get_current_state(last_wal_sequence_number)` 拿到 `(oldest, last)`，算 `curr_num_files = last - oldest`；只有当持有文件数超过 `snapshotted_wal_files_to_keep` 时才删，删的量是 `curr_num_files - keep`，从 `oldest` 起算。**已快照但保留若干文件**这个设计让运维在误操作后有回滚余地，也让「刚快照完就崩」不至于丢掉全部可重放数据。删除是逐文件 `wal_path(...)` + 循环，和写入一样对瞬时错误重试。

`WalFileRemover` 是这块的并发闸门：`update_last_and_get_current_state` 与 `update_oldest_wal_num` 都在 `parking_lot::Mutex` 里，保证多快照并发完成时区间计算不会交叉。

## 关键取舍

**源码事实：** `number_of_periods_to_snapshot_after` 返回 `snapshot_size + snapshot_size / 2`（1.5 倍），注释「to ensure that we don't snapshot before we've buffered up enough data to fill a gen1 chunk」；`snapshot` 的三档分支与 3 倍阈值 `wal_periods.len() >= 3 * self.snapshot_size`；`snapshot_in_order_wal_periods` 的水位计算 `t - (t.get() % gen1_duration.as_nanos())` 与 `take_while(|period| period.max_time < t)`；注释「for default config (gen1 duration is 10m / flush interval 1s), it leaves behind 300 wal periods」；`snapshot_all` 的向上对齐 `max_time - max_time % gen1 + gen1`；`unsnapshotted_since` 的「a trickle or idle node may never reach」；`background_wal_flush` 的 `MissedTickBehavior::Skip` 与「Only OS can OOM kill the whole process」；`flush_buffer_into_contents_and_responses` 的四情形表格与 `snapshotted_wal_files_to_keep` 的保留量语义。

**架构推论：**

- **1.5 倍与 3 倍是两个不同问题的答案**：1.5 倍回答「够不够填满一个时间窗」，3 倍回答「有没有被未来时间戳卡住」——注释里「In the case of data coming in for future times, we will be unable to snapshot older data」就是这个兜底的存在理由。
- **留下 300 个期间不落盘**是一种有意的延迟：宁可多占内存与对象存储，也不把热窗切成两个文件，因为「一个时间窗一个文件」是查询剪枝与路径编码共同依赖的假设（见 `ParquetFilePath` 的路径规则）。
- **年龄触发器与数量触发器互补**：数量触发器保证吞吐场景下块大小可控，年龄触发器保证低吞吐场景下内存不无限滞留。
- **信号量许可沿快照生命周期持有**，把「并发度」与「资源回收」绑成一件事，避免了两套计数器走偏。

**而有一处主核明显更强：** 主核 `engine/db/src/storage/pager.c` 与 `heap_compact.c` 的刷盘是**页级、可中断、可原地**的：脏页按 LRU 与检查点水位逐个刷，刷到一半崩了可以从 WAL 的某个 LSN 继续；`db_ckpt.c` 的检查点也不需要「等整批文件写完才敢摘缓冲」。InfluxDB 3 的快照是**整窗原子**的：一个 `SnapshotDetails` 覆盖一个时间区间，区间内所有 chunk 必须全部写成 Parquet 才能删 WAL，中途失败靠「无限重试 + 保留若干已快照文件」兜底而非续跑。换来的是对象存储上的写放大极小：一个时间窗只写一次、只写一个文件，而页级刷盘会产生大量小 IO 与后续 compaction。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_wal/src/snapshot_tracker.rs` | `SnapshotTracker` | 期间队列与两个序号的唯一持有者 |
| `influxdb3_wal/src/snapshot_tracker.rs` | `WalPeriod` | 单个期间的序号、时间跨度、入表墙钟时间 |
| `influxdb3_wal/src/snapshot_tracker.rs` | `snapshot` | 三档分支：全量、强制、按序取安全段 |
| `influxdb3_wal/src/snapshot_tracker.rs` | `snapshot_in_order_wal_periods` | 以「最后一个期间的时间窗下界」为水位切段 |
| `influxdb3_wal/src/snapshot_tracker.rs` | `snapshot_all` | 把所有期间一次性交出，水位向上对齐一个时间窗 |
| `influxdb3_wal/src/snapshot_tracker.rs` | `number_of_periods_to_snapshot_after` | 1.5 倍批大小阈值 |
| `influxdb3_wal/src/object_store.rs` | `flush_buffer_into_contents_and_responses` | 换缓冲、登记期间、问追踪器、取快照许可 |
| `influxdb3_wal/src/object_store.rs` | `acquire_snapshot_permit` | 快照并发度的信号量，许可沿快照生命周期持有 |
| `influxdb3_wal/src/object_store.rs` | `WalFileRemover` | 删除区间的并发闸门 |
| `influxdb3_wal/src/object_store.rs` | `remove_snapshot_wal_files` | 按「保留 N 个」的规则删已快照 WAL |
| `influxdb3_wal/src/lib.rs` | `background_wal_flush` | 定时刷盘循环与快照清理的独立 task |
| `influxdb3_wal/src/lib.rs` | `SnapshotDetails` | 快照指令：序号、时间水位、起止 WAL 序号、是否强制 |
| `influxdb3_wal/src/lib.rs` | `unsnapshotted_since` | 墙钟年龄触发器的上报接口 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 的架构文档](https://docs.influxdata.com/influxdb3/core/reference/internals/)
- [Apache Parquet 文件格式规范](https://parquet.apache.org/docs/file-format/)
- [tokio 的 MissedTickBehavior 文档](https://docs.rs/tokio/latest/tokio/time/enum.MissedTickBehavior.html)
- [InfluxDB 3 Core 的 WAL 配置参考](https://docs.influxdata.com/influxdb3/core/reference/config-options/)

## 与主核 / AI 的关系

主核 `engine/db/` 的检查点与 InfluxDB 3 的快照解决同一个问题——「内存里的东西什么时候变成不可变的盘上资产」——但一个按**页**结算，一个按**时间窗**结算。

**其一，切分维度不同。** 主核沿页号与 LSN 切，`engine/db/src/storage/pager.c` 的脏页队列不关心页属于哪个时间窗；InfluxDB 3 沿 `gen1_duration` 切，一个窗就是一个 Parquet 文件。前者的切分对写入负载不敏感，后者的切分让「查询按时间范围剪枝」变成「按路径前缀过滤」。

**其二，结算是原子的还是渐进的。** `snapshot_in_order_wal_periods` 用「最后一个期间的窗下界」当水位，只交出完全封口的窗——这是**延迟结算**；主核的检查点是**渐进结算**，刷一部分页、推进一部分水位，崩了从水位续。延迟结算的好处是文件数量恒定，坏处是内存占用有下限。

**其三，并发度靠什么限制。** InfluxDB 3 用 `acquire_snapshot_permit` 的信号量，一个许可同时代表「允许并发」和「这块资源还没释放」；主核用 latch 与 buffer pool 的 pin 计数，两者语义接近但主核的粒度细得多，因此能表达「一页正在被读」而 InfluxDB 3 只能表达「一个快照在做」。

**其四，失败后的路。** `background_wal_flush` 的清理 task 直接 `expect("snapshot failed")`，注释把它归因于「Only OS can OOM kill the whole process」；主核的恢复路径 `engine/db/src/wal/recovery.c` 有明确的「回到某个 LSN 再继续」语义。也就是说 InfluxDB 3 把快照失败当作进程级事件，主核把它当作可续跑事件。

对 agent 工程的启示：**一，触发条件要写成分层的**，1.5 倍管「够不够填窗」、3 倍管「被未来时间戳卡住」、年龄管「涓流场景」，三个条件服务的场景不同，混成一个阈值就必然有一个场景被牺牲。**二，有意的延迟要写进注释**，「留下 300 个期间」这种看起来像 bug 的行为，不写理由一定会被后来者「优化」掉。**三，把并发限制与资源生命周期绑在同一对象上**，信号量许可比独立计数器更难出错。**四，定时循环要显式声明错过 tick 的策略**，`MissedTickBehavior::Skip` 这一行决定了系统在过载时是丢样本还是雪崩。**五，失败路径的「不做」也要有依据**，把 `expect` 的合理性写成「只可能是 OS OOM」，等于把这句话变成了可审查的契约。
