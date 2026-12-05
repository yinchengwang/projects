---
project: influxdb
feature: wal-file-framing
title: WAL 单文件帧格式与损坏判定
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_wal/src/serialize.rs
    symbols: [FILE_TYPE_IDENTIFIER, serialize_to_file_bytes, verify_file_type_and_deserialize, is_durable_wal_corruption, Crc32Mismatch]
  - path: influxdb3_wal/src/lib.rs
    symbols: [WalContents, WalOp, WriteBatch, WalFileSequenceNumber, WalConfig]
---
## 一句话职责

把「一批写入操作」编码成一个自校验的不可变对象文件，并在读回时能区分「字节坏了」和「读的老代码不懂新格式」——InfluxDB 3 的 WAL 因此不是追加日志，而是对象存储上一串一次性 PUT 的帧文件。

## 机制是什么

`influxdb3_wal/src/serialize.rs` 的模块注释把与传统 WAL 的差别说得很直白：WAL 先在内存里攒批，然后**一次 PUT** 写进对象存储，所以「this works a little differently than a traditional WAL that appends」。这句注释决定了后面所有格式决策：既然文件不会被原地追加，就不需要段头段尾的链式结构，只需要一个能一次写完、一次读完的自描述帧。

帧结构只有三段：8 字节魔术串 `FILE_TYPE_IDENTIFIER`（字面量 `idb3.001`）、4 字节大端 CRC32、以及 bitcode 序列化出来的 `WalContents` 载荷。写路径 `serialize_to_file_bytes` 先拼魔术串，把 `WalContents` 用 bitcode 编码，再对**载荷**算 CRC32 并写进校验位，最后拼起来返回 `Vec<u8>`。读路径 `verify_file_type_and_deserialize` 反过来：先算最小长度（魔术串 + 4 字节校验），不足则报 `WalFileTooSmall{expected, actual}`；再比对魔术串，不符报 `InvalidWalFile`；然后重算载荷 CRC 与文件里的校验位比对，不符报 `Crc32Mismatch`；全部通过才交给 bitcode 反序列化。

被编码的 `WalContents` 是一份**自足的快照信封**：`persist_timestamp_ms`（这个文件何时被持久化）、`min_timestamp_ns` / `max_timestamp_ns`（内含写操作的时间戳跨度）、`wal_file_number: WalFileSequenceNumber`（单调序号，同时用于路径与去重）、`ops: Vec<WalOp>`（操作列表），以及 `snapshot: Option<SnapshotDetails>`——后者是「读完这个文件之后请触发快照」的指令，第 4 章的快照调度页会展开。`is_empty` 的定义是「没有 ops 且没有 snapshot」，所以一个只带快照指令的文件不算空。

`WalOp` 只有两档：`Write(WriteBatch)` 与 `Noop(NoopDetails)`。`Noop` 的存在理由是空缓冲也要能刷出一个「期间」，让追踪器有东西可以标记；它的 `Ord` 实现特意写成对所有组合都返回 `Ordering::Equal`，注释说「all noops should stay where they are no need to reorder them」。`WriteBatch` 则是真正承载数据的单元：`catalog_sequence`（这批写入基于哪个目录序列号）、`database_id` / `database_name`、`table_chunks: SerdeVecMap<TableId, TableChunks>` 以及 `min_time_ns` / `max_time_ns`。

`WalConfig` 把五个旋钮摊开：`gen1_duration`（列式文件的输出时间窗，`TryFrom<Duration>` 只接受 60 / 300 / 600 秒，默认 600）、`max_write_buffer_size`（默认 100_000 条）、`flush_interval`（默认 1 秒）、`snapshot_size`（默认 600 个 WAL 文件）、`wal_replay_fail_on_error`（默认 false）。`test_config` 把同一组值压成 5 分钟窗 / 1000 条 / 10 毫秒 / 100 个 / false，测试里跑得快。

「损坏」在这里是**分类概念**而非布尔量。`is_durable_wal_corruption` 只把 `WalFileTooSmall`、`InvalidWalFile`、`Crc32Mismatch` 三种算持久损坏，理由写在注释里：这三种意味着字节本身错了，对同一个对象重试永远不会成功。`Bitcode(...)` 被**刻意排除**——因为 CRC 校验发生在 bitcode 解码之前，一个 bitcode 错误意味着「字节 CRC 一致但读不懂」，通常是写入端与读取端的版本或 schema 漂移，升级读取端即可恢复，不该跳过文件。`Io(...)` 与 `TryFromSlice(...)` 被归为传输层错误。这个三分法直接决定 replay 时的容错策略：持久损坏按 `wal_replay_fail_on_error` 决定是跳过还是中止，版本漂移则应该升级工具而不是丢数据。

## 怎么实现的

写侧的入口在 `influxdb3_wal/src/object_store.rs` 的 `flush_buffer`。它先取 `flush_buffer` 锁，若缓冲为空且非强制快照就直接返回 `None`；否则调 `flush_buffer_into_contents_and_responses` 拿到 `WalContents`、一批等待响应的 oneshot 通道、以及可选的快照许可。随后用 `wal_path(&self.node_identifier_prefix, wal_contents.wal_file_number)` 算路径，序列化成字节，再 `put_opts` 到对象存储。

`wal_path` 的格式是 `{node_identifier_prefix}/wal/{:011}.wal`——11 位左补零，保证对象存储按字典序列举时顺序与序号一致。反解那边实现了 `TryFrom<&Path> for WalFileSequenceNumber`，要求路径恰好三段（prefix / `wal` / 文件名），否则报 `InvalidWalFilePath`；这个「路径即索引」的约束让恢复时不需要读任何文件内容就能重建序号序列。

PUT 用的是 `SelfVerifyingCreate::with_nonce(nonce.clone())`，`nonce` 在重试循环**之外**生成一次，注释解释「every attempt at this file carries the same one」——这样重试同一个文件时对象存储能认出是同一个写入者而非另一次创建。循环是「永远重试」的，唯一的例外是 `object_store::Error::AlreadyExists`：注释说这最可能是另一个用同样 `--node-id` 的进程，此时应当停下来让对方接替，或让运维去修正对象存储状态，而不是硬覆盖。

读侧在 `replay`。它用 `load_existing_wal_file_paths` 列举前缀下的 `*.wal`，按文件名反解出的序号排序，然后**按批**处理（日志里 `batch_len` 与 `time_taken` 一起打点），每个文件走 `verify_file_type_and_deserialize`。反序列化成功后，`replay_wal_period` 做两件事：把 `wal_buffer.wal_file_sequence_number` 推进到该文件序号的下一个，并把该文件登记成一个 `WalPeriod`。注意注释：「Replayed periods age from the replay, not from their original write」——重放出来的期间，年龄从**重放时刻**算起，否则一次长达数小时的重放会立刻触发陈旧数据强制快照。

`WriteBatch` 的 `catalog_sequence` 字段是这条流水线的跨模块咬合点：目录事务提交先落盘，写入批次记下当时提交到哪个序列号，恢复时据此判断「这批数据对应的 schema 是否已经在目录里」。这也是为什么 `WalFileNotifier` 既要把数据塞进内存缓冲，又要通知缓存提供者——三方看到的都是同一个 `Arc<WalContents>`。

## 关键取舍

**源码事实：** 模块注释「WAL is buffered in memory before writing it in a single PUT operation to object store, this works a little differently than a traditional WAL that appends」；`FILE_TYPE_IDENTIFIER` 是 `b"idb3.001"`；`verify_file_type_and_deserialize` 的四步校验顺序（长度 → 魔术串 → CRC32 → bitcode）；`is_durable_wal_corruption` 的注释明确把 `Bitcode` 排除在「持久损坏」之外，理由是「CRC validation runs before bitcode decoding」；`WalOp::Ord` 的「all noops should stay where they are」；`WalConfig::default` 的 100_000 / 1 秒 / 600 / `false`；`Gen1Duration::try_from` 只放行 60、300、600 秒；`wal_path` 的 `{:011}` 补零与 `TryFrom<&Path>` 的三段约束；`flush_buffer` 里 `SelfVerifyingCreate::with_nonce` 的「where every attempt at this file carries the same one」；`replay_wal_period` 的「Replayed periods age from the replay, not from their original write」。

**架构推论：**

- **「一次 PUT」把 WAL 变成不可变对象**，于是不需要段尾链、不需要追加锁，但代价是单个文件大小必须可控——所以才要 `max_write_buffer_size` 与 `flush_interval` 双闸门。
- **校验分层**（长度 → 魔术 → CRC → 解码）让每一层错误都能映射到不同处置：丢文件、报警、还是提示升级。
- **路径即索引**把序号从文件内容里挪到文件名上，恢复时零解析即可排序，代价是命名规则一旦定下就不能改。
- **`Noop` 是给调度器的燃料**，不是给存储的数据；用一档空操作换「空缓冲也能推进期间」，比在追踪器里加特例干净。

**而有一处主核明显更强：** 主核 `engine/db/src/wal/wal.c` 与 `wal_group.c` 走的是**追加式段文件 + group commit + 显式 `wal_hdr` 帧头**路线，WAL 与页、事务、锁管理器在同一进程内协同：写入先拿 latch、把脏页挂在 buffer pool、再按 LSN 顺序 append，恢复时用 `wal_hdr` 做逐帧校验并能精确回放到某一 LSN。InfluxDB 3 的 WAL 是**对象存储上的整文件**：没有段内偏移、没有原地修补、没有 LSN 级回放粒度，一个文件坏了只能整体跳过或中止；它换来的是「WAL 可以和 Parquet 放在同一个 bucket、同一套生命周期策略下」，而主核的 WAL 必须与数据文件同机同盘。两者在同一问题上做了相反选择：主核用帧内粒度换可恢复性，InfluxDB 3 用文件粒度换部署简单性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_wal/src/serialize.rs` | `FILE_TYPE_IDENTIFIER` | 8 字节魔术串 `idb3.001`，标识文件类型与格式代际 |
| `influxdb3_wal/src/serialize.rs` | `serialize_to_file_bytes` | 拼「魔术串 + CRC32 + bitcode 载荷」三段的写侧入口 |
| `influxdb3_wal/src/serialize.rs` | `verify_file_type_and_deserialize` | 长度 / 魔术串 / CRC / 解码四步校验的读侧入口 |
| `influxdb3_wal/src/serialize.rs` | `is_durable_wal_corruption` | 把「持久损坏」限定为截断、错魔术串、CRC 不符三例 |
| `influxdb3_wal/src/lib.rs` | `WalContents` | 一个 WAL 文件承载的信封：序号、时间跨度、操作列表、可选快照指令 |
| `influxdb3_wal/src/lib.rs` | `WalOp` | 只有 `Write(WriteBatch)` 与 `Noop(NoopDetails)` 两档 |
| `influxdb3_wal/src/lib.rs` | `WriteBatch` | 一批写入：目录序列号、库 id、表到 chunk 的映射、时间跨度 |
| `influxdb3_wal/src/lib.rs` | `WalConfig` | 时间窗、缓冲条数、刷盘间隔、快照批量、重放容错五个旋钮 |
| `influxdb3_wal/src/object_store.rs` | `wal_path` | `{prefix}/wal/{:011}.wal` 的路径编码 |
| `influxdb3_wal/src/object_store.rs` | `flush_buffer` | 序列化后一次 PUT，带 nonce 的无限重试与撞名即停 |
| `influxdb3_wal/src/object_store.rs` | `replay_wal_period` | 重放时推进序号、登记期间，年龄从重放时刻起算 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 3 Core 的写入与持久化文档](https://docs.influxdata.com/influxdb3/core/write-data/)
- [bitcode：Rust 的紧凑二进制序列化库](https://github.com/SoftbearStudios/bitcode)
- [object_store：Apache Arrow 的对象存储抽象](https://docs.rs/object_store/latest/object_store/)
- [InfluxDB 3 Core 的 WAL 与快照概念页](https://docs.influxdata.com/influxdb3/core/reference/internals/)

## 与主核 / AI 的关系

主核 `engine/db/`（从零手写的多模态内核）与 InfluxDB 3 都把 WAL 当代价最小的持久化保证，但对「一个 WAL 单元有多大」的回答完全相反：主核是**帧**，InfluxDB 3 是**文件**。

**其一，帧内偏移 vs 整文件 PUT。** 主核 `engine/db/src/wal/wal_hdr.h` 定义帧头，`wal.c` 按 LSN 顺序 append，恢复可以停在任意帧边界；InfluxDB 3 的 WAL 文件天然是原子单元，坏一个只能整文件处置。工程含义：需要「精确回放到某个事务」时，帧级必须存在；只需要「恢复到某个批次」时，文件级更省事。

**其二，CRC 的作用域。** 主核的 `crc.c` 给帧算校验，校验失败即认为该帧不可信；InfluxDB 3 给**载荷**算校验并把魔术串排除在外，于是「魔术串错」与「载荷坏」成为两类可区分错误。这个区分让 `is_durable_wal_corruption` 有依据，也让版本漂移不会被误判成数据烂了。

**其三，重试的边界。** InfluxDB 3 的 `flush_buffer` 是无限重试，但对 `AlreadyExists` 立即停下——把「另一个进程占了同一个 node-id」当作需要人工介入的事实。主核的 `wal_group.c` 用组提交把重试摊薄到批量层面，惩罚的是延迟而不是正确性。

**其四，调度信号的存在形式。** InfluxDB 3 把「该快照了」写进 `WalContents.snapshot` 字段，让指令与数据**同帧持久化**；主核把 checkpoint 触发留在 `db_ckpt.c` 的进程内状态里。前者在崩溃后仍能重放这个指令，后者重启即失效。

对 agent 工程的启示：**一，持久化单元的大小是一种产品决策**，不是实现细节——它同时决定了恢复粒度、错误处理粒度和运维难度。**二，错误分类要写进代码而不是文档**，`is_durable_wal_corruption` 这种把三类错误列成 `matches!` 的写法，让容错策略可以被测试而不只是被讨论。**三，给「跨系统的槽位」生成一次性的标识**，`SelfVerifyingCreate::with_nonce` 在重试循环外生成 nonce 的做法，是分布式幂等的最小实现。**四，把指令和数据装进同一个信封**，比在两个通道上分别投递更容易在崩溃后保持一致。**五，注释里要写「为什么不是另一种做法」**，`Bitcode` 那一段排除理由如果不写，半年后就会有人把它加进损坏列表。
