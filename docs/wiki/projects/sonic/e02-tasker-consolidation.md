---
project: sonic
feature: tasker-consolidation
title: tasker 定时整理与 FST 合流重建
page_type: feature
schema_version: 1
refs:
  - path: core/src/store/fst/pool.rs
    symbols: [FstStorePool, consolidate, consolidate_item, FstStoreId, ConsolidateStats, count_collection_buckets, janitor, close]
  - path: core/src/store/generic.rs
    symbols: [StoreGeneric, StoreGenericPool, StoreGenericPoolExt, proceed_janitor, proceed_acquire_open]
  - path: server/src/tasker/runtime.rs
    symbols: [Tasker, tick, TASKER_TICK_INTERVAL, TaskerBuilder]
  - path: core/src/store/fst/mod.rs
    symbols: [push_word, pop_word, should_consolidate, FstStorePending]
  - path: core/src/store/fst/util.rs
    symbols: [check_over_limits]
  - path: core/src/executor/mod.rs
    symbols: [DynamicConfig, DynamicConfigStore]
---
## 一句话职责

`Tasker` 每 `TASKER_TICK_INTERVAL = 10` 秒跑一次 `tick`，做三件事——按不活跃时长关闭池里缓存的存储、把 KV 的 memtable flush 到盘、把 FST 的 pending 词集合整图重写成新文件；FST 的不可变性决定了第三件事必须是「重建」而不是「插入」。

## 机制是什么

FST 一旦构建完成就不可修改。因此写入侧不能直接把词塞进图里，只能：

1. `push_word` 把词放进 `FstStorePending.push: RwLock<HashSet<Vec<u8>>>`，同时把该词从 `pending.pop` 里摘掉（「推翻之前的未合并删除」）；
2. `pop_word` 反过来：从 `pending.push` 摘掉，放进 `pending.pop`；
3. 两者末尾都调 `should_consolidate()`：把该桶登记进池级 `graph_consolidate` 集合，并把 `last_consolidated` 时间戳**重置为当前时刻**——注释说明这是为了让下次合并「精确地」落在 `consolidate_after` 之后（默认 180 秒）。

`should_consolidate` 里还有一层去重：先读 `graph_consolidate` 判断该桶是否已被登记，已登记就直接返回（日志 `Graph consolidation already scheduled on pool`）。这意味着一次写的成本被拆成两段——首次写要拿登记表的写锁插入，后续写只需要一次读锁检查加一次戳更新。**pending 集合与登记表都是内存态**，进程重启即清空，这一点是理解整套机制风险的前提。

`tick` 的三段各自带过滤闭包：

- **janitor**：`kv_pool.janitor(filter)` / `fst_pool.janitor(filter)`，按 `ref_last_used` 的不活跃时长与 `consider_inactive_after_secs()`（默认 KV 1800 秒、FST 300 秒）淘汰池项。过滤闭包由 `DynamicConfig::sonic.disable_janitor_tasks` 决定是否跳过某集合。
- **KV flush**：`kv_pool.flush(false, filter)`，对 `last_flushed` 超过 `flush_after`（默认 900 秒）的库调 `rocksdb::FlushOptions::set_wait(true)` 再 `flush_opt`。
- **FST consolidate**：`fst_pool.consolidate(false, filter)`，这是最重的一段。

`DynamicConfig` 是这套过滤的运行期开关面：`DynamicConfigSonic` 三个布尔（`disable_janitor_tasks` / `disable_fst_consolidate_task` / `disable_kv_flush_task`）加 `DynamicConfigRocksDb` 三个可选项（`disable_auto_compactions` / `unordered_write` / `memtable`）。`CONFIG` 命令（`experimental-api` feature）能按集合改这些值，`Executor::set_dynamic_conf` 会**关闭并用新选项重开**该集合的 KV 连接。

## 怎么实现的

`FstStorePool::consolidate` 是三阶段加锁的范本：

**阶段一：列清单。** 拿 `graph_rebuild_lock`（防两个 consolidate 并发），空登记表直接返回；然后拿 `graph_access_lock` 的**写锁**（注释：「阻止任何上下文 acquire store」），遍历 `graph_consolidate` 过滤出「已超过 `consolidate_after` 或 force」的键，读 `last_consolidated.elapsed()` 时对时钟回拨做了 `unwrap_or_else(Duration::ZERO)` 兜底（注释解释虚拟化环境下时钟非单调，不能让 `unwrap()` panic 污染 mutex）。

**阶段二：清登记。** 再次拿写锁，把待合并的键从 `graph_consolidate` 里移除。

**阶段三：逐个合并。** 对每个键单独拿一次 `graph_access_lock` 写锁，调 `consolidate_item`，按返回值决定是否从 `graph_pool` 里移除旧 store，**drop 锁后再 `thread::yield_now()`**。注释解释 yield 的必要性：「一次合并不能阻塞所有其他线程直到它完成」。

`consolidate_item` 是整图重写的核心，步骤严格有序：

1. 同时拿 `pending.push` 与 `pending.pop` 的写锁；**两者都空就直接返回 `false`**（注释：「可能 push 后又 pop，净变化为零」）；
2. `self.open(store.target)` 重新打开旧 FST（若无文件则用空集）；
3. 创建 `.fst.tmp` 文件与 `fst::SetBuilder`，先 `fs::remove_file(&bucket_tmp_path).ok()` 清掉可能的残留临时文件；
4. 把 `pending.push` 收集成 `Vec` 再**排序**（FST 要求有序插入），转成 `VecDeque`；
5. 遍历旧图的流，双指针归并：旧词来之前先把所有「字典序更小」的新词插进去；对每个旧词，若在 `pending.pop` 里就跳过并计数 `count_popped`，否则插入并计数 `count_moved`；
6. 旧图走完后，把 `ordered_push` 剩下的全部插入，计数 `count_pushed`；
7. 每步插入前都 `check_over_limits(tmp_fst_builder.bytes_written(), count_pushed + count_moved, &config.graph)`，超限就 `break 'old` 或 `break`（并 `warn!`）；
8. `tmp_fst_builder.finish()` 成功后 `fs::rename(tmp, final)` —— rename 是原子的，因此旧图被整体替换；
9. 无论成败，最后清空两个 pending 集合。

`check_over_limits` 的两条上限：`max_size * 1024` 字节（默认 2048 KB）与 `max_words`（默认 250000）。

`StoreGenericPool` / `StoreGenericPoolExt` 是两个泛型 trait，把「池」的共性抽出来：`proceed_janitor` 遍历池、按 `ref_last_used` 淘汰、用 `RwLockWriteGuard::downgrade` 把写锁降回读锁；`proceed_acquire_open` 负责「构建后插入池」。KV 与 FST 各自实现 `StoreGenericPool`，共用这套默认方法。

## 关键取舍

**源码事实：** `TASKER_TICK_INTERVAL = 10` 秒；`should_consolidate` 把 `last_consolidated` 重置为 `SystemTime::now()` 以「de-bounce 到固定可预期的未来 tick」；`consolidate_item` 在 pending 双空时直接跳过；合并完成后走 `fs::rename` 原子替换；三个跳过条件（pending 为空 / 超限 / finish 失败）都有各自的日志；`yield_now` 与「时钟非单调」的兜底都带注释。

**架构推论：** 「不可变图 + pending 集合 + 定时整图重写」是**用写放大换读零锁**：读路径永远只读一个已完成的 FST 文件（内存映射、无锁），代价是每次改动都要重写整图。对词表规模大而变更稀疏的场景（搜索索引的典型形态）这是划算的；对变更密集的场景则会是纯浪费。

**架构推论：** `should_consolidate` 把时间戳重置为「现在」而不是「保留上次合并时间」，等于把「从这次改动起再等 `consolidate_after`」写成策略——持续写入的桶会**一直推迟合并**。这避免了合并风暴，但也意味着高频写入的桶会长时间只有内存态的词表，一旦进程崩溃，这些词在 FST 里就丢了（KV 里的 posting 还在）。

**架构推论：** 三个阶段分开加锁、逐个 yield，是**用可中断性换吞吐**：合并期间其他线程只在单个 store 的窗口内被阻塞，而不是整段被冻结。代价是合并进度不可预测，也没有「合并到第几个了」的可观测点（只有开始与结束的日志）。

**而有一处主核明显更强：** 主核 `engine/db/` 的索引更新走「不可变段 + 段合并」：新数据写成新段、老段不动，合并时按显式四步时序（标 MERGING → 写新段 → 标 DEAD → 回收页）推进，每一步都是可观察、可中断、可恢复的状态机；Sonic 的 `consolidate_item` 只是一段线性代码，**中间态（tmp 文件已写但未 rename）没有状态标记**，进程崩在中间只能靠下次启动时 `fs::remove_file(&bucket_tmp_path).ok()` 清残留，且 pending 集合的内容（内存态）已经丢失。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/tasker/runtime.rs` | `Tasker` / `tick` | 10 秒周期，三段整理动作 |
| `server/src/tasker/runtime.rs` | `TASKER_TICK_INTERVAL` | tick 间隔常量（10 秒） |
| `core/src/store/fst/pool.rs` | `FstStorePool` | 池、三个互斥锁、合并登记表 |
| `core/src/store/fst/pool.rs` | `consolidate` | 三阶段加锁 + 逐个合并 + yield |
| `core/src/store/fst/pool.rs` | `consolidate_item` | 双指针归并旧图与 pending，rename 原子替换 |
| `core/src/store/fst/pool.rs` | `ConsolidateStats` | moved / pushed / popped 三个计数 |
| `core/src/store/fst/pool.rs` | `janitor` / `close` | 按不活跃淘汰与显式关闭 |
| `core/src/store/fst/pool.rs` | `count_collection_buckets` | 数目录里 `.fst` 文件得出桶数 |
| `core/src/store/fst/mod.rs` | `push_word` / `pop_word` | 只改内存 pending，不碰图 |
| `core/src/store/fst/mod.rs` | `should_consolidate` | 登记待合并并重置时间戳 |
| `core/src/store/fst/mod.rs` | `FstStorePending` | push / pop 两个 `HashSet<Vec<u8>>` |
| `core/src/store/fst/util.rs` | `check_over_limits` | 字节上限与词数上限两条闸 |
| `core/src/store/generic.rs` | `StoreGenericPool` / `StoreGenericPoolExt` | 池的共性默认实现 |
| `core/src/executor/mod.rs` | `DynamicConfig` / `DynamicConfigStore` | 运行期开关面（可关掉三类任务） |

## 参考

- [fst crate：构建与流式合并](https://docs.rs/fst/latest/fst/)
- [Lucene 不可变段与合并策略](https://blog.mikemccandless.com/2011/02/visualizing-lucenes-segment-merges.html)
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)

## 与主核 / AI 的关系

主核（`engine/db/`）的段合并是显式状态机，Sonic 的 FST 合流是一段线性代码加原子 rename——两者都靠「不可变 + 写新替旧」，但可观测性差一档。

**「三阶段加锁」对应主核的合并四步时序。** 主核把「标 MERGING → 写新段 → 标 DEAD → 回收页」写成显式步骤，每步可观察、可中断、可恢复；Sonic 的 `consolidate_item` 中间态（tmp 已写、rename 未做）**没有任何标记**，崩在中间只能靠启动时清理残留文件，且内存态 pending 已丢。

**「de-bounce 重置时间戳」对应主核的合并触发条件。** 主核按段数与体积触发合并，是高水位驱动；Sonic 每次写入都把 `last_consolidated` 拨回现在，等于「从最后一次改动起再等 180 秒」，持续写入的桶会无限推迟合并。一个是**累积到阈值就做**，一个是**静下来才做**，后者在高频写入下会让词表长期只在内存里。

**「pending 是内存态」对应主核的 WAL 保护。** 主核的待合并数据在磁盘上（新段已落盘），崩溃只需重放 WAL；Sonic 的 pending 集合、`graph_consolidate` 登记表全在内存，崩溃即丢——**KV 里的 posting 存在但 FST 里没有对应词**，检索侧的前缀与纠错会静默缺失。

**「DynamicConfig 可关任务」对应主核的分层门禁。** 主核用 `check_deps.sh` 保证依赖方向是机器可验证的；Sonic 把「关掉 janitor / 关掉 consolidate / 关掉 flush」开放成运行期开关（还能改 RocksDB 的 memtable 类型并重开连接），灵活性换来了**性能特征随运行期配置漂移**的风险。

对 agent 工程最直接的五条启示：其一，**不可变结构的更新要设计成可恢复的状态机**，tmp 文件落盘与 rename 之间必须有标记，否则崩溃窗口内的数据既不可读也不可诊断；其二，**内存态待处理队列要在启动时能被发现**，没有持久化的 pending 就等于接受静默丢词；其三，**合并触发条件要想清楚是「累了就做」还是「静下来就做」**，前者适合高写入，后者适合低频但要求低延迟；其四，**长任务要 yield**，Sonic 的 `thread::yield_now()` 与逐项加锁是可抄的做法；其五，**运行期开关要有代价说明**，`disable_fst_consolidate_task = true` 意味着「词表永不落盘」，这条后果必须写在配置旁边。
