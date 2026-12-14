---
project: weaviate
feature: bucket-multi-strategy
title: Bucket 桶：六种策略共用的存储入口与写盘路径
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Bucket, Put, SetAdd, MapSet, InvertedSet, Delete, getActiveMemtableForWrite, FlushAndSwitch, flushAndSwitchLocked, keepTombstones, lifetimeLock, flushLock, flushAndSwitchMu]
  - path: adapters/repos/db/lsmkv/strategies.go
    symbols: [StrategyReplace, StrategySetCollection, StrategyMapCollection, StrategyRoaringSet, StrategyRoaringSetRange, StrategyInverted, strategyUsesSharedIndexWriter]
  - path: adapters/repos/db/lsmkv/store.go
    symbols: [Store, bucketsByName]
  - path: adapters/repos/db/lsmkv/commitlogger.go
    symbols: [memtableCommitLogger, lazyCommitLogger, walPath]
  - path: adapters/repos/db/lsmkv/memtable.go
    symbols: [put, append, appendMapSorted, roaringSetAddOne, appendInverted, setTombstone]
  - path: adapters/repos/db/lsmkv/bucket_roaring_set.go
    symbols: [RoaringSetAddOne, CheckStrategyRoaringSet]
  - path: adapters/repos/db/lsmkv/segment_group_compaction.go
    symbols: [cleanupTombstones]
  - path: adapters/repos/db/lsmkv/compactor_replace.go
    symbols: [compactorReplace]
  - path: adapters/repos/db/lsmkv/segment_replace_strategy.go
    symbols: [get]
---

# Bucket 桶：六种策略共用的存储入口与写盘路径

## 先讲个场景

你在读 Weaviate 的分片代码，看到同一个 `Shard` 里并排放着好几个 LSM 桶：对象桶、属性长度桶、过滤位图桶、倒排词项桶、向量索引的扁平存储桶。它们都由同一个 `lsmkv.Store` 管理，都叫 `Bucket`，都能 `Put`、`Delete`、`FlushAndSwitch`、走 WAL、刷段、合并。但你写代码时发现，往对象桶写要用 `Put`，往过滤桶写要用 `RoaringSetAddOne`，往倒排桶写要用 `InvertedSet`，往属性映射写要用 `MapSet`——接口完全不同。

第一反应可能是「这是不是一个桶里混着几种数据」。答案是否定的。一个 `Bucket` 在构造时就把 `strategy` 定死，六种策略互斥：`replace`、`setcollection`、`mapcollection`、`roaringset`、`roaringsetrange`、`inverted`。策略决定了这个桶能调哪些写方法、memtable 里存什么形态、段文件怎么编码、合并时怎么裁决同键冲突。共享的是外壳——memtable/WAL/段组/刷盘/合并这套 LSM 基建；分化的是内核——键值形态与策略分支。

这里有三个容易被低估的卡点。第一，清单或旧文档常说「四种策略」，但源码 `strategies.go` 明明白白列了六种，其中 `RoaringSet` 是新策略、`SetCollection` 是老策略，两者都还在。第二，写路径看似统一（都先拿 active memtable），实则每种策略在 memtable 上调用的是不同方法（`put`、`append`、`appendMapSorted`、`roaringSetAddOne`、`appendInverted`），且各自先做 `CheckStrategy*` 守卫。第三，`Bucket` 有三把锁，注释里用整段解释锁序——`lifetimeLock` 在外、`flushLock` 在内、`flushAndSwitchMu` 必须最先拿，反序会死锁或让读漏掉刷盘中的数据，还专门挂了一个 GH issue 编号。这一页就把这层「统一入口、分化内核」的设计从 `Store` 一直拆到段文件，把六种策略的键值形态、写盘路径与锁序讲清楚。

## 一句话职责

`Bucket` 是 `lsmkv.Store` 管理的单个策略桶：构造期由 `strategy` 锁定六种策略之一，写请求经 `getActiveMemtableForWrite` 拿到活动 memtable 后按策略分派到 `put`/`append`/`appendMapSorted`/`roaringSetAddOne`/`appendInverted` 等不同方法，先写 commitlog 再改内存结构；`FlushAndSwitch` 在三把锁的严格锁序下把 memtable 切成 flushing、刷成不可变段并交给 `disk *SegmentGroup`，读路径则按 active→flushing→段组的新旧顺序裁决。

## 机制是什么

### 共享外壳：一个桶就是一套微型 LSM

`Bucket` 结构体前四个字段就定义了整套存储层次：`active memtable`、`flushing memtable`、`disk *SegmentGroup`。写落在 `active`，刷盘时 `active` 切成 `flushing`、新建 `active`，`flushing` 落成一个不可变段交给 `disk`。读按 active→flushing→disk 的新旧顺序查，最新层命中即返回。这个骨架对所有策略一视同仁——Replace 的键值、RoaringSet 的位图、Inverted 的帖子列表，都走这条「内存缓冲→WAL→刷盘→段组」的路。

`Store` 是更高一层的容器：它持有一个 `bucketsByName map[string]*Bucket`，一个 `bucketAccessLock` 保护并发创建，一个 `bucketsLocks` 保护对同一桶的并发操作。`Store.Bucket(name)` 按名字取桶，分片把这些桶命名为对象桶、属性桶、过滤桶等。所以「多策略」不是在同一个桶里混数据，而是**一个分片开多个桶、每桶一种策略**。

### 分化内核：六种策略六种键值形态

`strategies.go` 用常量定义了六种策略：`StrategyReplace = "replace"`、`StrategySetCollection = "setcollection"`、`StrategyMapCollection = "mapcollection"`、`StrategyRoaringSet = "roaringset"`、`StrategyRoaringSetRange = "roaringsetrange"`、`StrategyInverted = "inverted"`。`allStrategies` 把它们收进一个切片，`IsExpectedStrategy` 用它做白名单校验。每种策略对应一种写入方法和一种 memtable 内部方法：

| 策略 | 写入入口 | memtable 方法 | 键值形态 |
|---|---|---|---|
| `StrategyReplace` | `Bucket.Put` | `put` | 主键 → 单值 + 可选二级键 |
| `StrategySetCollection` | `Bucket.SetAdd` | `append` | 主键 → 一组值的集合 |
| `StrategyMapCollection` | `Bucket.MapSet` | `appendMapSorted` | 行键 → 有序键值对的映射 |
| `StrategyRoaringSet` | `Bucket.RoaringSetAddOne` | `roaringSetAddOne` | 键 → uint64 成员位图 |
| `StrategyRoaringSetRange` | （range  cursor 接口） | — | 键 → 按区间切分的位图 |
| `StrategyInverted` | `Bucket.InvertedSet` | `appendInverted` | 词项 → (docID, 词频, 属性长度) 帖子 |

这张表解释了一个关键事实：策略不是「同一份数据的不同视图」，而是「不同数据类型各走各的物理编码」。对象是可替换的单值，走 Replace；过滤条件是整数集合，走 RoaringSet 位图；倒排是带词频的帖子列表，走 Inverted。让一个桶只做一种策略，换来的是每种编码都能针对性优化（位图用 roaring 压缩、映射按键排序便于归并），代价是策略分支散落在写入、刷盘、合并、读取各处。

### 三把锁与它们的严格锁序

`Bucket` 有三把职责不同的锁，注释里写得很细。`lifetimeLock` 让一次读固定住整个桶的生命周期——`Store.AcquireBucketForRead` 加读锁，`Shutdown` 加写锁先排空所有 reader 再释放 mmap 段，注释特别强调「没有 drain 超时，超时后释放会 SEGFAULT 一个正在读的线程」。`flushLock` 保护 active→flushing 的切换，正常写入只加读锁。`flushAndSwitchMu` 串行化 `FlushAndSwitch` 调用——注释长达十余行，解释两个并发触发者（周期 flush 回调与控制面调用）重叠时，第二个调用会看到 `active.Size() == 0` 提前返回，与第一个仍在进行的 flush 竞争，后续 `CursorOnDisk` 就会漏掉停在 `b.flushing` 里的数据，并挂上 GH issue 链接。

锁序是硬约束，源码用两行注释钉死：`lifetimeLock OUTER, flushLock INNER`；`flushAndSwitchMu MUST be acquired BEFORE flushLock`。`FlushAndSwitch` 全程持有 `flushAndSwitchMu`，内部在 `atomicallySwitchMemtable` 与 `atomicallyAddDiskSegmentAndRemoveFlushing` 时才拿 `flushLock`。反序调用会死锁。

<figure class="wiki-viz" data-viz="weaviate-bucket-layers" data-kind="arch-layers" data-title="写入路径从 active memtable 到 Segment 的架构分层：三把锁各自管哪一层"></figure>

### 策略在写入口就被守卫拦住

每种策略的写方法开头都有 `CheckStrategy*` 守卫。`RoaringSetAddOne` 先 `CheckStrategyRoaringSet(b.strategy)`，再 `checkRoaringSetKey(key)`（key 不能为 nil），然后才拿 active memtable。`Put`、`SetAdd`、`MapSet`、`InvertedSet` 各自也有对应的策略检查或隐含的策略假设。这些守卫让「往错误的桶调错误的方法」在入口就失败，而不是在段编码时才崩。

`strategyUsesSharedIndexWriter` 揭示了一个更细的分化：RoaringSet、RoaringSetRange、Inverted 三种策略的 flush 不走共享索引 writer，因此不产生二级索引偏移表；其余策略走共享 writer。注释强调 `Memtable.flush` 用这个函数 gate writer，`NewBucket` 用同一个函数拒绝给不支持二级索引的策略建二级索引——「两处答案不会漂移」。这是「一个桶只做一种策略」带来的直接好处：策略一旦确定，整条写盘链路上哪些环节启用、哪些跳过就都确定了。

### 读路径的同构与异构

读路径比写路径更同构。`Bucket.Get` 只对 Replace 策略有效，其他策略各有自己的读方法：`SetList`、`MapList`、`RoaringSet` 的位图查询、`Inverted` 的帖子游标。`Bucket.Get` 的注释明写「Get is specific to ReplaceStrategy」。但无论哪种策略，读的第一步都是 `GetConsistentView` 固定住 active、flushing 与磁盘段的成员关系，再按新旧顺序逐层查。换句话说，**一致性视图与裁决顺序是共享的，键值形态的解析是分化的**——这正是「统一入口」的真正边界：统一的是生命周期与并发控制，不是查询结果的类型。

### 合并把策略分化带到了段层

`segment_group_compaction.go` 的合并调度按策略分派到不同的合并器：`compactorReplace`、`compactorSet`、`compactorMap`、`roaringset.NewCompactor`、`roaringsetrange.NewCompactor`、`compactorInverted`（分别由 `newCompactorSetCollection`、`newCompactorMapCollection` 等构造）。六个 case 分支与写入口的六种策略一一对应。`cleanupTombstones := !sg.keepTombstones && pair[0] == 0` 这个派生布尔被传给每一个合并器——这是策略之间共享的清理规则。于是「多策略单存储」的成本很具体：同一套 WAL/segment 基建被六种策略复用，但策略分支散落在写入、刷盘、读取、合并每一处，注释多次提到 inlining budget 与分支开销。

<figure class="wiki-viz" data-viz="weaviate-bucket-strategy-matrix" data-kind="matrix-grid" data-title="六种存储策略与适用数据、写入方法、键值形态的对照矩阵"></figure>

## 数据结构长什么样

### Bucket 的字段分层

`Bucket` 的字段可以分成五组。存储层次：`active`、`flushing`、`disk`。并发控制：`flushLock`、`lifetimeLock`、`flushAndSwitchMu`。策略元数据：`strategy`、`desiredStrategy`、`secondaryIndices`。刷盘阈值：`memtableThreshold`、`walThreshold`、`flushDirtyAfter`、`minWalThreshold`。行为开关：`keepTombstones`、`useBloomFilter`、`calcCountNetAdditions`、`enableChecksumValidation`、`lazySegmentLoading` 等。

`desiredStrategy` 字段处理的是迁移场景：注释举例「RoaringSet 策略替换了 CollectionSet 策略」，老段文件可能still用旧策略写的，新桶用新策略，合并时要能把旧格式迁到新格式。这个字段让「一个桶一种策略」在版本升级期间出现了一个受控的例外——桶的当前策略与目标策略可以短暂不同。

### 六种策略常量与白名单

```go
const (
    StrategyReplace         = "replace"
    StrategySetCollection   = "setcollection"
    StrategyMapCollection   = "mapcollection"
    StrategyRoaringSet      = "roaringset"
    StrategyRoaringSetRange = "roaringsetrange"
    StrategyInverted        = "inverted"
)
var allStrategies = []string{ /* 同上六个 */ }
```

`SegmentStrategyFromString` 把字符串映射到 `segmentindex.Strategy` 枚举，未知值直接 `panic("unsupported strategy")`——策略在段文件头里是持久化的，读到一个不认识的策略是数据错误而非用户输入错误。`SetDefaultStrategy` 之类的逻辑还会在 `strategy` 未设置时回落到默认策略。这套常量体系让策略成为桶的**构造期属性**，而不是每条记录携带的标签——这正是「一个桶只做一种策略」的编码层体现。

### memtable 接口的多形态写入

`memtable` 是一个接口，不同策略调用不同方法。`put` 写 Replace 的单值；`append` 追加集合元素；`appendMapSorted` 按键排序追加映射项；`roaringSetAddOne` 往位图加一个整数；`appendInverted` 追加倒排帖子；`setTombstone` 追加删除标记。这些方法共享同一条底层路径——先写 `commitlog.put`/`append`/`add`，再更新内存结构——但内存结构与段编码各不相同。

`memtableCommitLogger` 接口同样按形态分化：`put(node segmentReplaceNode)`、`append(node segmentCollectionNode)`、`add(node *roaringset.SegmentNodeList)`。一个 WAL 日志文件因此能承载不同策略的记录，靠写入时的方法选择与重放时的策略分支来区分。这是「共享 WAL 基建」的具体含义：同一套文件与 CRC 校验，多种记录形态。

### lazyCommitLogger 的按需初始化

`lazyCommitLogger` 持有一个 `path`、`strategy` 与 `*commitLogger`，`mayInitCommitLogger` 在第一次真正写入时才 `newCommitLogger`。注释说这是「optional to avoid syscalls」——很多桶创建了却不一定写（比如只读查询路径或冷启动），懒初始化省掉一次文件创建。`walPath(path)` 返回 `path + ".wal"`，这是 WAL 文件的命名规则。懒初始化与三种写形态合起来，让 commitlog 成为「策略无关的外壳、策略相关的载荷」。

### FlushAndSwitch 的两阶段切换

`FlushAndSwitch` 先拿 `flushAndSwitchMu`，再调 `flushAndSwitchLocked`。后者三步：先 `drainFailedFlush` 处理上一次失败留下的 flushing memtable（否则那些已确认写入的数据只能靠重启 WAL 重放才能读回）；再 `atomicallySwitchMemtable` 把 active 切成 flushing 并新建 active，若 `active.Size() == 0` 则无需切换直接返回；最后 `flushFlushingLocked` 等 flushing 的 writer 数归零、刷成段、预计算元数据、原子地把段加入 disk 并清空 flushing。这个两阶段设计让写路径几乎不停顿——切换只是换指针，真正的 IO 在后台对 flushing 表完成。

<figure class="wiki-viz" data-viz="weaviate-bucket-write-dispatch" data-kind="flow-chart" data-title="写请求按策略分发到不同桶实现：入口守卫与 memtable 方法的一一对应"></figure>

## 怎么实现的

### 第一步：Store 按名字持有桶

`Store` 的 `bucketsByName map[string]*Bucket` 是分片内所有桶的注册表。`Store.Bucket(name)` 在 `bucketAccessLock` 读锁下按名字取桶；创建桶时加写锁，并用 `bucketsLocks`（一个 `wsync.KeyLocker`）保护对同一桶的并发操作，避免两个 goroutine 同时初始化同一个桶。分片代码按用途给桶命名：对象桶、docID 二级索引桶、属性长度桶、过滤位图桶、倒排词项桶、向量扁平索引桶。每个桶在 `NewBucket` 时拿到自己的 `strategy`、阈值与行为开关。这一步把「多策略」落实为「多个桶」——策略不是一条记录上的标签，而是桶的构造参数。

### 第二步：构造期锁定策略

`Bucket` 的 `strategy string` 字段在构造时确定，之后不再改变。`desiredStrategy` 保留目标策略用于旧段迁移，但当前 `strategy` 决定这个桶接受哪些写方法。`SegmentStrategyFromString` 把策略字符串映射成段头里的枚举，未知值 `panic`——这说明策略是持久化在段文件格式里的，不是运行时可随意切换的标签。`strategyUsesSharedIndexWriter` 进一步把策略分成两组：RoaringSet/RoaringSetRange/Inverted 不走共享索引 writer，其余走。`NewBucket` 用同一个函数拒绝给前三种策略配置二级索引，保证「哪些策略支持二级索引」这件事在写入口与刷盘口只有一个答案来源。

### 第三步：写路径的统一前半段

所有策略的写方法共享同一段前半程。以 `Put` 为例：先记指标（写计数、ongoing 计数、失败计数、耗时），再调 `getActiveMemtableForWrite`。后者先 `readOnlyErr()` 拒绝只读桶，再加 `flushLock.RLock()` 拿到当前 `active`，`active.incWriterCount()` 增加写者计数，然后立刻释放 `flushLock`。注释解释这个设计的用意：切换 memtable 只是换指针，actual flush 会等写者计数归零才发生，所以写路径不需要在整次写入期间持有锁。返回后 `defer active.decWriterCount()` 保证结束时减计数。这段前半程对所有策略完全相同——它是「统一入口」的实体。

### 第四步：策略分派到 memtable 方法

拿 active 之后，各写方法分道扬镳。`Put` 调 `active.put(key, value, opts...)`，构造 `segmentReplaceNode` 并写 commitlog。`SetAdd` 调 `active.append(key, newSetEncoder().Do(values))`，把一组值编码成集合节点追加。`MapSet` 调 `active.appendMapSorted(rowKey, kv)`，按键排序追加映射项——排序是为了后续两路段流能线性归并。`RoaringSetAddOne` 先过 `CheckStrategyRoaringSet` 与 `checkRoaringSetKey`，再调 `active.roaringSetAddOne(key, value)` 往 sroar 位图加整数。`InvertedSet` 调 `active.appendInverted(rowKey, invertedPair{docID, tf, propLen})` 追加倒排帖子。`Delete` 调 `active.setTombstone` 追加墓碑。每个分支都先写 WAL 再改内存结构，这个顺序对所有策略一致。

### 第五步：memtable 内部的结构分化

memtable 方法虽共享「先 WAL 后内存」的顺序，内存结构却各不相同。Replace 用红黑树 `binarySearchTree` 支持按主键取值与二级键反查；SetCollection 用 `binarySearchTreeMulti` 存一个键对应的多个值；MapCollection 用 `binarySearchTreeMap[V]` 加排序；RoaringSet 用按容器分段的 sroar 位图；Inverted 用带词频与属性长度的帖子列表。`binarySearchTreeMap` 是泛型实现，注释与测试覆盖多种值类型。这些结构决定了刷盘时段文件的编码方式——段编码与 memtable 结构一一对应，而不是统一序列化。

### 第六步：WAL 先落盘，崩溃可重放

`memtableCommitLogger` 接口把写形态分成三种：`put(segmentReplaceNode)`、`append(segmentCollectionNode)`、`add(*roaringset.SegmentNodeList)`。`Memtable.put` 先 `m.commitlog.put(node)` 再 `m.key.insert(...)`；`setTombstone` 先写日志再改树。这个顺序保证崩溃后重放 WAL 能恢复未刷盘的部分——若顺序反过来，内存中改了而日志没写，崩溃就丢数据。`lazyCommitLogger.mayInitCommitLogger` 在第一次写入时才创建真实的 `commitLogger`，文件路径由 `walPath(path)` 给出（`path + ".wal"`）。WAL 是策略无关的壳，记录形态由策略决定，重放时按策略分派到对应的恢复逻辑。

### 第七步：刷盘阈值的触发

`Bucket` 有 `memtableThreshold`、`walThreshold`、`flushDirtyAfter`（默认 `FlushAfterDirtyDefault = 60 秒`）、`minWalThreshold` 四个阈值字段。写入时 memtable 的 `size` 随净增字节增长，一旦越过阈值就通过周期回调触发刷盘。`flushCallbackCtrl` 是刷盘回调的控制器，`register` 时把 `flushAndSwitchIfThresholdsMet` 注册进去。阈值触发是「批量刷盘」的核心：不每写一条就落盘，而是攒到一定量或一定时间才整表刷出，把随机写变成顺序写。不同策略共用同一套阈值机制——这是共享基建的又一体现。

### 第八步：FlushAndSwitch 的严格锁序

`FlushAndSwitch` 的开头先 `b.flushAndSwitchMu.Lock()` 并 `defer Unlock()`，全程持有这把锁。然后调 `flushAndSwitchLocked`，后者依次：调 `drainFailedFlush` 把上次失败的 flushing memtable 先写出去（注释强调这些已确认的写入只能经 flushing 表读取，跳过它们会 orphan 数据直到重启重放）；调 `atomicallySwitchMemtable(b.createNewActiveMemtable)` 把 active 切成 flushing 并建新 active；若没切换成功（active 为空）就提前返回；最后调 `flushFlushingLocked` 等 flushing 的 writer 归零、刷成段、原子加入 disk 并清空 flushing。整个过程严格遵守 `flushAndSwitchMu → flushLock` 的锁序，任何反序调用都会死锁。

### 第九步：为什么两个并发 FlushAndSwitch 是灾难

`flushAndSwitchMu` 的注释用十余行讲了一个真实事故。两个调用者重叠时——最典型是对象桶上同时发生运行时 reindex 迁移与周期 flush——第二个调用的 `atomicallySwitchMemtable` 会看到 `active.Size() == 0`（因为第一个已经把 active 切走了），于是提前返回，看起来「无需 flush」。但第一个的 flush 还在进行，数据停在 `b.flushing` 里。此后任何 `CursorOnDisk` 只扫 disk 段，就漏掉了 flushing 里的数据。注释挂了 GH issue 链接（Issues C+D），并给出不变量：「FlushAndSwitch 返回后，调用前写入的所有数据都持久地在段里」。用一把互斥锁串行化，是这个不变量的最小实现。

### 第十步：一致性视图把三层缝合成一次读

`GetConsistentView` 返回 `BucketConsistentView`，固定住 active、flushing 与 disk 段的成员关系。`viewMemtables` 把它们拼成有序切片，读路径按 active→flushing→disk 查。这个视图解决的是刷盘切换期间的竞态：若读的过程中 active 切成 flushing、新 active 开始接写，视图把两张表都固定住，读会依次查两张，最新层命中即返回。`lifetimeLock` 在更外层保证读的整个生命周期里段不会被释放——`Shutdown` 会先加写锁排空所有 reader，且没有超时，因为超时后释放 mmap 段会让正在读的线程 SEGFAULT。

### 第十一步：读的方法分化与共享裁决

读路径按策略分化：`Get`/`GetBySecondary` 只对 Replace 有效；`SetList`、`MapList`、RoaringSet 的位图查询、Inverted 的帖子游标各属其策略。`Bucket.Get` 的注释明确写出策略限制。但所有读共享两点：先 `GetConsistentView` 固定成员，再按新旧顺序逐层查，命中即返回（集合类策略是「不退出，跨所有段合并」，见 `getCollection` 的注释「start with first and do not exit」）。Replace 的最新值优先与集合类的跨段合并，是两种裁决规则——前者取最新，后者取并集。这个差异来自数据形态，不是随意设计。

### 第十二步：合并按策略分派到六个合并器

`segment_group_compaction.go` 的合并 switch 按 `strategy` 分派：Replace 用 `compactorReplace`（带 `valueTransformer` 用于剥离被丢弃的向量），SetCollection 用 `compactorSet`，MapCollection 用 `compactorMap`（带 `mapRequiresSorting`，由 `newCompactorMapCollection` 构造），RoaringSet 用 `roaringset.NewCompactor`，RoaringSetRange 用 `roaringsetrange.NewCompactor`，Inverted 用 `compactorInverted`（带 BM25 的 k1/b 配置用于重算属性长度）。六个 case 与写入口的六种策略一一对应。`cleanupTombstones := !sg.keepTombstones && pair[0] == 0` 作为共享规则传给所有合并器——只有最老段参与且桶不保留墓碑时才清理。策略分化从写入一直延续到合并，这是「统一入口」的全部代价。

### 第十三步：一次写穿过桶到落盘的完整轨迹

把上面十二步串起来：`Store.Bucket(name)` 按名字取到桶 → 写方法（如 `Put`）记指标 → `getActiveMemtableForWrite` 加 `flushLock.RLock` 拿 active 并增写者计数 → 按策略调 `active.put` → `commitlog.put` 把节点写进 WAL（`lazyCommitLogger` 可能在此刻懒初始化）→ 内存树插入节点、更新二级键、累加 size → `decWriterCount` → 阈值触发时周期回调调 `FlushAndSwitch` → `flushAndSwitchMu` 串行化 → `drainFailedFlush` → `atomicallySwitchMemtable` 换指针 → `flushFlushingLocked` 等 writer 归零、刷成段、`atomicallyAddDiskSegmentAndRemoveFlushing` 原子加入 disk → 段组后续在合适时机按策略合并。每一步都有明确的 owning 函数，出问题可以逐段定位。

<figure class="wiki-viz" data-viz="weaviate-bucket-write-sequence" data-kind="sequence-diagram" data-title="一次写穿过桶到落盘的跨组件时序：WAL、memtable、flushing、段组"></figure>

### 第十四步：段内编码如何随策略分化

memtable 里的结构分化直接决定了段文件的编码。`segmentReplaceNode` 把主键、值、二级键与墓碑位写成「一节点一记录」的形态，配一棵稀疏索引树支持按键定位；集合策略把同一键的多个值编码成连续的值数组；映射策略按排序后的键写键值对，让两路段流能线性归并；RoaringSet 把整数集合写成分容器的位图，稀疏容器用数组、稠密容器用位图，自适应切换；倒排策略写的是带 docID、词频与属性长度的帖子列表，段头还带属性长度偏移用于 BM25 打分。这些形态没有统一的序列化函数——每种策略有自己的 `writeIndividualNode` 与游标实现。

`segmentindex.StrategyReplace` 等枚举被写进段文件头，读段时先读头知道这是什么策略，再用对应游标解码。`SegmentStrategyFromString` 遇到未知策略直接 `panic`，正说明段头策略是持久化契约而非运行时标签。布隆过滤器与稀疏索引也是按策略启用的：`useBloomFilter` 默认打开，但纯游标访问的桶（如扁平向量索引）会关掉它，因为布隆对游标扫描没有意义。`strategyUsesSharedIndexWriter` 那张三分法——RoaringSet/RoaringSetRange/Inverted 不产生二级索引偏移表，其余产生——在这里落到段文件的物理布局上。

### 第十五步：合并器如何把策略差异收束到一处规则

六个合并器虽然分派不同，但共享同一套归并骨架：打开两个游标、按键比较、取新段的值、写节点、写索引、写校验和。`compactorReplace` 的多一个 `valueTransformer`，能在写回活值时剥掉被丢弃的向量——这是 Replace 策略独有的「永久编辑」能力，其他策略没有。`compactorInverted` 多带 BM25 的 k1/b 配置，合并时重算属性长度统计，因为倒排打分依赖长度归一。`roaringset.NewCompactor` 与 `roaringsetrange.NewCompactor` 按位图容器的并/差运算归并，不逐条比较主键。

真正统一的是那条墓碑清理规则：`cleanupTombstones := !sg.keepTombstones && pair[0] == 0` 被传给每一个合并器，各合并器在写节点前都先检查它。这行代码把「墓碑何时能被安全丢弃」从六种实现里抽出来，变成段组调度层的一个布尔——只有最老段参与且桶不保留墓碑时才清，否则墓碑要继续遮蔽更早段里的旧值。这个收束点很重要：它让「多策略」的复杂度止步于编码层，没有蔓延到生命周期规则。从这里回头看整条写路径，策略分化发生在编码与分派处，而并发控制、一致性视图、WAL 顺序、墓碑清理这些横切关注点全部共享——这正是「统一入口」这个标题的准确含义。

## 一次操作里数据怎么变

以对象桶（Replace 策略）写入一个对象、再触发一次刷盘为例，只看几个关键状态：

| 步 | 动作 | `active` | `flushing` | `disk` 段数 | WAL |
|---|---|---|---|---|---|
| 0 | 桶创建 | 空 | 空 | 0 | 未创建（lazy） |
| 1 | `Put(uuid, obj)` | 1 条，size 增长 | 空 | 0 | 写一条 put 记录 |
| 2 | 连续写入越过阈值 | N 条 | 空 | 0 | N 条记录 |
| 3 | `FlushAndSwitch` 切换 | 新建空 active | 持有原 N 条 | 0 | 文件仍在 |
| 4 | `flushFlushingLocked` | 接收新写入 | writer 归零，刷成段 | 1 | 即将删除 |
| 5 | 段组合并 | 接收新写入 | 空 | 1（或合并后 1） | 已删除 |

第 3 步是关键时刻：切换只是换指针，写者仍在新 active 上继续，旧表变成 flushing。第 4 步等旧表的 writer 计数归零才刷盘——这保证刷出去的 memtable 不再被并发修改。第 5 步之后 WAL 文件被删除，因为数据已经持久在段里；若在第 2、3 步之间崩溃，重启时按 WAL 重放未刷盘的记录。

### 崩溃发生在每一步的后果

把上表在每个中间态人为打断，能看清每层各自保住什么。第 1 步之后崩溃：WAL 里已有一条 put 记录、内存树可能还没更新，重启重放 WAL 把对象补回来——这就是「WAL 先落盘」那条顺序的直接回报。第 3 步之后崩溃：active 已切走、旧表停在 flushing、段还没生成，此时数据同时存在于 WAL 与 flushing 表里；重启时 WAL 重放兜底，`drainFailedFlush` 也能把残留的 flushing 表补刷成段，两条路都能恢复，不依赖哪一条先跑。第 4 步之后、段持久化之前崩溃：flushing 正在写段、WAL 仍在，重放 WAL 依旧安全。只有第 5 步段文件完整落盘并校验通过后，WAL 才被删除——删早了就会在段与 WAL 之间留下一个「两边都没有」的窗口。这张时间表把「崩溃时数据靠哪一层保住」写成了可核对的状态机：段落盘前靠 WAL，段落盘后靠段，切换点靠两层的重叠。

### 六种策略各自的「一条记录」

同一张表换个视角：一条写入在不同策略桶里落成的内存形态。Replace 是 `uuid → 对象二进制 + docID 二级键`；SetCollection 是 `key → {v1, v2, ...}` 的追加；MapCollection 是 `rowKey → [(k1,v1), (k2,v2)]` 的有序映射；RoaringSet 是 `key → {3, 17, 42}` 的位图；RoaringSetRange 是按区间切分的位图；Inverted 是 `词项 → [(docID=5, tf=2, len=10)]`。这六种形态决定了后续所有环节——段编码、布隆过滤器、稀疏索引、合并器——的差异。

### 策略不对的写入在哪一步被拒

`RoaringSetAddOne` 在 `CheckStrategyRoaringSet(b.strategy)` 就被拒，还没碰到 active memtable。`Put` 若用在 Set 桶上，虽然入口没有显式 `CheckStrategyReplace`（它直接调 `active.put`，而 `Memtable.put` 内部有 `checkStrategy(StrategyReplace)`），仍会在 memtable 层被 `checkStrategy` 拦下，报 "Memtable::put(): wrong strategy"。两处守卫形成纵深：桶层挡显式的策略专属方法，memtable 层挡底层形态不匹配。这正是「一个桶只做一种策略」在错误路径上的体现——错误来得早，且不会污染数据。

## 关键取舍

### 取舍一：多桶分策略，而非单桶多策略

把策略放在桶的构造期，让每段数据只面对一种编码，换来的是每种存储形态都能针对性优化——位图用 sroar 压缩、映射按键排序便于归并、倒排带词频支持 BM25。代价是分片要开很多桶，且策略分支散落在写入、刷盘、读、合并每一处，注释多次提到 inlining budget。**用「桶的数量与分支散落」换掉了「单一存储格式的通用性」**，这与 PG 用一种堆表格式配多种索引访问方法的路子不同。

### 取舍二：共享 WAL/段基建，分化键值载荷

WAL 文件、段文件头、布隆过滤器、稀疏索引、CRC 校验是共享的，记录形态由策略决定。这让崩溃恢复、刷盘、段管理只需实现一次。代价是 commitlog 接口要暴露 `put`/`append`/`add` 三种方法，恢复路径要按策略分派。**用「接口多态」换掉了「完全统一的实现」**，好处是新增策略只需补一处编码与一个合并器，不必重写整个 LSM 栈。

### 取舍三：三把锁换正确性，不换性能

`lifetimeLock` 排空 reader 才能释放 mmap 段，没有超时；`flushAndSwitchMu` 串行化刷盘，牺牲一点并发换「返回即持久」的不变量。注释坦白说没有 drain timeout，因为超时后释放会 SEGFAULT。**用「更保守的并发」换掉了「读安全与数据不丢」**——在这里正确性显然优先于吞吐。

### 取舍四：切换与刷盘分离

`atomicallySwitchMemtable` 只换指针，`flushFlushingLocked` 才做真正 IO。这让写路径在刷盘期间几乎不停顿——新写入落到新 active，旧表在后台刷。代价是需要维护两张 memtable 与 writer 计数，且失败路径要 `drainFailedFlush` 专门处理。**用「状态复杂度」换掉了「写延迟稳定」**，这是 LSM 树写友好的根本来源。

## 边界与常见误解

**误解一：以为一个桶里混着多种策略的数据。** 不是。一个 `Bucket` 在构造期锁定一种策略，分片靠开多个桶来容纳不同类型的数据。清单或旧文档说的「四种策略」也已过时，源码 `strategies.go` 列了六种。

**误解二：以为 `Bucket` 对外是一套统一的读写方法。** 统一的是生命周期、并发控制与 WAL/段基建；写方法按策略分化（`Put`/`SetAdd`/`MapSet`/`RoaringSetAddOne`/`InvertedSet`），读方法也分化（`Get`/`SetList`/`MapList`/位图查询/帖子游标）。

**误解三：以为 `Get` 能读任意桶。** `Bucket.Get` 只对 Replace 策略有效；其他策略要用自己的读方法。这个限制写在方法注释里，且底层 `Memtable.get` 还会用 `checkStrategy` 再挡一次。

**误解四：以为 `FlushAndSwitch` 可以并发跑。** 不行。`flushAndSwitchMu` 全程串行化它，注释详述两个并发调用会让 `CursorOnDisk` 漏掉 flushing 数据，并挂了 GH issue 编号。锁序 `flushAndSwitchMu → flushLock` 不能反。

**误解五：以为 WAL 在所有桶里格式相同。** WAL 文件壳相同（`path + ".wal"`、CRC 校验），但记录形态按策略分化：`put`/`append`/`add` 三种方法写不同节点。重放时要按策略分派到对应恢复逻辑。

**误解六：以为 RoaringSet 与 SetCollection 是一回事。** 两者都存集合，但 SetCollection 是老策略（键值集合），RoaringSet 用 sroar 位图压缩整数集合。注释明确说 RoaringSet 替换了 CollectionSet，老段文件可能仍是旧格式，靠 `desiredStrategy` 迁移。

**误解七：以为刷盘就是把 active 直接写成段。** 实际是两步：`atomicallySwitchMemtable` 先换指针（active→flushing，新建 active），`flushFlushingLocked` 再等 flushing 的 writer 归零后刷成段。切换只是换指针，IO 在后台。

**误解八：以为所有策略的段合并都走同一个合并器。** 合并按策略分派到六个合并器；共享的只有 `cleanupTombstones` 这条清理规则与段组调度框架。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/store.go` | `Store` / `bucketsByName` | 多桶注册表，一桶一策略 |
| `adapters/repos/db/lsmkv/bucket.go` | `Bucket` | active/flushing/disk 三层与三把锁 |
| `adapters/repos/db/lsmkv/bucket.go` | `Put` / `SetAdd` / `MapSet` / `InvertedSet` | 四种策略的写入分派 |
| `adapters/repos/db/lsmkv/bucket.go` | `getActiveMemtableForWrite` | 统一前半段，写者计数与锁 |
| `adapters/repos/db/lsmkv/bucket.go` | `FlushAndSwitch` / `flushAndSwitchLocked` | 串行化刷盘与两阶段切换 |
| `adapters/repos/db/lsmkv/strategies.go` | `StrategyReplace` 等六种 | 策略常量与白名单 |
| `adapters/repos/db/lsmkv/strategies.go` | `strategyUsesSharedIndexWriter` | 策略决定二级索引与 writer 启用 |
| `adapters/repos/db/lsmkv/commitlogger.go` | `memtableCommitLogger` / `lazyCommitLogger` | 三种写形态与懒初始化 WAL |
| `adapters/repos/db/lsmkv/memtable.go` | `put` / `append` / `appendMapSorted` / `appendInverted` | memtable 按策略分化的内部方法 |
| `adapters/repos/db/lsmkv/bucket_roaring_set.go` | `RoaringSetAddOne` / `CheckStrategyRoaringSet` | 位图写入的入口守卫 |
| `adapters/repos/db/lsmkv/segment_group_compaction.go` | `cleanupTombstones` | 六种合并器共享的墓碑清理规则 |

## 参考

- [Weaviate 官方仓库：LSMKV 实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)：`Store`、`Bucket`、六种策略与全部合并器的源码。
- [Weaviate 文档：存储架构与 LSM 存储](https://docs.weaviate.io/weaviate/architecture/storage)：桶策略、WAL 与段文件的对外说明。
- [LSM-tree 论文](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：memtable→WAL→segment 分层与批量刷盘的理论基础。
- [Roaring Bitmap 官方说明](https://roaringbitmap.org/)：RoaringSet 策略所用位图结构的压缩原理。

## 与主核 / AI 的关系

主核 `engine/db/` 用一套堆表格式配多种索引访问方法，而 Weaviate 用「多桶、每桶一策略」。对照这一页，五条工程启示：

1. **策略放在构造期而非每条记录上。** 一桶一策略让编码、刷盘、合并都能针对性优化，代价是分片要开很多桶。给 agent 设计存储时，把「数据形态」提升为容器属性，能省掉每条记录的分支判断。
2. **共享基建、分化载荷是可扩展性的来源。** WAL 与段管理只实现一次，新策略只需补编码与合并器。这种「壳统一、载荷多态」的分层，比完全统一或完全分裂都更易维护。
3. **锁序要显式写进注释并钉死。** 三把锁的锁序用整段注释解释，还挂了事故 issue 编号。任何并发系统里，「先拿哪把锁」都应该是可查的硬契约，而不是靠读者推断。
4. **正确性优先于并发的取舍要坦白。** 没有 drain timeout 是因为超时后释放 mmap 会 SEGFAULT——这类「宁可慢也不冒险」的决策应当写明理由，否则后来者会误以为遗漏了超时优化。
5. **切换与执行分离能稳住延迟。** 换指针几乎零成本，真正 IO 在后台对 flushing 表做。把「状态切换」与「重活」拆开，是让写路径保持稳定的通用手法，也适用于 agent 的任务队列与状态机设计。
