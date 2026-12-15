---
project: elasticsearch
feature: translog-fsync-policy
title: Translog 的 fsync 策略：每次请求落盘还是按间隔落盘
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, Durability, sync, syncNeeded, ensureSynced, closeOnTragicEvent]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, syncUpTo, syncNeeded, lastSyncedCheckpoint, nonFsyncedSequenceNumbers, getCheckpoint]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_DURABILITY_SETTING, INDEX_TRANSLOG_SYNC_INTERVAL_SETTING, getTranslogDurability, setTranslogDurability, setTranslogSyncInterval]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [asyncEnsureTranslogSynced, syncTranslog, isTranslogSyncNeeded, createTranslogSyncProcessor, revisitIndexDeletionPolicyOnTranslogSynced]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, getTranslogDurability, syncTranslog, asyncEnsureTranslogSynced]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogConfig.java
    symbols: [TranslogConfig, fsync, DEFAULT_BUFFER_SIZE]
---

# Translog 的 fsync 策略：每次请求落盘还是按间隔落盘

## 先讲个场景

一篇文档写进分片，客户端拿到了 `201 Created`。此刻这行数据到底稳不稳？这取决于一个问题：它是否已经从操作系统的页缓存真正刷到了磁盘。ES 写文档时先追加一条操作到 translog，再进内存 buffer；但"追加到文件"和"文件数据在磁盘上"是两回事——前者只是写进内核缓冲，突然断电就可能连同内核缓冲一起丢失。fsync 就是把缓冲强制落到物理介质的那个系统调用。

难题在于 fsync 很贵。一次 fsync 要等待磁盘写完成，机械盘上可能几毫秒，高负载时更久。如果每写一个文档就 fsync 一次，写入吞吐会被磁盘 IOPS 死死卡住；如果永远不 fsync，崩溃后可能丢掉最近一批确认过的写。ES 把这个选择权交给用户：索引可以设置成"每个请求返回前都 fsync"，也可以设置成"按固定间隔批量 fsync"。前者几乎不丢数据但吞吐低，后者吞吐高但崩溃时有一个时间窗的数据可能丢。

理解这项策略，关键不是记住两个配置值，而是看清三件事：写操作从追加到落盘经过哪几道门、`fsync` 到底在哪个方法里被调用、以及同步与异步两条路各自的失败窗口落在哪里。这三点决定了你能不能回答"我的集群断电后会丢多少数据"这个运维必问的问题。

<figure class="wiki-viz" data-viz="es-fsync-freq-curve" data-kind="curve-plot" data-title="fsync 频率与写入吞吐、数据安全的关系"></figure>

## 一句话职责

Translog 的 fsync 策略决定每次写请求在什么时机强制把 translog 刷到磁盘：通过 `Durability` 的 REQUEST / ASYNC 两档与 `INDEX_TRANSLOG_SYNC_INTERVAL_SETTING` 间隔，在"确认过的写不丢"与"写入吞吐"之间做可配置的取舍。

## 机制是什么

### 两档 durability，不是三档

先看源码里到底有几档。`Translog.Durability` 是一个只有两个常量枚举：`ASYNC` 与 `REQUEST`。注释写得很直白——`ASYNC` 是"translog 按时间间隔同步"，`REQUEST` 是"每个高层请求（bulk、index、delete）都同步"。注意没有"每次写操作 fsync"这一档：一次 bulk 可能包含几千个操作，但只在其结尾做一次 fsync。很多资料说"每次写 fsync"其实是不准确的，准确说法是"每个请求 fsync"。默认档位是 `REQUEST`——`INDEX_TRANSLOG_DURABILITY_SETTING` 用 `Setting.enumSetting` 声明，默认值就是 `Translog.Durability.REQUEST`，且带 `Property.Dynamic`，意味着可以在运行时改，不必重建索引。

### fsync 的开关在 writer 层

真正决定要不要调用系统调用的，是 `TranslogWriter` 里的一个布尔字段 `fsync`。这个字段来自 `TranslogConfig.fsync()`。在 `syncUpTo` 方法里，先把待写的操作从缓冲取出来写进通道（`writeAndReleaseOps`），然后才是关键判断：`if (lastSyncedCheckpoint.offset != checkpointToSync.offset && fsync) { channel.force(false); }`。也就是说，`fsync` 为假时，操作照样被写进文件（进页缓存），只是不调用 `force`。紧接着 `Checkpoint.write(checkpointChannel, checkpointPath, checkpointToSync, fsync)` 也把这个布尔传下去——检查点文件的 fsync 与否跟着同一开关。这一层设计很干净：写路径不变，只在"是否强制落盘"这个点上开合。

### durability 如何传导到 fsync 开关

有意思的是，`Durability` 本身并不直接等于 `TranslogConfig.fsync`。在 ES 的实现里 translog 总是以 `fsync=true` 创建（这样 REQUEST 档能每次真正落盘），而 ASYNC 档的"不每次落盘"是靠上层少调用 `sync` 达成的：请求路径在 ASYNC 下把 `syncTranslog()` 换成 `asyncEnsureTranslogSynced()`，让一个后台 `AsyncIOProcessor` 按批合并同步。换句话说，"异步"不是关掉 fsync，而是把同步动作从请求关键路径移到后台并批量化。这个区别在排查"为什么我设了 async 还是看到 force 调用"时很关键。

### 谁来触发同步

同步有三个入口，都汇聚到 `TranslogWriter.syncUpTo`。一是 `Translog.sync()`，走读锁直接调 `current.sync()`，用于 flush 前、关闭前等必须落盘的时刻；二是 `Translog.ensureSynced(Location, globalCheckpoint)`，把一个具体位置交给 `syncUpTo`，保证这个位置之前的都落盘；三是 `InternalEngine` 的 `translogSyncProcessor`，把多个等待同步的请求合并成一次 `ensureSynced`——它在 `write` 里取所有候选中最大的 location 与最大的 global checkpoint，只做一次同步。请求档走同步等待，异步档把请求塞进这个 processor 就返回。

### 同步完成后的连锁

同步不只是刷盘。`InternalEngine.createTranslogSyncProcessor` 里，一旦 `ensureSynced` 返回真，就调用 `revisitIndexDeletionPolicyOnTranslogSynced()`——因为数据安全位置前进了，之前因等待同步而不能删的 translog 代现在可以重新评估删除。这把 fsync 策略和上一页讲的删除策略串了起来：fsync 推进的是"已持久化"的前沿，删除策略据此回收日志。

<figure class="wiki-viz" data-viz="es-fsync-durability-branch" data-kind="flow-chart" data-title="不同 durability 配置的落盘分支"></figure>

## 数据结构长什么样

### Durability 枚举的两个常量

`Translog.Durability` 定义在 `Translog` 类内部，`ASYNC` 与 `REQUEST` 两个常量，一个注释一个常量，没有额外字段、没有方法。它是纯语义标记，唯一作用是让 `IndexSettings.getTranslogDurability()` 有个可比较的档位。

### TranslogWriter 的同步状态字段

`syncUpTo` 的判定依赖几个字段。`lastSyncedCheckpoint` 是最近一次成功同步的 `Checkpoint`，它的 `offset`、`globalCheckpoint`、`minTranslogGeneration` 三个量正是 `syncNeeded()` 比较的对象——只要当前值任一领先于已同步值，就说明还有东西没落盘。`nonFsyncedSequenceNumbers` 是一个 `LongArrayList`，记录写入但尚未 fsync 的操作序号，同步成功后整批交给 `persistedSequenceNumbersConsumer`。`totalOffset` 与 `operationCounter` 分别记录当前字节偏移与操作数，用于生成待同步的 `Checkpoint`。这些字段合起来构成一张"写到哪 / 刷到哪"的对账表，fsync 就是把两列对齐的动作。

### 检查点：fsync 的持久化凭证

`Checkpoint` 是 fsync 真正落地的凭证。它有 8 个字段：`offset`（translog 内的字节偏移）、`numOps`、`generation`、`minSeqNo`、`maxSeqNo`、`globalCheckpoint`、`minTranslogGeneration`、`trimmedAboveSeqNo`。文件用 `CodecUtil` 写 header 与 footer，正文按固定顺序写这 8 个值，`V4_FILE_SIZE` 是编译期算出的常量。还有 `CURRENT_VERSION = 4` 与兼容旧版的 `VERSION_LUCENE_8 = 3`——`read` 时先看版本号再决定按 V4 还是 V3 格式解析，并用 `checksumEntireFile` 先校验整个文件的完整性，损坏就抛 `TranslogCorruptedException`。`maxEffectiveSeqNo()` 处理裁剪：`trimmedAboveSeqNo` 未设置时返回 `maxSeqNo`，否则取二者较小值。同步时先 `channel.force(false)` 刷 translog 数据，再写检查点文件，二者顺序保证"检查点指向的偏移之前的数据已经在盘上"。

### 版本号与固定尺寸的意义

检查点文件被刻意设计成"固定尺寸 + 整文件校验和 + 单块原子写"三件套。固定尺寸由 `V4_FILE_SIZE` 常量锁定，源码断言它小于 512 字节，保证一次写就能落在一个扇区内；整文件校验和让损坏 detection 在解析任何字段之前完成；单块写入避免"写了一半"的中间态被读到。这三个性质合起来，才让这个几百字节的小文件可以承担"哪些操作已安全落盘"这样重的判断——fsync 策略的正确性，最后就压在这一个原子写的可信度上。

### IndexSettings 里的两个旋钮

`INDEX_TRANSLOG_DURABILITY_SETTING` 与 `INDEX_TRANSLOG_SYNC_INTERVAL_SETTING` 都是 `Property.Dynamic` 的索引级设置，前者默认 REQUEST，后者的默认间隔由 `timeSetting` 声明。构造 `IndexSettings` 时通过 `scopedSettings.get(...)` 读出，分别存进 `durability` 与 `syncInterval` 两个 volatile 字段；`addSettingsUpdateConsumer` 注册了 `setTranslogDurability` 与 `setTranslogSyncInterval` 两个回调，让动态调整即时生效。`IndexShard.getTranslogDurability()` 只是把这个值透出去给请求路径判断走哪条同步分支。

### Location：同步的精度单位

`Translog.Location` 是一个 record，含 `generation`、`translogLocation`、`size` 三字段，`compareTo` 先比 generation 再比 location。`ensureSynced` 拿到的就是这样一个三元组，转成绝对偏移 `location.translogLocation + location.size` 后交给 `syncUpTo`。这意味着同步的精度是"某个操作末尾的字节偏移"，而不是"整个文件"——一次请求只需保证自己那批操作落盘，不必等同请求的其他操作写完，这是并发写入下既能批量又不越界的基础。`Location.EMPTY` 用一个全零三元组表示"没有具体位置"，`asyncEnsureGlobalCheckpointSynced` 就靠它只传 checkpoint 而不带 location。

### 写锁与同步锁的分工

`TranslogWriter` 有两把锁：`writeLock`（`ReleasableLock` 包 `ReentrantLock`）保护缓冲与通道写入，`syncLock`（普通对象锁）保证同一时刻只有一个线程做同步。锁顺序被注释明确写死：`syncLock` → `writeLock` → `synchronized(this)`。正是这个固定顺序让 `syncUpTo` 敢在进入 `syncLock` 后先做一次双重检查——等锁期间可能已有别的线程刷过盘，重复 force 纯属浪费。把这两把锁与 `lastSyncedCheckpoint` 三个字段放在一起看，就能理解为什么"哪些已落盘"这件事不需要额外加锁：`lastSyncedCheckpoint` 的写入受 `syncLock` 保护，读取也只在持有该锁或入口快速判断时发生。

<figure class="wiki-viz" data-viz="es-fsync-failure-window" data-kind="state-diff" data-title="同步与异步 fsync 的失败窗口"></figure>

## 怎么实现的

### REQUEST 档：请求返回前对齐偏移

设成 REQUEST 时，写入请求在 translog 追加完成后必须等到 `syncTranslog()` 返回。这条路径从 `IndexShard.syncTranslog()` 进入，调 `getEngine().syncTranslog()`，最终到 `Translog.sync()`，拿读锁调 `current.sync()`——即 `TranslogWriter.sync()`，它转调 `syncUpTo(Long.MAX_VALUE, UNASSIGNED_SEQ_NO)`，目标偏移是无穷大，意思是"把当前所有缓冲都刷掉"。由于 `fsync` 为真，`syncUpTo` 内会执行 `channel.force(false)` 并写检查点。等这个方法返回，客户端才收到成功响应。于是"确认过的写已经落盘"成为一条硬保证：断电只会丢掉那些还没返回成功的写。

### ASYNC 档：同步搬出关键路径

设成 ASYNC 时，请求路径调 `IndexShard.asyncEnsureTranslogSynced(location, syncListener)`，它把 location 塞进 `InternalEngine.translogSyncProcessor` 就返回，不等待磁盘。`AsyncIOProcessor` 在后台攒一批候选：遍历所有等待项，用 `SequenceNumbers.max` 取最大的 global checkpoint，用 `compareTo` 取最大的 location，然后只调一次 `translog.ensureSynced(location, processGlobalCheckpoint)`。多个并发请求的同步被合并成一次 fsync，这是 ASYNC 吞吐高的根因——不是少刷了数据，而是把 N 次同步合并成 1 次，并且不在请求等待栈上。间隔由 `INDEX_TRANSLOG_SYNC_INTERVAL_SETTING` 控制，多久触发一次后台同步。

### syncUpTo 的双重检查

无论是哪档，最终都进 `syncUpTo`。它用了一个经典的双重检查：方法入口先看 `lastSyncedCheckpoint.offset < offset || globalCheckpoint < globalCheckpointToPersist` 且 `syncNeeded()`，不满足直接返回假；进入 `syncLock` 后再查一遍同样条件——因为高并发下等锁期间别的线程可能已经刷过了。只有双重检查都通过才真正干活。拿 `syncLock` 后，再拿 `writeLock` 与 `synchronized(this)`，把 `getCheckpoint()` 与 `pollOpsToWrite()` 取出，交出写锁，然后在锁外做昂贵的两件事：`writeAndReleaseOps(toWrite)` 与 `channel.force(false)`。把 fsync 放在锁外是关键——刷盘期间其他线程可以继续往缓冲写，不被阻塞。

### 失败即关闭

整条同步路径贯彻"失败就关闭 translog"的原则。`Translog.sync()`、`ensureSynced()` 都在 `catch (final Exception ex)` 里调 `closeOnTragicEvent(ex)` 再抛出；`syncUpTo` 内部写操作或 force 失败时调 `closeWithTragicEvent(ex)`。为什么这么激进？因为同步失败意味着"已确认的写可能没落盘"，继续服务会让后续写建立在一个不可靠的日志上——宁可让分片失败、由上层重建，也不能假装数据还在。`TragicExceptionHolder` 保存这个致命异常，供关闭流程传播。

global checkpoint 的持久化也绑在这条路上：`syncUpTo` 在成功末尾把 `nonFsyncedSequenceNumbers` 交给 `persistedSequenceNumbersConsumer`，让复制跟踪知道哪些序号已经安全落盘，从而能推进 global checkpoint。

## 一次操作里数据怎么变

跟踪一个 bulk 请求在两档下的差异。

| 步 | REQUEST 档 | ASYNC 档 | 关键差别 |
|---|---|---|---|
| 1 | 追加操作到 translog 缓冲 | 同左 | 写路径完全一致 |
| 2 | 调 `syncTranslog()` 同步等待 | 把 location 放进 processor 即返回 | 是否阻塞请求线程 |
| 3 | `syncUpTo` 取缓冲、写通道 | 后台攒批后取最大 location、写通道 | 单次 vs 合并 |
| 4 | `channel.force(false)` + 写检查点 | 同样 force，但由后台线程执行 | fsync 是否发生不再有区别 |
| 5 | 返回成功后数据保证在盘上 | 返回成功时数据可能还在页缓存 | 失败窗口不同 |

### 一次 bulk 只同步一次

REQUEST 档强调"每个请求一次"而非"每个操作一次"。bulk 里的几千个操作共用一次 `syncUpTo`，因为它们共享同一个请求末尾的 location。这解释了为什么 bulk 比单条 index 吞吐高得多：fsync 成本被摊薄到整批操作上。写页面时把"每次写"理解成"每个高层请求"，才不会误判 ES 的吞吐能力。

### 检查点写入的原子性

`Checkpoint.write` 把整个检查点序列化成字节数组（固定小于 512 字节，源码断言 `V4_FILE_SIZE < 512`），一次写进通道。创建时 `channel.force(true)`（带元数据），后续更新时若 `fsync` 为真则 `force(false)`。小于一个扇区意味着写入在多数文件系统上是原子的，不会出现"检查点写了一半"的中间态——这正是 fsync 策略敢把检查点当作持久化凭证的前提。

### 同步与删除的前后依赖

`revisitIndexDeletionPolicyOnTranslogSynced()` 在同步成功后被调用，它重新评估安全提交信息，让删除策略推进可删代。于是 fsync 不只是"数据安全"动作，也是"日志回收"的触发器：如果同步一直不成功，老 translog 会一直保留，磁盘可能涨。这是 ASYNC 间隔配得过大时的隐性代价之一。

### 动态切换无需重建

两个设置都是 `Property.Dynamic`。改 `index.translog.durability` 会触发 `setTranslogDurability` 回调，改 `index.translog.sync.interval` 触发 `setTranslogSyncInterval`，都即时生效。运维可以在线把集群从 REQUEST 切到 ASYNC 换取吞吐，也可以在关键业务前切回 REQUEST，这是这项策略可配置的直接体现。

## 关键取舍

### 数据安全 vs 吞吐

REQUEST 档把 fsync 放进请求关键路径，换来确定性的 durability：返回成功即落盘；代价是每次请求至少要等一次磁盘写完成，吞吐受限于 fsync 延迟。ASYNC 档把同步批量化、后台化，吞吐高一到两个数量级；代价是崩溃时丢失最近一个同步间隔内、已经返回成功的写。这个取舍没有正确答案，取决于业务能否接受"确认后短暂丢数据"。

### 同步等待 vs 后台合并

REQUEST 用同步等待，语义简单但延迟高；ASYNC 用 `AsyncIOProcessor` 合并，将 N 次 potential fsync 压成 1 次。合并的副作用是全局检查点推进更粗粒度——多个请求的成功状态被一起确认。这是吞吐换来的语义模糊，但换来的是高并发下稳定的写延迟。

### 追加即写 vs 落盘才认

操作追加到 translog 缓冲就对后续读可见（同分片的实时读能读到），但只有 `force` 之后才对断电安全。ES 把"可见"与"持久"分成两个时刻，fsync 是二者的分界。理解这一点才能解释"为什么我 GET 得到但断电后没了"这类问题。

## 边界与常见误解

**误解一：以为有"每次写操作 fsync"这一档。** 实际只有 `ASYNC` 与 `REQUEST` 两档，REQUEST 是每个高层请求一次，bulk 内几千操作共享一次同步。

**误解二：以为 ASYNC 就是关掉 fsync。** `TranslogConfig.fsync` 仍为真，`channel.force(false)` 照样调用；ASYNC 只是把同步从请求线程挪到后台并批量合并。

**误解三：以为 durablity 配置直接传给 writer 的 fsync 布尔。** writer 的 `fsync` 来自 `TranslogConfig`，durability 通过"是否等待、是否走后台"间接影响落盘时机，两者不是同一个开关。

**误解四：以为 fsync 失败只是这条请求失败。** `syncUpTo` 与 `Translog.sync` 在异常时会 `closeWithTragicEvent` / `closeOnTragicEvent` 关闭整个 translog，避免在不一致状态下继续服务。

**误解五：以为检查点文件和 translog 文件各自独立刷。** 二者共用同一个 `fsync` 开关，且顺序是先刷数据再写检查点；检查点指向的偏移之前的数据保证已落盘。

**误解六：以为 global checkpoint 与 fsync 无关。** `syncUpTo` 成功时会把 `nonFsyncedSequenceNumbers` 交给消费者，正是 fsync 让已落盘序号得以推进 global checkpoint。

**误解七：以为检查点没有版本兼容问题。** `Checkpoint` 有 `VERSION_LUCENE_8 = 3` 与 `CURRENT_VERSION = 4` 两版，`read` 先做整文件校验和再按版本号分派解析，老版本用 `readCheckpointV3`（经 `EndiannessReverserUtil` 翻转字节序）。

**误解八：以为同步与写入共用一把锁。** `TranslogWriter` 有 `writeLock` 与 `syncLock` 两把，锁顺序固定为 `syncLock → writeLock → synchronized(this)`，而真正昂贵的 force 在锁外做。

**误解九：以为失败窗口是"数据一条没刷"。** 页缓存里的数据最终仍会被操作系统写回，问题在于断电时它们来不及写回——所以丢失的是"已经返回成功但没 force"的那一截，不是全部。

**误解十：以为 ASYNC 档下没有检查点写入。** 检查点照写，`Checkpoint.write` 的 `fsync` 参数与 writer 开关一致；ASYNC 改变的只是同步发生的时机与批量度，不是"写不写检查点"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `Durability` / `sync` / `ensureSynced` | 两档枚举与同步入口 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `syncUpTo` / `syncNeeded` / `lastSyncedCheckpoint` | 双重检查与真正 force |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `INDEX_TRANSLOG_DURABILITY_SETTING` / `INDEX_TRANSLOG_SYNC_INTERVAL_SETTING` | 两个动态旋钮 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `createTranslogSyncProcessor` / `revisitIndexDeletionPolicyOnTranslogSynced` | 后台合并同步与删除联动 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `syncTranslog` / `asyncEnsureTranslogSynced` | 请求路径的同步分支 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogConfig.java` | `fsync` | writer 的落盘开关来源 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`Translog.Durability`、`TranslogWriter.syncUpTo` 与 `Checkpoint` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：durability 配置与同步间隔的官方说明。
- [Elasticsearch 索引设置文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.translog.durability` 与 `index.translog.sync_interval` 的默认值与动态性。

## 与主核 / AI 的关系

主核的 WAL 也要面对"刷盘频率 vs 吞吐"的取舍，ES 的可取之处在于把取舍做成索引级动态配置，并把同步与删除策略联动。五条可迁移的工程经验：

1. **取舍做成旋钮而非硬编码。** 两档 durability + 动态设置，让运维按业务选，而不是框架替业务决定。
2. **批量化把 N 次 IO 压成 1 次。** ASYNC 的后台合并是提升吞吐最直接的手段，代价是失败窗口变宽。
3. **把昂贵操作移出锁外。** fsync 在 `syncUpTo` 里放在释放写锁之后，刷盘期间写入不被阻塞。
4. **失败即关闭比带病服务更安全。** 同步失败触发悲剧性关闭，避免建立在不可靠日志上的后续写。
5. **推进持久化前沿要联动回收。** 同步成功后回头触发删除策略，防止日志无限增长。
