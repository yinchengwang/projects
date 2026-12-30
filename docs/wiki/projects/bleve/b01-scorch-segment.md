---
project: bleve
feature: scorch-segment
title: Scorch 段与快照引入
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/scorch.go
    symbols: [Scorch, NewScorch, Update, Batch, Reader, currentSnapshot, AddEligibleForRemoval, ErrClosed]
  - path: index/scorch/introducer.go
    symbols: [introducerLoop, introduceSegment, segmentIntroduction, epochWatcher]
  - path: index/scorch/snapshot_segment.go
    symbols: [SegmentSnapshot, LiveSize, DocNumbersLive, VisitDocument]
  - path: index/scorch/segment_plugin.go
    symbols: [SegmentPlugin, RegisterSegmentPlugin, chooseSegmentPlugin, supportedSegmentPlugins]
---

<figure class="wiki-viz" data-viz="bleve-b01-scorch-segment" data-kind="flow-chart" data-title="Bleve Scorch：不可变段、可替换根快照与引用计数"></figure>

## 一句话职责
把一次批写入变成一个不可变段文件，并用「换根快照」的方式让读侧永远看到一个自洽的段集合 —— 删除不改文件、只改位图，更新不覆盖、只让旧文档号变陈旧。

场景一：一次批量写入 → 生成一个新段、换根快照；读侧立刻看到新文档。

场景二：删除一篇文档 —— 不改段文件，只在删除位图里打位。

场景三：检索进行中又被写入 —— 查询持有旧快照，读的是一份自洽视图。

这一页讲三件事：不可变段与快照（机制）、引入与引用计数（实现）、以及级联删除的边界（取舍）。

## 先讲个场景
### 为什么段要不可变

段一旦写完就不再改动 —— 删除只改位图、更新只让旧文档号变「陈旧」。这带来两个好处：并发读永远看到完整段（不会读到半改的倒排），也不用加锁去保护段内容。代价是「删除/更新」要留垃圾给合并清理。

### 读侧为什么总是一致

IndexSnapshot 是不可变的段集合引用。写侧换根（交换 Scorch.root 指针）之后，新 Reader 拿到新快照；老 Reader 继续用老快照 —— 两者都自洽。

### 场景四：合并段

当段数变多或删除位图比例变高，merges 通道排队把多个段合成一个新段 —— 旧段引用归零后才删文件。

### 场景五：关闭索引后调用

Scorch.Close 之后 Update/Batch/Reader 都返回 ErrClosed —— closed 标志与 root 置空。

### 场景六：引用计数归零的快照

查询结束 Close → refs 减到 0 → 快照释放段引用 → 旧纪元的段文件才能被删除。

### 场景七：在线备份时根快照被持有

备份会持有当前根快照的引用 —— 期间写侧的换根与合并不能删除这些段的磁盘文件，直到备份结束归还引用。

## 数据结构长什么样
Scorch 的字段：root *IndexSnapshot（当前根，自带引用计数）、rootLock sync.RWMutex（只保护根指针交换）、nextSnapshotEpoch（单调递增的纪元号）、eligibleForRemoval / ineligibleForRemoval / copyScheduled、四个通道 introductions / persists / merges / introducerNotifier。

「段」由三样东西构成：segment.Segment（真正存倒排与存储字段的不透明对象，由 SegmentPlugin 实现，默认是 zapx 的 v17 插件）、删除位图 *roaring.Bitmap、一组缓存。SegmentSnapshot = 三者的组合，额外带 id、stats、cachedDocs / cachedMeta。

IndexSnapshot 持有 segment []*SegmentSnapshot 与 offsets []uint64 —— offsets 让全局文档号二分定位到「第几个段的第几个本地文档号」。

### Scorch 的字段

root *IndexSnapshot、rootLock sync.RWMutex、nextSnapshotEpoch、eligibleForRemoval、ineligibleForRemoval、copyScheduled，以及四个通道 introductions/persists/merges/introducerNotifier。root 自带引用计数。

### SegmentSnapshot 的组成

segment.Segment（倒排与存储字段的不透明对象，由 SegmentPlugin 实现）+ 删除位图 *roaring.Bitmap + 缓存；额外带 id、stats、cachedDocs、cachedMeta。默认插件是 zapx 的 v17。

### IndexSnapshot 的两个数组

segment []*SegmentSnapshot 与 offsets []uint64 —— offsets 是每个段的起点文档号，全局文档号用二分查 offsets 定位到「第几个段、段内第几个文档」。

### 删除位图：roaring

*roaring.Bitmap 是压缩位图 —— 记「哪些本地文档号被删」。按文档号分块压缩，位图再大也省内存。

### SegmentPlugin 接口

SegmentPlugin 是「段实现」的插件接口；RegisterSegmentPlugin 注册、chooseSegmentPlugin 按版本选择、supportedSegmentPlugins 列出支持的版本。默认 zapx v17。

### 段的字段级统计（stats）

每个 SegmentSnapshot 带 stats —— 字段级的统计（词项数、文档数、大小等），供代价估算与合并决策。

### cache：按需装载

cachedDocs 与 cachedMeta 是按需装载的缓存 —— 只有查询真的读了该段的存储字段时才把它载进内存。

### offsets 重算

新段加入或合并后要重算 offsets：每个段的起点 = 前面所有段的文档数之和。它是 IndexSnapshot 的派生数据。

### ErrClosed

Scorch 关闭后所有入口（Update、Batch、Reader）都返回 ErrClosed —— 用 closed 标志位加 root 置空。

### introduction 与 introducerNotifier

introduction 是引入完成的通知（给等待者）；introducerNotifier 通道在每次引入后广播。

### IndexSnapshot 的 parent 指针

parent *Scorch 用于释放段时通知父对象（把段记进可删集合）。

### 快照的 Visit 方法

VisitDocument 按全局文档号访问段内文档：先用 offsets 二分定位到段，再访问该段的本地文档号。

### zapx 段格式

zapx 是 bleve 的段文件格式，一份段 = 倒排（terms + postings）+ 存储字段（stored fields）+ 字段统计。

### SnapshotSegment 的段 ID

每个段有唯一 id（编号）—— 合并后新段有新的 id，旧段退役。

### 段引用的粒度

SegmentSnapshot 自己也可以被多个快照引用 —— 所以「段」的引用计数与「快照」的引用计数是两层。

### zapx 段格式

zapx 是 bleve 的段文件格式，一份段 = 倒排（terms + postings）+ 存储字段（stored fields）+ 字段统计。

### SnapshotSegment 的段 ID

每个段有唯一 id（编号）—— 合并后新段有新的 id，旧段退役。

### 段引用的粒度

SegmentSnapshot 自己也可以被多个快照引用 —— 所以「段」的引用计数与「快照」的引用计数是两层。

## 一次操作里数据怎么变
段不可变：写一次批，可能新增一个段、可能让某些旧文档号进删除位图，offsets 随之改变。所以用 epoch 给每个快照编号，用引用计数保证正在被查询用的快照不会被释放。

引用计数：IndexSnapshot 有 refs 计数与 parent *Scorch 反向指针，AddRef/DecRef 成对出现。Scorch.root 自己持有 1 个引用；Reader() 每返回一次多 1 个，查询结束 Close 时归还。计数归零时快照释放它持有的所有段引用。

读一个快照是纯内存动作：加读锁、取指针、加计数、放锁，全程不等任何写入。

### 一次段引入的流程

新段先写盘 → introducerLoop 的 introductions 通道收到 → introduceSegment 构建新 IndexSnapshot（新段 + offsets 重算）→ 换根（rootLock 写锁下交换指针）→ 老快照引用计数减。

### 一次 Reader() 的引用计数

Reader() 加读锁取 root 指针、AddRef、放锁返回。查询结束 Close 时 DecRef；计数归零时释放快照的段引用。所以读期间不会被写破坏。

### 一次 epoch 的退役判定

eligibleForRemoval / ineligibleForRemoval 记录哪些旧纪元的段文件可以删 —— 只有引用归零的快照才让它持有的段进入可删集合。

### 一次合并（merge）的入口

merges 通道让后台合并多个段（把删除位图应用掉、释放垃圾）—— 这是不可变段的回收机制。

### 一次 persists 通道

persists 通道负责把批写入的段落盘 —— 写完后才走 introductions。

### 一次快照的关闭

Reader.Close → DecRef → 计数归零 → 释放它持有的段引用 → 若该快照已不在 root 上，它的段可能进 eligibleForRemoval。

### 一次 copyScheduled 的在飞标记

在线拷贝（IndexFileCopyable）时正被拷贝的段文件会登记到 copyScheduled —— 拷贝完成前不可删。

### 一次 Batch 的落盘

Batch 写的文档先被分配到新段，落盘成 zapx 段文件后才引入。

### 一次合并的触发

当段数超过阈值或删除位图比例高时，merges 通道排队合并 —— 后台执行，不影响写入。

### 一次 Update 的去向

Update(id, data) 会先删除旧文档（在现有段里打删除位），再把新文档写入新段 —— 这就是「不覆盖、只陈旧」。

### 一次内存段的冻结

小的写入先落在内存段（memory segment），当批次够大或超阈值时冻结落盘成 zapx 段。

### 一次 Update 的去向

Update(id, data) 会先删除旧文档（在现有段里打删除位），再把新文档写入新段 —— 这就是「不覆盖、只陈旧」。

### 一次内存段的冻结

小的写入先落在内存段（memory segment），当批次够大或超阈值时冻结落盘成 zapx 段。

## 边界与常见误解
段插件：SegmentPlugin 接口、RegisterSegmentPlugin、chooseSegmentPlugin、supportedSegmentPlugins —— 插件可换（zapx 默认）。

删除是位图操作：LiveSize 统计存活文档数、DocNumbersLive 取存活文档号 —— 所以「删除」很便宜，代价在查询时要跳过位图。

段引入走 introducerLoop：introduceSegment 把新段放进快照，segmentIntroduction 负责落地；新段先写盘再换根。

- 段不可变不等于段永远不换

段不可变，但快照可以换；换根是原子指针替换（rootLock 保护），不是改段内容。

- 删除不改文件

删除只改位图（roaring bitmap）；文件里的数据还在，直到合并才物理回收。

- 段插件可换

SegmentPlugin 接口 + RegisterSegmentPlugin 注册 —— zapx v17 是默认，但可以替换。

- 段不可变，但段集合可变 —— 快照是「集合」的表达，根指针的替换是原子的。
- 写入与查询并发：读侧不加写锁，只靠引用计数保证旧快照可用。

- 删除位图不清空旧文档的倒排 —— 合并时才真正丢弃。

- 删除位图不清空旧文档的倒排 —— 合并时才真正丢弃。

- 在线拷贝期间被拷贝的段不能删（copyScheduled 在飞标记）。
- 合并后的新段是新 id，查询侧通过新快照才能看到它。

- 段文件大小不是固定值：每段包含自己的倒排与存储字段，大小取决于文档量。
- 引用计数只管内存对象；磁盘文件的删除还要过 ineligibleForRemoval。

## 机制是什么
Scorch 是 Bleve 的第二代索引实现（`Name` 为 `scorch`，`Version` 为 2），核心模型是「不可变段 + 可替换根快照」。`Scorch` 结构体持有的关键字段是一张依赖图：`root *IndexSnapshot`（当前根，自带一个引用计数）、`rootLock sync.RWMutex`（只保护根指针交换）、`nextSnapshotEpoch`（单调递增的纪元号）、`eligibleForRemoval`（可安全删除的旧纪元列表）、`ineligibleForRemoval`（暂不可删的文件名集合）、`copyScheduled`（正在被在线拷贝的段文件与计数），以及四个通道 `introductions`/`persists`/`merges`/`introducerNotifier`。

一「段」由三样东西构成：`segment.Segment`（真正存倒排与存储字段的不透明对象，由 `SegmentPlugin` 实现，默认是 zapx 的 v17 插件）、一个删除位图 `*roaring.Bitmap`、以及一组缓存。`SegmentSnapshot` 就是这三者的组合，额外带 `id`（段编号）、`stats`（字段级统计）、`cachedDocs`/`cachedMeta`（按需装载的字段缓存）。`IndexSnapshot` 持有 `segment []*SegmentSnapshot` 与 `offsets []uint64`——`offsets` 让「全局文档号」能二分定位到「第几个段的第几个本地文档号」。

段的不可变性带来一个直接后果：**文档的全局编号不稳定**。写一次批，可能新增一个段、可能让某些旧文档号进删除位图，`offsets` 随之改变。所以 Scorch 用 `epoch` 给每个快照编号，用引用计数保证「正在被查询用的快照不会被释放」。

快照与引用计数是这套机制的第二根支柱。`IndexSnapshot` 有 `refs` 计数与 `parent *Scorch` 反向指针，`AddRef`/`DecRef` 成对出现；`Scorch.root` 自己持有 1 个引用，`Reader()` 每返回一次就多 1 个，查询结束 `Close` 时归还。计数归零时快照释放它持有的所有段引用。这让「读一个快照」变成一个纯内存动作：加读锁、取指针、加计数、放锁，全程不等任何写入。

`offsets` 数组承担了「全局文档号 → 段内文档号」的换算：第 i 个段覆盖的全局号区间是 `[offsets[i], offsets[i] + segment[i].Count())`。换根时 `running` 从 0 开始逐段累加 `Count()`，所以**只要段集合变了，后面所有段的全局号都会平移**——这是「段不可变、编号可变」的必然结果，也是为什么快照必须整体替换而不能局部修改。

## 怎么实现的
写路径的入口是 `Update`，但它只做一件事：`index.NewBatch()` 加一条 `Update` 然后转 `Batch`。真正的逻辑在 `Batch`：先 `isTrained` 检查（向量索引必须先训练完才能写入，未训练直接返回「index is not trained yet」），再把批里的文档逐个 `AddIDField` 后丢进 `analysisQueue` 并行分析——每个文档的回调里执行 `analyze(doc, s.setSpatialAnalyzerPlugin)` 然后把文档推进 `resultChan`；主协程按 `numUpdates` 收齐，累加 `TotAnalysisTime`。分析完成后调 `s.segPlugin.NewUsing(analysisResults, s.segmentConfig)` 造出一个内存段（同时拿到 `bufBytes` 计入 `newSegBufBytesAdded`），再交给 `prepareSegment`。

`prepareSegment` 是「乐观算陈旧集 + 阻塞等应用」的组合。它先建 `segmentIntroduction`（带 id、段、文档 id 列表、内部键值操作、`applied` 通道），非 unsafe 模式还会建一个带缓冲的 `persisted` 通道。然后在 `rootLock` 之外拿当前根快照，对每个现存段调 `seg.segment.DocNumbers(ids)` 算出「这批 id 在哪些段里已存在」的位图，存进 `introduction.obsoletes`——**这段计算是乐观的、在锁外做的**，是为省掉 introducer 里的重复工作。之后把它送进 `introductions` 通道，阻塞等 `applied`；若非 unsafe 模式再阻塞等 `persisted`。也就是说：一次 `Batch` 返回时，段已经换根并（默认）已落盘。

`introducerLoop` 是单一 goroutine 的事件循环，`select` 四个来源：`closeCh`（退出）、`introducerNotifier`（收集 `epochWatcher`）、`merges`（合并结果引入）、`introductions`（新段引入）、`persists`（落盘结果引入）。每轮末尾统一检查所有挂着的 watcher：`w.epoch < epochCurr` 就 `close(w.notifyCh)` 唤醒，否则留到下一轮。这就是「纪元通知」机制——不是条件变量，而是「拿纪元比大小 + 关通道」。

`introduceSegment` 构建新快照：遍历旧根的每个段，优先用 `next.obsoletes` 里乐观算好的位图，没有才现算 `DocNumbers`；把段包装成新的 `SegmentSnapshot` 并 `roaring.Or` 上旧的删除位图；若段实现 `segment.NestedSegment` 还要 `AddNestedDocuments` 把嵌套子文档一起标记删除。`LiveSize() == 0` 的段直接丢弃（若是 `PersistedSegment`，文件名进 `droppedSegmentFiles` 以解除删除禁令）；其余 `AddRef()` 并累加 `running` 写进 `offsets`。新段追加在末尾。内部键值 `internal` 逐键合并（新值为 nil 表示删除）。最后在 `rootLock.Lock()` 下交换 `s.root = newSnapshot`、`newSnapshot.epoch = s.nextSnapshotEpoch` 并自增，旧根 `DecRef()`。

`Reader()` 只调 `currentSnapshot()`：加读锁取根、`AddRef()`、放锁返回。所以查询侧拿到的是一个引用计数保护下的只读快照，与后续所有写入互不干扰——这是典型的 MVCC 式读写分离，只是没有事务号，只有纪元。

段实现本身走插件注册：`init()` 里 `ResetSegmentPlugins()` 后把 zapx 的 v11 到 v17 全部注册，v17 标为默认。`chooseSegmentPlugin` 按「类型名 + 版本号」两级查表，查不到时报出该类型支持的全部版本；`Scorch.Open` 若配置里强制了某版本就 `loadSegmentPlugin` 换掉默认插件。

## 关键取舍
**源码事实：** 删除从不改段文件，只在快照里维护 `roaring.Bitmap`；`SegmentSnapshot.Deleted()` 返回它，`DocNumbersLive()` 返回「全量减删除」的位图。**源码事实：** `Batch` 的默认行为是「段已落盘才返回」（`persisted` 通道），只有 `unsafeBatch` 或 path 为空（纯内存）才跳过等待。**源码事实：** `Scorch.Open` 里 `introducerLoop` 总是启动，而 `persisterLoop` 与 `mergerLoop` 只在 `!readOnly && path != ""` 时启动——只读打开与内存索引没有后台协程。**源码事实：** 陈旧位图在锁外乐观计算（`prepareSegment`），若这期间有新写入导致集合变化，`introduceSegment` 会退回现算路径。**源码事实：** `ErrClosed` 是包级 `fmt.Errorf("scorch closed")` 单例，用于区分「索引已关闭」这类正常退出。

**架构推论：** 「单 goroutine 换根 + 引用计数读快照」把并发复杂度收敛到一处：写侧串行、读侧无锁，代价是写吞吐受 introducer 单线程限制。

**架构推论：** 用「纪元比较 + 关通道」代替条件变量，让每个等待者只关心自己的目标纪元，不需要精确唤醒语义；代价是老纪元被跳过时只能靠下一轮补关。

**架构推论：** 段插件按「类型 + 版本」注册，允许同一索引里同时存在 v15 与 v17 的段（打开旧的、写新的），这是无停机升级的关键；代价是合并时必须挑同一个插件来重写。

**架构推论：** 乐观算陈旧位图是典型的「用冗余计算换锁持有时间」——算错了不致命，因为正确性由回退路径兜住。

**而有一处主核明显更强：删除与可见性的语义边界。** 主核 `engine/db/` 用 `xmin`/`xmax` 双事务号表达「这一版是否可见、是否被替换」，可见性判定与回收判定是两套独立规则，且能被 `VACUUM` 精确回收；Scorch 的删除只是一个位图，位图之外的「为什么删、谁删的、何时可回收」全都不存在，`eligibleForRemoval` 只是纪元列表。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `index/scorch/scorch.go` | `Scorch` | 段引擎主体：根快照、纪元、四个通道、可删集合 |
| `index/scorch/scorch.go` | `NewScorch` | 建实例：默认段插件、`nextSnapshotEpoch=1`、初始空根快照 |
| `index/scorch/scorch.go` | `Batch` | 并行分析 → 造内存段 → 引入 → 等落盘 |
| `index/scorch/scorch.go` | `Update` | 单文档写的薄封装，转成一条批 |
| `index/scorch/scorch.go` | `Reader` / `currentSnapshot` | 加锁取根 + `AddRef`，返回只读快照 |
| `index/scorch/scorch.go` | `AddEligibleForRemoval` | 登记可安全 GC 的旧纪元 |
| `index/scorch/introducer.go` | `introducerLoop` | 单 goroutine 事件循环，串行换根 |
| `index/scorch/introducer.go` | `introduceSegment` | 构建新快照：合并删除位图、重算 offsets、原子换根 |
| `index/scorch/introducer.go` | `segmentIntroduction` | 一次新段引入的载荷与完成通道 |
| `index/scorch/introducer.go` | `epochWatcher` | 「目标纪元 + 通知通道」的等待者 |
| `index/scorch/snapshot_segment.go` | `SegmentSnapshot` | 段 + 删除位图 + 缓存的三元组 |
| `index/scorch/snapshot_segment.go` | `LiveSize` | 全量字节减去删除文档的占用 |
| `index/scorch/snapshot_segment.go` | `DocNumbersLive` | 「全量减删除」的位图 |
| `index/scorch/snapshot_segment.go` | `VisitDocument` | 按本地文档号访问存储字段 |
| `index/scorch/segment_plugin.go` | `SegmentPlugin` | 段实现契约：New / Open / Merge 三族 |
| `index/scorch/segment_plugin.go` | `RegisterSegmentPlugin` | 按「类型 → 版本」两级登记，可指定默认 |
| `index/scorch/segment_plugin.go` | `chooseSegmentPlugin` | 两级查表，失败时报出支持的版本清单 |
| `index/scorch/segment_plugin.go` | `supportedSegmentPlugins` | 全局注册表：类型名 → 版本号 → 插件 |

## 参考
- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Scorch 设计说明](https://github.com/blevesearch/bleve/blob/master/docs/scorch.md)
- [zapx 段格式](https://github.com/blevesearch/zapx)
- [Roaring Bitmap 论文与实现](https://roaringbitmap.org/)

## 与主核 / AI 的关系
主核 `engine/db/` 的 MVCC 与 Scorch 的段快照解决同一个问题——「读不阻塞写」——但取舍完全不同：主核在行级用双事务号做可见性，Scorch 在段级用位图做可见性。

**其一，版本号粒度决定回收能力。** 主核能精确回答「哪个版本的哪一行已死、可以被 VACUUM 回收」，因为它把 `xmin`/`xmax` 写进了 tuple；Scorch 只知道「这个本地文档号被删了」，不知道是谁删的、什么时候删的。**做 agent 记忆版本管理时，务必在记录级写版本号，而不是在集合级维护一个删除集合**，否则永远做不了「保留最近 N 个版本」这类策略。

**其二，单写者换根是最省心的并发模型。** introducer 单 goroutine 串行换根，读侧只需引用计数。这个模式可以直接搬到 agent 的工具注册表、索引缓存、上下文快照上：**所有会改变「可见集合」的写入走一个串行通道，读者拿引用计数快照**。

**其三，纪元比条件变量好推理。** 用「目标纪元 < 当前纪元就唤醒」的判断代替精确唤醒，让逻辑无状态、可重放；代价是可能多等一轮。agent 的批处理流水线同样适用：**用序号判断进度，而不是用信号量协调每一步**。

**其四，插件按「类型 + 版本」注册是无停机升级的通用解法。** 老段用老插件读、新段用新插件写，合并时统一重写。**agent 的工具协议、提示模板、状态 schema 都应带显式版本号并允许并存**，而不是强制全局升级。

**其五，乐观计算 + 回退路径是低风险优化。** 陈旧位图在锁外算、算错就现算，正确性由回退兜底。**在 agent 里做「预取/预计算/预判」时，必须同时留一条不用预计算结果的正确路径**，否则任何竞态都会变成错误结果。
