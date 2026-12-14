---
project: weaviate
feature: segment-group-multiread
title: SegmentGroup 段组：多段并查、最新版本裁决与一致性视图
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/segment_group.go
    symbols: [SegmentGroup, segments, maintenanceLock, newSegmentGroup, getConsistentViewOfSegments, getWithSegmentList, existsWithSegmentListUpTo, getBySecondaryWithSegmentList, addInitializedSegment, makeExistsOn, segmentsAwaitingDrop]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Bucket, disk, getWithConsistentView, getFromSegmentGroup, GetConsistentView, getBySecondaryFromSegmentGroup]
  - path: adapters/repos/db/lsmkv/segment_replace_strategy.go
    symbols: [get, getBySecondary, exists]
  - path: adapters/repos/db/lsmkv/segment.go
    symbols: [getLevel, incRef, decRef, getPath]
  - path: adapters/repos/db/lsmkv/segment_group_compaction.go
    symbols: [addSegmentsToAwaitingDrop, waitForReferenceCountToReachZero, compactOnce]
  - path: entities/lsmkv/errors.go
    symbols: [NotFound, Deleted, ErrDeleted, IsNotFound, IsDeleted, IsDeletedOrNotFound]
---

# SegmentGroup 段组：多段并查、最新版本裁决与一致性视图

## 先讲个场景

前一页讲过一份段文件是不可变的：写出去就不再改动，删除和覆盖都只往更新的段里追加新版本。这就留下一个必须回答的问题——同一个键现在散落在好几个段里，旧段有旧值，新段有新值，甚至还有一条墓碑，读者按键查一次，到底该拿哪一份？

更麻烦的是并发。查询正在跨段扫描的时候，后台压缩可能正好把几段合并成一段、把老段从磁盘上删掉。如果读者手上还攥着老段的 mmap 切片，删除就会踩到已经 unmap 的内存。段组（SegmentGroup）就是为这两个问题而生的：它把「一个桶名下所有段」收进一个数组，按从新到旧的顺序逐个查、第一个命中即返回，从而天然实现「最新版本优先」；又用一把读写锁加引用计数，保证一次读看到的段集合在整个查询期间稳定不被换掉。

这一页把段组讲清楚：它如何持有段、如何跨段裁决版本、墓碑与未命中如何短路、一致性视图与引用计数怎么防止读到一半段被删除，以及为什么「删一个段」这件事必须经段组统一协调。

<figure class="wiki-viz" data-viz="weaviate-seggroup-holds" data-kind="graph-relate" data-title="段组持有多个段、桶只认段组的持有关系图"></figure>

## 一句话职责

`SegmentGroup` 持有一个桶的全部不可变段并按从新到旧排列，读路径通过 `getConsistentViewOfSegments` 在 `maintenanceLock` 读锁下复制段切片并逐段 `incRef` 固定住集合，再由 `getWithSegmentList` 从最新段往最老段逐个 `segment.get`，命中值立即返回、命中墓碑返回 `Deleted`、未命中就继续下一段——用「倒序查找 + 首次命中即停」这一条规则同时完成了版本裁决与多段并查。

## 机制是什么

### 最新版本优先：倒序遍历 + 首次命中即停

`getWithSegmentList` 的循环这样写：`for i := len(segments) - 1; i >= 0; i--`。注释直接点明意图——「start with latest and exit as soon as something is found, thus making sure the latest takes presence」。段在 `sg.segments` 里按时间从老到新追加，`add` 与 `addInitializedSegment` 都是 `append`，所以数组尾部就是最新段。倒着走、第一个非零结果立即返回，等于用遍历顺序表达了「新值盖旧值」的语义，不需要比较时间戳、不需要维护版本表。

这个裁决是三段式的：`segment.get` 返回 `nil` 错误说明命中了真实值，立刻返回；返回 `Deleted`（墓碑）说明这个键已经被删除，也立刻返回、不再看更老的段；返回 `NotFound` 说明这一段没有这个键，继续往下一段找。三种结果穷尽了所有可能，`getWithSegmentList` 的分支就是把它们翻译成「返回 / 短路 / 继续」。

### 段组是桶的唯一磁盘入口

`Bucket` 结构体里有一个 `disk *SegmentGroup` 字段。桶的 `getWithConsistentView` 先查所有内存表（`viewMemtables`），内存表都 `NotFound` 了才调 `getFromSegmentGroup` 落到段组；`getBySecondaryFromSegmentGroup` 走二级索引也是同一入口。也就是说，桶自己不知道段文件或段合并的细节，它只认段组这一个「磁盘视图提供者」。段组把 N 个段伪装成一个逻辑上统一的键值空间，桶对上只看到「查这个键」一个动作。

这种分层让读路径的职责很干净：内存表负责最新写入，段组负责已经刷盘的不可变部分，桶只负责把两层按新旧拼起来。前一页讲的段级布隆过滤器与稀疏索引藏在段组内部，桶根本不用知道。

### 一致性视图：读锁下复制 + 引用计数

并发安全靠 `getConsistentViewOfSegments`：它在 `sg.maintenanceLock.RLock()` 下把 `sg.segments` 复制一份，并在锁内对每个段 `incRef`。因为压缩要拿写锁才能换段，读锁保证了「复制期间集合不会被换掉」；`incRef` 则把保护从「锁持有的瞬间」延长到「整个查询期间」——即便读锁已经释放、压缩把老段从数组里摘掉，引用计数没归零，压缩也不能真正删除这段。查询结束时调用返回的 `release` 闭包逐段 `decRef`。

函数里还有一个防御性细节：若某个懒加载段在 `incRef` 时 panic，延迟函数会把已经 `incRef` 的前缀 `decRef` 回去，避免引用泄漏让 shutdown 永远等不到计数归零。这是「失败路径也要把账平掉」的工程纪律。

### 墓碑是短路信号，不是要跳过继续找

`IsDeleted(err)` 为真时 `getWithSegmentList` 直接返回错误给上层，不继续查更老段。语义是：最新一段说这个键被删了，那更老段里的旧值就不再算数——即使旧值还在磁盘上。墓碑在新段中的位置靠 `getLevel` 与段的新旧顺序保证。`Bucket.Get` 会把 `Deleted` 归一成 `(nil, nil)`（对外就是「不存在」），而 `GetErrDeleted` 保留原始错误给需要区分「删过」和「从来没有」的调用方。

<figure class="wiki-viz" data-viz="weaviate-seggroup-read-trace" data-kind="trace-path" data-title="一次读跨段查找并取最新版本的逐段轨迹"></figure>

### 未命中与空段：每段的摘要让跳过变得便宜

当 `segment.get` 返回 `NotFound`，段组只是继续下一段。这个「跳过」之所以便宜，是因为每段内部先过布隆过滤器：键若不在，一次内存里的 `Test` 就把这段否掉，根本不碰磁盘索引；即使布隆说「可能存在」，还有稀疏索引 `GetOffsets` 做精确 O(log n) 跳读。所以「段内没有这个键」的判定代价很低，跨段并查不会退化成每段全表扫描。这里要澄清一个常见误读：段组本身并不维护一张「每段键区间表」，`sg.segments` 只是段指针数组；真正承担快速预筛职责的是每段自带的布隆过滤器与稀疏索引——它们是段级摘要，而非段组级区间索引。

## 数据结构长什么样

### `SegmentGroup` 的字段分组

`SegmentGroup` 的字段可以分四组看。第一组是段集合与生命周期：`segments []Segment`、`segmentsAwaitingDrop`（已合并待删的段及其时间戳）、`deleteMarkerCounter`（生成删除标记的唯一时间戳后缀）、`refCount` 由段自己持有。第二组是并发控制：`maintenanceLock sync.RWMutex`——普通读拿读锁，改段集合拿写锁。第三组是策略与配置：`strategy`、`keepTombstones`、`useBloomFilter`、`enableChecksumValidation`、`maxSegmentSize` 等，这些来自桶并决定段怎么打开、读时怎么解释。第四组是后台维护与统计：`compactionCallbackCtrl`、`lastCompactionCall`、`segmentCleaner`、`metrics`、`averagePropLength`。

### 段是有序的：从老到新追加

`add` 与 `addInitializedSegment` 都用 `append` 把新段放到数组末尾。这与倒序查找互为镜像：写入侧永远往尾巴加最新段，读取侧永远从尾巴开始找。数组顺序就是时间顺序，也就是版本优先级顺序。压缩替换段时用位置索引并配合 `segmentAtPositionHasID` 复核——它在 `RLock` 下检查「这个位置上的段还是不是我以为的那个 id」，防止位置被换掉后错删段。

### `release` 闭包：把一致性视图变成可交付的值

`getConsistentViewOfSegments` 返回的第二个值是一个闭包，内容是遍历复制出来的段切片逐个 `decRef`。调用方拿到 `(segments, release)` 后必须 `defer release()`。这个「拿视图 + 释放视图」的成对契约，是把「读锁内的快照」安全延伸到「锁外的整个查询」的关键；没有它，段副本在查询期间就可能被合并删除。

### 错误哨兵：三种「没有」要分清

`entities/lsmkv/errors.go` 定义 `NotFound = errors.New("not found")` 与 `Deleted = errors.New("deleted")`，`ErrDeleted` 带删除时间并 `Unwrap` 到 `Deleted`。判定函数 `IsNotFound`、`IsDeleted`、`IsDeletedOrNotFound` 对裸哨兵和包装错误都做识别。段组代码反复强调：读错误绝不能当成「不存在」吞掉——`existsWithSegmentListUpTo` 遇到非 `Deleted`/`NotFound` 的错误会包装上抛。把「查询出错」误判成「键不存在」会让上层静默返回错误答案，这是存储层最要命的一类 bug。

### 慢探测日志：只对超过 100ms 的段计时

段组带 `logSlowSegmentProbe`，在 debug 级别开启且单段探测超过 100ms 时记一条日志，标明段位置与动作（`lsm_segment_group_get_individual_segment` / `lsm_segment_group_exists_individual_segment`）。`levelEnabled` 先判断日志级别是否启用，没启用就跳过 `time.Now()`，把计时开销压到零。这体现了「可观测性也要算成本」的思路：正常路径几乎没有额外负担，出问题时才留下线索。

### 段组自身是配置的载体

`newSegmentGroup` 从 `sgConfig` 接收一长串开关：`mmapContents` 决定段是否走内存映射、`useBloomFilter` 决定读时是否先用布隆否掉、`keepTombstones` 决定合并时墓碑是否保留、`enableChecksumValidation` 决定段加载与合并写是否带校验、`maxSegmentSize` 限制配对合并后的段大小。这些开关来自上层桶，段组把它们传给 `newSegment` 与压缩器。换句话说，段组不仅持有段，还持有「怎么打开段、怎么合并段」的全部策略——这也是删段必须经它协调的另一个原因：只有它知道这次合并是否允许丢墓碑、新段该写什么版本头。

### 待删列表与删除标记

`segmentsAwaitingDrop` 里的每项带一个时间戳：段从活跃数组摘下后不会立刻 `os.Remove`，而是先挂在这里等引用归零。`deleteMarkerCounter` 用毫秒时间戳作起点递增，给待删段生成形如 `segment-xxx.db.<stamp>.deleteme` 的唯一后缀——带这个后缀的段在启动挂载循环里会被删除而不是打开，保证「合并中断」不会留下半删段被误读。这套结构与引用计数配合，才让「段不可变但生命周期可变」落地。

## 怎么实现的

### 第一步：桶把读请求交给段组

一次 Replace 桶的 `Get(key)` 从 `Bucket.getWithConsistentView` 开始。它先 `GetConsistentView()` 固定住桶的活跃内存表与磁盘段组，然后遍历 `viewMemtables(view)` 逐个 `getFromMemtable`：命中值直接返回；命中墓碑直接返回 `Deleted`；只有全部 `NotFound` 才走 `getFromSegmentGroup(key, view.Disk)`。这里的 `view.Disk` 就是段组的一致视图。桶这一层把「内存最新、磁盘较旧」的次序写死在代码顺序里，与段组内部的「新段优先」形成两级新旧裁决。

### 第二步：段组取一致性段视图

`getFromSegmentGroup` 调用段组的 `getConsistentViewOfSegments`。它在 `maintenanceLock.RLock()` 下复制 `sg.segments`，然后逐段 `incRef`。`incRef`/`decRef` 作用在段的 `refCount` 上，是原子的。复制发生在读锁内，保证压缩拿写锁时不会与它交叉；`incRef` 让段在锁外依然存活。返回的 `release` 闭包由调用方 `defer`，覆盖整个跨段查找过程。若中途某个懒加载段加载失败 panic，延迟函数按 `taken` 计数回滚已加的引用，防止 shutdown 卡死。

### 第三步：倒序遍历，逐段调用 segment.get

有了段列表，`getWithSegmentList` 先 `CheckExpectedStrategy(sg.strategy, StrategyReplace)` 确认这是替换策略桶——段组的并查语义绑定 Replace 策略，集合或映射桶走各自的 `getCollection`/`roaringSetGet`。确认后从 `len(segments)-1` 递减到 0，对每个段调 `segments[i].get(key)`。若开了 debug 级计时，包一层 `logSlowSegmentProbe`。这是整个「多段并查」的骨架：一个循环，一段一次调用，没有并发扇出——顺序本身就是裁决规则。

### 第四步：段内布隆与索引的快速否掉

每个 `segment.get`（在 `segment_replace_strategy.go`）先用 `s.bloomFilter.Test(key)`：若为假且 `useBloomFilter` 开启，立刻返回 `NotFound`，这次段访问连索引都没碰。若布隆说可能存在，才 `s.index.GetOffsets(key)` 在稀疏索引里下降到载荷 `[start,end)`；索引返回 `NotFound` 就转成段级 `NotFound`，其他错误交给 `reportIndexErr`。命中后 `make([]byte, end-start)` 复制一份、`copyNode` 填入、`replaceStratParseData` 解析出值。段组看到的只是这三态结果，不需要知道段内发生了什么。

### 第五步：三种结果的分支裁决

`getWithSegmentList` 对每个段结果做三路判断：`err == nil` → 返回值，`return v, nil`；`lsmkv.IsDeleted(err)` → `return nil, err`，把墓碑短路给上层；`!lsmkv.IsNotFound(err)` → 说明是真正的错误（如索引损坏），包装成 `SegmentGroup::getWithSegmentList() "<path>": <err>` 上抛；只有 `IsNotFound` 为真才 `continue` 到下一段。循环正常走完说明所有段都没有，返回 `lsmkv.NotFound`。这段分支是「版本裁决」的全部实现，没有额外的版本比较逻辑。

### 第六步：exists 快路径不读载荷

很多查询只想知道键在不在（比如过滤、去重），不需要值。`existsWithSegmentList` 委托 `existsWithSegmentListUpTo(key, segIdx, segments)`，从最新段倒序调 `segments[i].exists(key)`，同样「命中即返回、墓碑短路、NotFound 继续」。`segment.exists` 只走布隆与索引存在性判断，不做 `copyNode` 与值解析，省掉一次内存复制。这就是段组提供的第二条并查路径：语义相同、代价更低。

### 第七步：二级索引并查多返回一个位置

`getBySecondaryWithSegmentList(pos, key, buffer, segments)` 是二级键查询的段组版本：倒序调 `segments[i].getBySecondary(pos, key, buffer)`，命中时除了值还返回主键、二级键与命中的段序号。它同样处理墓碑与 `NotFound`。因为同一个二级键可能指向多个对象，这条路径的「首次命中即停」是针对单个二级键条目，语义与主键查询一致——新段里的二级键条目盖住老段。

### 第八步：段集合变更都经段组与引用计数

新增段走 `add` 或 `addInitializedSegment`，它们在 `maintenanceLock.Lock()` 下 `append` 到 `sg.segments` 并更新指标。压缩替换段时，`compactOnce` 完成后调 `waitForReferenceCountToReachZero` 等老段引用归零，再把它们 `addSegmentsToAwaitingDrop` 挂进待删列表——这正是「删一个段要经段组统一协调」的落点：段组是唯一知道谁还在读这些段的地方，只有它能判断何时安全删除。`segmentAtPositionHasID` 在位置交换前复核 id，防止并发换段导致错删。至此，「读时固定集合、写时等引用归零、删除经段组」形成闭环。

### 第九步：把一次读的链路串起来

完整链路是：桶 `Get` → `GetConsistentView` 固定视图 → 内存表逐个查（墓碑/命中短路）→ 段组 `getConsistentViewOfSegments`（读锁复制 + `incRef`）→ 倒序 `segment.get`（布隆否掉 → 索引定位 → 复制 → 解析）→ 三路分支裁决 → `defer release()` 逐段 `decRef`。每一步都有明确的所有权边界：段组保证集合稳定，段保证值复制后脱离 mmap，桶保证内存与磁盘的新旧次序。读路径无全局锁，却能在并发压缩下返回正确的最新版本。

<figure class="wiki-viz" data-viz="weaviate-seggroup-skip-flow" data-kind="flow-chart" data-title="跨段查找中命中值、命中墓碑、段内未命中与真错误的分叉流程"></figure>

## 一次操作里数据怎么变

以 Replace 桶查 `Get(k)`、磁盘上有三段 s1（老）、s2、s3（新），且 k 在 s1 与 s3 都有值、s3 里是被删除的墓碑为例，只看段集合、引用计数与返回：

| 步 | 动作 | 状态 | 结果 |
|---|---|---|---|
| 0 | `getWithConsistentView` 查内存表 | 全部 `NotFound` | 转段组 |
| 1 | `getConsistentViewOfSegments` 读锁复制 | `segments=[s1,s2,s3]`，各 `incRef` | 集合固定 |
| 2 | `s3.get(k)`（最新段） | 段内命中墓碑 | 返回 `Deleted` |
| 3 | 三路分支：`IsDeleted` 为真 | 不再查 s2/s1 | 返回删除信号 |
| 4 | `release()` | 三段各自 `decRef` | 引用归零 |
| 5 | 桶 `Get` 归一 | `Deleted` → `(nil,nil)` | 上层看到「不存在」 |

若第 2 步 s3 返回的是 `NotFound`（比如 k 只在 s1 里），则走另一条轨迹：s3 未命中 → 继续 s2 未命中 → s1 命中真实值 → 返回 v。倒序遍历保证了 s1 的旧值在没有更新版本时依然能被找到，而一旦 s3 有墓碑，旧值就被屏蔽。两种轨迹的差别只在第 2 步段内返回什么，裁决规则完全一致。

`getBySecondary` 的轨迹多一个维度：它除了值还要返回主键、二级键和命中段的序号。段组版本 `getBySecondaryWithSegmentList` 同样倒序遍历，但一个二级键在新段里可能有多个条目，命中判定针对「这一条二级键记录」而不是整个键空间。调用方传入 `buffer` 复用缓冲，避免在高频二级键查询里反复分配——这是热路径上的优化，与正确性无关。

`exists` 快路径则把整条轨迹缩短一半：它只问「在不在」，段内 `exists` 走布隆与索引的存在性判断，不做 `copyNode` 与值解析。所以同一组段、同一个键，`Get` 会复制载荷、`Exists` 不复制；后者用于过滤与去重这类只关心存在性的场景，省掉的是第 4 步的复制与解析开销。

引用计数的变化同样可核对：第 1 步三段各加一，第 4 步各减一。若此刻压缩正等 s1 的引用归零，只有这次查询 `release` 之后 s1 才真正进入 `segmentsAwaitingDrop` 并被删除。这就是「读的时候段不会被删」的物理保证——不是靠一把大锁把查询整个罩住，而是靠每段独立的引用计数。

## 关键取舍

### 取舍一：顺序即裁决，而非版本表

用「段按新旧排列 + 倒序首次命中」表达最新版本，省掉一张版本表与时间戳比较。**用「遍历顺序」换掉了「显式版本元数据」**——简单、无额外存储，但正确性完全依赖「段数组顺序 = 时间顺序」这一不变式，所以 `add` 必须永远 `append`，位置交换必须复核 id。

### 取舍二：串行逐段，而非并发扇出

跨段查找是顺序循环，不并发查所有段。**用「简单顺序 + 最新段早停」换掉了「并发查询的延迟收益」**——因为最新段往往命中率最高，倒序早停让大多数查询只碰一两个段，并发反而增加协调成本与布隆过滤器重复加载。

### 取舍三：读锁快照 + 引用计数，而非全程持锁

读只在复制段集合那一刻拿读锁，之后靠 `incRef` 保护段存活。**用「快照 + 引用计数」换掉了「全程持读锁阻塞压缩」**——压缩不必等慢查询结束，代价是每个查询要正确地 `defer release()`，漏一次就会让段无法删除、内存泄漏。

### 取舍四：墓碑短路而非继续回溯

最新段命中墓碑立即返回，不查更老段。**用「删除即时生效」换掉了「回溯旧值的可能性」**——旧值在磁盘上还留着，但逻辑上已经不算数，空间回收推迟到合并。这是 LSM  Delete 语义的标配。

## 边界与常见误解

**误解一：以为段组维护一张每段键区间表。** 没有。`sg.segments` 只是段指针数组，快速预筛靠每段自己的布隆过滤器与稀疏索引，段组级并没有区间摘要。

**误解二：以为查一个键会并发查所有段。** 不是。`getWithSegmentList` 是倒序串行循环，命中即停，最新段通常一两次就返回。

**误解三：以为墓碑会继续往下找旧值。** 不会。`IsDeleted` 为真立即返回，旧值被屏蔽；区分「删过」与「从来没有」要用 `GetErrDeleted` 保留原始 `Deleted` 错误。

**误解四：以为读取全程持有 `maintenanceLock`。** 只在复制段集合时拿读锁，之后靠 `incRef`。调用方必须 `defer release()`，否则段引用不归零、无法删除。

**误解五：以为 `NotFound` 和查询出错是一回事。** 完全不是。段组遇到非 `NotFound`/`Deleted` 的错误会包装上抛，把错误当「不存在」会静默返回错误答案。

**误解六：以为段组只服务 Replace 桶。** 主键并查绑定 Replace；集合桶走 `getCollection`，位图桶走 `roaringSetGet`，各有自己的多段合并逻辑，别混为一谈。

**误解七：以为段删除是即时的。** 压缩后先 `waitForReferenceCountToReachZero` 等引用归零，再 `addSegmentsToAwaitingDrop` 挂起，最后才真正删——段组是唯一能做这个判断的地方。

**误解八：以为 `getLevel` 决定版本新旧。** 新旧由段在数组里的位置决定；`getLevel` 服务于压缩挑选配对与层级，不是读路径的版本号。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/segment_group.go` | `SegmentGroup` / `segments` | 段集合持有与新旧排序 |
| `adapters/repos/db/lsmkv/segment_group.go` | `getConsistentViewOfSegments` / `maintenanceLock` | 读锁复制 + 引用固定的一致性视图 |
| `adapters/repos/db/lsmkv/segment_group.go` | `getWithSegmentList` / `existsWithSegmentListUpTo` | 倒序并查与三路裁决 |
| `adapters/repos/db/lsmkv/bucket.go` | `getWithConsistentView` / `getFromSegmentGroup` | 桶把磁盘读交给段组 |
| `adapters/repos/db/lsmkv/segment_replace_strategy.go` | `get` / `getBySecondary` | 段内布隆否掉与载荷复制 |
| `adapters/repos/db/lsmkv/segment.go` | `getLevel` / `incRef` / `decRef` | 段层级与引用计数 |
| `adapters/repos/db/lsmkv/segment_group_compaction.go` | `waitForReferenceCountToReachZero` / `addSegmentsToAwaitingDrop` | 压缩后按引用删段 |
| `entities/lsmkv/errors.go` | `NotFound` / `Deleted` / `IsDeletedOrNotFound` | 三态错误的哨兵与判定 |

## 参考

- [Weaviate 官方仓库：lsmkv segment_group.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/segment_group.go)：段并查、一致性视图与删除协调的全部源码。
- [Weaviate 文档：存储架构](https://docs.weaviate.io/weaviate/architecture/storage)：不可变段与多段读的对外说明。
- [LSM-tree 论文](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：多版本与读放大的理论基础。
- [RocksDB Wiki：Leveled Compaction](https://github.com/facebook/rocksdb/wiki/Leveled-Compaction)：段层级与版本裁决的工程对照。

## 与主核 / AI 的关系

主核 `engine/db/` 的 MVCC 用版本链与快照时间戳裁决「哪个版本可见」，Weaviate 段组用「段顺序 + 首次命中」裁决。对照这一页，五条工程启示：

1. **顺序可以是一种廉价的裁决机制。** 把版本新旧编码进数组顺序，比维护显式版本表简单得多——但必须把「顺序不变式」写进写入路径并加复核。
2. **一致性视图要覆盖整个查询生命周期。** `RLock` 复制 + `incRef` 把「锁内快照」延伸到「锁外查询」，比全程持锁更利于并发，但要求调用方严格成对 `release`。
3. **删除是逻辑信号，空间回收要等安全点。** 墓碑短路读、引用归零才删段，把「即时生效」与「延迟回收」分开——长任务系统里删除标记与物理清理也应如此解耦。
4. **三态错误要分清。** 「不存在」「已删除」「查询出错」混为一谈会静默产出错误答案，agent 检索尤其不能把故障当成空结果。
5. **对 AI 工程：记忆的多版本检索可借鉴这套裁决。** 同一事实的多条写入按新旧排列、最新命中即停、逻辑删除短路，比布满时间戳的冲突解决更可控；但要把「顺序即真相」的不变式显式化，防止并发写入打乱顺序。
