---
project: qdrant
feature: wal
title: 分片预写日志与分段格式
page_type: feature
schema_version: 2
refs:
  - path: lib/wal/src/lib.rs
    symbols: [Wal, WalOptions]
  - path: lib/wal/src/segment.rs
    symbols: [SEGMENT_MAGIC, CRC_LEN]
  - path: lib/shard/src/wal.rs
    symbols: [SerdeWal, INCREASED_RETENTION_FACTOR]
---

<figure class="wiki-viz" data-viz="qdrant-d02-wal" data-kind="flow-chart" data-title="Qdrant 分片预写日志与分段格式：8 字节头、CRC32C 与预创建段队列"></figure>

## 一句话职责

用固定容量分段 + CRC32C + 8 字节对齐的追加日志，给每个 shard 提供可重放、可裁剪、崩溃安全的更新记录。

## 机制是什么

`lib/wal/` 是通用 WAL crate，`lib/shard/src/wal.rs`（606 行）在它上面加一层类型化包装。

**底层 `Wal`**（`lib.rs`，1297 行）由三部分组成：`open_segment: OpenSegment`（当前追加段）、`closed_segments: Vec<ClosedSegment>`（已关闭段）、`creator: SegmentCreatorV2`（预创建后续段）。`WalOptions` 三个参数：`segment_capacity`（默认 32 MiB）、`segment_queue_len`（预创建段数，让 append 不用等新段创建）、`retain_closed`（保留多少已关闭段，默认 1）。

**段文件格式**（`segment.rs`，1023 行）在 docstring 里以表格写明：

- 段头 8 字节：3 字节 magic `"wal"` + 1 字节版本 `u8` + 4 字节随机 CRC seed。docstring 解释 seed 的作用「if a segment file is reused for a new segment, the old entries will be ignored (since the CRC will not match)」；
- 条目：8 字节长度（u64）+ data + 0~7 字节填充（对齐到 8 字节）+ 4 字节 CRC（CRC32-C）。`HEADER_LEN = 8`、`CRC_LEN = 4`。

**`SerdeWal<R>`**（`shard/wal.rs`）在 `Wal` 上加 CBOR 序列化：每条记录先 `serde_cbor::to_vec`，再作为字节追加。`first_index` 记录逻辑起点，从 `first-index` 文件读取，值钳制在 `[wal.first_index(), wal.last_index()]`。常量 `INCREASED_RETENTION_FACTOR = 10` 用于「extend recoverable history and allow WAL shard transfers」——转移时把保留期放大 10 倍。

### 为什么段要固定容量

段满了换新的 —— 读取与回收以段为单位。

### 为什么恢复校验在打开时

打开时就知道有没有缺口 —— 比等到重放时再失败早。

### 为什么用 mmap

段文件映射进内存 —— 写入不经过多次拷贝。

### 为什么需要队列

段创建有延迟 —— 预创建队列把它提前。

### 为什么用随机 seed

避免文件复用时旧条目校验通过 —— 每个段不同种子。

### 为什么恢复要在打开时

打开时发现缺口比重放时发现好 —— 早失败。

### 为什么用 u64 长度

能表达任意大小 —— 不设人为上限。

## 怎么实现的

**`Wal::with_options` 的恢复校验**是全页最严谨的部分：读目录里的段文件，把 closed segments 按 `start_index` 排序后逐段检查——若 `start_index < next_start_index` 报「overlapping segments」，若 `>` 报「missing segment(s) containing wal entries X to Y」，相等才累加 `segment.len()`。这保证重启后日志是**无缝且不重叠**的。

**open segments 的处理**针对一个具体故障模式：段关闭时 rename 但目录未 sync，重启后可能同时存在两个已写入的 open 段。代码把较早的那个 close 掉并把它当作 closed segment 加入列表，注释明确「This may happen because when a segment is closed it is renamed, but the directory is not sync'd, so the operation is not guaranteed to be durable」。

**平台锁差异**：非 Windows 直接 `File::open(dir)` 锁目录；Windows 用临时 `.wal` 代理文件（注释：目录不能像文件一样打开/加锁）。统一改用 `fs4::FileExt::try_lock`（直接 `flock(LOCK_EX | LOCK_NB)`）而非 `dir.try_lock()`，因为后者在 Android 等平台返回 `Unsupported`。

**`retire_open_segment`** 用 `creator.next()` 预取新段，`mem::swap` 交换当前段；若上一个 flush 线程还在跑，先 `join`，再对新 retired 段启动 `flush_async()`——把 flush 与写入流水线化。`pop_if` 删除空的 closed 段，避免无意义保留。

**`Segment::create` 的安全写法**：先写 `tmp-{name}` 临时文件，写入 magic/version/seed 并 `mmap.flush()` 后再 rename 到位；注释引用 `man 2 close` 说明 close 不保证数据落盘，所以手动 flush 头。容量向下对齐到 8 字节（`capacity & !7`），小于 `HEADER_LEN` 直接报错。

### 为什么 Windows 特殊处理

Windows 不能对目录加锁 —— 只能用一个代理文件。

### 为什么保留段可以裁剪

日志可裁剪 —— 保留多少由 retain_closed 与 INCREASED_RETENTION_FACTOR 定。

### 为什么换锁库

fs4 支持多平台 —— dir.try_lock 在 Android 不支持。

### 为什么 3 字节 magic

 wal 三个字符 —— 与版本、seed 构成 8 字节头。

## 关键取舍

**源码事实：** `lib/wal/src/segment.rs`（1023 行）的段头是 8 字节（3 字节 magic `b"wal"` + `u8` 版本 + `u32` 随机 CRC seed），条目头 `HEADER_LEN = 8`、CRC `CRC_LEN = 4`，注释解释「old entries will be ignored (since the CRC will not match)」。`lib/wal/src/lib.rs`（1297 行）的 `WalOptions::default()` 用 32 MiB 段容量、`retain_closed = 1`；`with_options` 对 closed segments 做「overlapping / missing」双重校验。`lib/shard/src/wal.rs`（606 行）的 `INCREASED_RETENTION_FACTOR = 10` 注释是「extend recoverable history and allow WAL shard transfers」。

**架构推论：** 「段格式极简 + CRC + 对齐」是**把恢复逻辑做成可证明的**：固定长度头、随机 seed、CRC 让部分写入与文件复用都能被检测。

**架构推论：** 「预创建段队列」把**段创建延迟从写入关键路径移除**：append 永不等待文件创建，代价是启动时多占磁盘。

**架构推论：** 「closed segments 连续且不重叠校验」把**日志当成一个连续序号空间**：任何缺口在打开时就失败，而不是等到重放时才发现。

**架构推论：** 「转移时 10 倍保留」是**为慢速副本留重放窗口**：shard transfer 期间目标是异步追赶的，WAL 必须保得比平时久。

**而有一处主核明显更强：「WAL 的持久化状态要能查询」。** PG 有 `pg_stat_replication.flush_lsn` / `replay_lsn`、`pg_current_wal_lsn()`，能实时看到写入/刷盘/回放水位；qdrant 的 `first_index` / `max_persisted` 是内部字段，没有对等的 SQL 视图——**「日志到哪了、谁确认了」在主核里可查，在 qdrant 里靠日志与内部状态。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/wal/src/lib.rs` | `Wal` / `WalOptions` | 分段 WAL 主体（1297 行） |
| `lib/wal/src/lib.rs` | `OpenSegment` / `ClosedSegment` | 打开/关闭段状态 |
| `lib/wal/src/segment.rs` | `SEGMENT_MAGIC` / `CRC_LEN` | 段头 magic 与 CRC |
| `lib/shard/src/wal.rs` | `SerdeWal` | CBOR 类型化包装（606 行） |
| `lib/shard/src/wal.rs` | `INCREASED_RETENTION_FACTOR` | 转移期 10 倍保留 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-internals.html)
- [CRC32-C 说明（Wikipedia）](https://en.wikipedia.org/wiki/Cyclic_redundancy_check)

## 与主核 / AI 的关系

WAL 对应主核的**预写日志与复制流**。

**分段追加 + CRC** 对应 PG 的 WAL segment（16 MiB 默认）与 page checksum：都是**把持久化单位切段并自带完整性校验**。

**`first_index` / ack 水位**对应 PG 的 `pg_stat_replication.write_lsn` / `flush_lsn` / `replay_lsn`——**日志的消费水位要可追踪**。qdrant 内部有，但无对外查询接口。

**`retain_closed` 与 `INCREASED_RETENTION_FACTOR`** 对应 PG 的 `wal_keep_size` 与 replication slot：为慢消费者保留历史，避免过早回收。

**`close` 不保证落盘而手动 flush** 对应 PG 的 `wal_level` 与 `synchronous_commit`：持久化语义必须显式，不能假设 API 名字的语义。

**「水位不可观测」的差距**对应 PG 的 `pg_current_wal_lsn()` / `pg_locks`——**主核把内部状态暴露成可查询视图，qdrant 没有。**

对 agent 工程最直接的价值有五条。其一，**「日志分段 + CRC」**——agent 的事件日志要有完整性校验与可管理的文件大小。其二，**「启动时校验连续性」**——agent 的持久化队列要在加载时发现缺口，别运行时崩。其三，**「预创建降低尾延迟」**——agent 的高频写入要预先分配资源。其四，**「为慢消费者延长保留」**——agent 的异步任务日志要有可配置保留窗口。其五，**「水位要可查询」**——agent 的日志消费进度要暴露成状态接口。

## 先讲个场景

### 场景一：分段，不是一个大文件

日志按固定容量切成段，每段 8 字节头、条目按 8 字节对齐加 CRC32C —— 段满就换新的。

### 场景二：查有没有缺口

重启后把 closed 段按 start_index 排好逐段校验 —— 重叠报 overlapping segments，缺口报 missing segment(s)。

### 场景三：预创建下一段

SegmentCreatorV2 预创建后续段：append 永不等待文件创建 —— 代价是启动时多占磁盘。

### 场景四：rename 与目录 sync

段关闭时 rename 但目录没 sync 可能留下两个 open 段 —— 较早的那个被 close 并加入 closed 列表。

### 场景五：CBOR 序列化

SerdeWal 在 Wal 上加 CBOR：每条记录先 serde_cbor::to_vec 再作为字节追加 —— 泛型上盖一层类型化。

### 场景六：转移时放大保留

shard transfer 期间目标是异步追赶的 —— WAL 必须保得比平时久，所以放大十倍。

### 场景七：首次打开读 first-index

first_index 从 first-index 文件读，再钳到当前的首尾 —— 逻辑起点不能越界。

### 场景八：closed 段排序

closed 段按 start_index 排序后再逐段检查 —— 有序才谈得上无缝。

### 场景九：头也是 8 字节对齐

段头正好 8 字节 —— 与条目对齐一致。

## 数据结构长什么样

### Wal 的三部分

open_segment: OpenSegment（当前追加段）、closed_segments: Vec<ClosedSegment>（已关闭段）、creator: SegmentCreatorV2（预创建后续段）。

### WalOptions

segment_capacity（默认 32 MiB）、segment_queue_len（预创建段数）、retain_closed（保留多少已关闭段，默认 1）。

### 段文件格式

段头 8 字节：3 字节 magic wal 加 1 字节版本 u8 加 4 字节随机 CRC seed；条目：8 字节长度（u64）加 data 加 0 到 7 字节填充加 4 字节 CRC（CRC32-C）。

### 常量

HEADER_LEN = 8、CRC_LEN = 4、SEGMENT_MAGIC = b"wal" —— 与容量对齐常量一起定义格式。

### SerdeWal<R>

在 Wal 上加 CBOR 序列化：每条记录先 serde_cbor::to_vec 再作为字节追加 —— 泛型 R 是记录类型。

### first_index 的来源与钳制

从 first-index 文件读，值钳制到 [wal.first_index(), wal.last_index()]。

### OpenSegment 与 ClosedSegment

当前追加段与已关闭段的两个类型 —— 前者可写、后者只读。

### SegmentCreatorV2

预创建后续段的组件 —— next() 取新段。

### 一条记录的格式

8 字节长度（u64）加 data 加填充加 CRC —— 头是变长数据的长度前缀。

### 版本字节

段头的 1 字节版本号 —— 格式升级时用来分辨。

### 随机 seed 的位置

段头最后 4 字节 —— CRC 的随机种子，每个段不同。

### 容量对齐

segment_capacity 向下对齐到 8 字节 —— 条目边界随时对齐。

### Wal 的 open 与 closed 两个列表

open 只有一个可写段；closed 是 Vec —— 多段。

### 条目的三段结构

长度头、data、填充与 CRC —— 读的时候按长度头定位。

### 长度是 u64

8 字节长度 —— 足以表达任意大小的记录。

### CRC 的位置

条目末尾 4 字节 —— 校验整个条目。

### segment_queue_len

预创建段数 —— 队列越长 append 越不吃延迟，但也多占磁盘。

### 为什么长度是 8 字节

u64 长度 —— 可以表达任意记录大小。

### CRC 校验的覆盖

校验覆盖整个条目（头加 data）—— 任何一字节改动都能被发现。

### 首尾索引

wal.first_index() 与 wal.last_index() —— 当前可用的逻辑范围。

### 对齐背后的假设

文件按 8 字节对齐写 —— 偏移都是 8 的倍数。

### OpenSegment 的状态

一个可写段有容量上限与当前偏移 —— 写到容量上限就得换段。

### ClosedSegment 的只读性

关闭后只读 —— 支持回收与放大保留。

### 段的命名

段文件名带序号 —— 恢复时按序号排序。

### 记录类型 R 的约束

SerdeWal<R> 的 R 要能 CBOR 序列化与反序列化 —— trait 约束在类型上。

### first-index 文件

只存一个整数 —— first_index 的来源。

### 一条记录的长度上限

u64 长度头 —— 理论上无上限。


### 结构小结

一个 Wal 有三样东西：当前段、已关闭段、预创建者 —— 配上选项参数与段格式。


### 为什么记录包含时间戳

记录里有时间戳 —— 重放时按时间用。


### 为什么 CRC 放在条目末尾

校验覆盖整条 —— 放在末尾便于流式读取时先读数据再校验。

### 为什么 seed 用随机

随机种子让复用文件的旧条目校验不过 —— 每个段不同。


### 为什么用 u8 版本

一字节够用 —— 版本号不需要很大。


### 结构收尾

段格式的每个字节都各司其职 —— 头 8 字节、长度 8 字节、CRC 4 字节。

## 一次操作里数据怎么变

### 一次 with_options 的恢复校验

读目录段文件、closed 按 start_index 排序逐段检查：小于累加起点报 overlapping，大于报 missing segment(s)，相等才累加 segment.len()。

### 一次 open 段的处理

两个 open 段同时存在：较早的 close 掉并作为 closed segment 加入 —— 注释说明这是 rename 后目录未 sync 的后果。

### 一次 retire_open_segment

creator.next() 预取新段、mem::swap 交换当前段；上一个 flush 线程还在跑就先 join，再对新 retired 段启动 flush_async()。

### 一次 Segment::create

先写 tmp-{name} 临时文件，写 magic/version/seed 并 mmap.flush() 后 rename 到位；容量向下对齐（capacity & !7），小于 HEADER_LEN 直接报错。

### 一次平台锁的差异

非 Windows 直接 File::open(dir) 锁目录；Windows 用临时 .wal 代理文件；统一用 fs4::FileExt::try_lock（flock LOCK_EX | LOCK_NB）。

### 一次保留期放大

INCREASED_RETENTION_FACTOR = 10 —— extend recoverable history and allow WAL shard transfers：转移时把保留期放大十倍。

### 一次 append 的等待

因为段已预创建，append 不必等文件创建 —— 只需写。

### 一次 rename 的原子性

写 tmp-{name} 再 rename 到位 —— rename 之前文件已落盘。

### 一次 mem::swap

交换当前段与 retired 段 —— O(1) 的段切换。

### 一次 join 旧 flush 线程

上一个 flush 还在跑就先 join —— 再启动新的。

### 一次 missing 报错

missing segment(s) containing wal entries X to Y —— 缺口位置说清。

### 一次 close 段的重命名

段关闭时 rename —— 与目录 sync 的竞态导致两个 open 段。

### 一次检查顺序

先排序，再逐段比对 start_index —— 小于、大于、相等三种情况。

### 一次 flush 的异步化

flush_async 让写与刷盘并行 —— 写完不阻塞。

### 一次 pop_if

删空的 closed 段 —— 避免无意义保留。

### 一次 mmap.flush 头

写出段头后手动 flush —— 保证 rename 前它在盘上。

### 一次恢复后的列表

恢复完成后 closed 列表按 start_index 排好 —— 之后追加顺延。

### 一次 open 段变成 closed

被 close 的段加入 closed 列表 —— 后续按序号校验。

### 一次 next() 失败

creator.next() 取不到新段时 —— 得先创建。

### 一次 join 的代价

join 旧 flush 线程 —— 写入路径上的等待。

### 一次 tmp 文件的名字

tmp-{name} —— 带前缀的临时名。

### 一次 append 的字节追加

SerdeWal 把记录序列化成 CBOR 字节再追加 —— 一次写一条。

### 一次重放的边界

重放时从 first_index 开始，到 last_index 结束 —— 由钳制保证。

### 一次内存映射的刷盘

mmap.flush() 把写入刷到盘 —— 之后才 rename。

### 一次预取新段

creator.next() 预取 —— 队列空时才创建。

### 一次 32 MiB 的段

默认段容量 —— 大了不利于回收、小了段数多。

## 边界与常见误解

- 「close 之后数据就落盘了」：注释引用 man 2 close —— close 不保证，必须手动 flush 头。
- 「段文件复用会读到旧数据」：随机 CRC seed 让旧条目 CRC 不匹配而被忽略。
- 「容量可以任意」：向下对齐到 8 字节；小于 HEADER_LEN 直接报错。
- 「没缺口就是没问题」：有缺口报 missing segment(s) —— 任何缺口在打开时就失败。
- 「Windows 也能锁目录」：目录不能像文件一样打开加锁 —— 用临时 .wal 代理文件。
- 「dir.try_lock 处处可用」：Android 等平台返回 Unsupported —— 统一用 fs4。
- 「flush 同步阻塞写入」：flush 与写入流水线化 —— retire 后异步启动 flush。
- 「保留段越多越好」：retain_closed 默认 1 —— 保留多会占磁盘。
- 「转移期间也能正常裁剪」：转移时放大保留 10 倍 —— 否则目标来不及追上。
- 「empty closed 段留着无妨」：pop_if 会删空的 closed 段。

- 为什么用 CRC32C：硬件指令快 —— 每条记录一个校验。
- 为什么填充 0 到 7 字节：对齐到 8 —— 之后条目起点对齐。

- 为什么不靠 close 落盘：man 2 close 明说 close 不保证 —— 要自己 flush。
- 为什么用临时文件名：tmp-{name} 写完才 rename —— 崩溃不会留下半截段。

- 为什么段切分按容量：段太大不便于回收 —— 固定容量最省心。
- 为什么不记录 CRC32C 这是不」：CRC32C 是硬件指令 —— 校验快。
