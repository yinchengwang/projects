---
project: weaviate
feature: segment-group-compaction
title: 多段合并：候选段挑选、有序归并归并排序与墓碑清理
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/segment_group_compaction.go
    symbols: [findCompactionCandidates, compactOnce, compactOnceAbortable, isSimilarSegmentSizes, compactionFitsSizeLimit, watchAbort, preinitializeNewSegment, addSegmentsToAwaitingDrop, waitForReferenceCountToReachZero, newSegmentReplacer, switchOnDisk, switchInMemory, recordCompactionEditOps]
  - path: adapters/repos/db/lsmkv/compactor_replace.go
    symbols: [compactorReplace, newCompactorReplace, do, writeKeys, writeIndividualNode, writeIndexes, accumulateIndexSizes, cleanupTombstones, valueTransformer, arena]
  - path: adapters/repos/db/lsmkv/segment_group.go
    symbols: [SegmentGroup, segments, segmentsAwaitingDrop, keepLevelCompaction, compactLeftOverSegments]
  - path: adapters/repos/db/compactor/compactor.go
    symbols: [AbortCheckEveryN, WriteHeader]
  - path: entities/lsmkv/errors.go
    symbols: [Deleted, IsDeleted, NotFound]
---

# 多段合并：候选段挑选、有序归并归并排序与墓碑清理

## 先讲个场景

一个桶写得越久，磁盘上的段就越多。每一次 memtable 刷盘都新增一个段，每一次 WAL 恢复刷盘又新增一个段。上一页讲过，读一个键要跨所有段倒序查找，前一段 `NotFound` 才看后一段。段数从 3 涨到 30、涨到 300 时，一个「查不到」的键就要挨个布隆探测几十上百次——这就是读放大。更糟的是空间：同一个对象被更新了十次，十个段里各躺着一份旧值；删掉一个对象，旧值还在盘上，只多了一条墓碑。段本身不可变，谁也不会去原地抹掉旧字节。

多段合并（compaction）就是回收这笔债的机制：后台定期挑出几个相邻的小段，把它们的有序键流归并排序写成一个更大的新段；归并过程中，同一个键的多个版本只保留最新一份，墓碑一旦确认下面没有更老的值就顺手丢弃。合并完把新段换进段组、把老段挂起等引用归零再删。读放大与空间占用的两个指标同时下降，代价是一次写放大——同样的字节被重写了一遍。

这一页把合并讲透：怎么挑出该合哪几段、归并排序如何决定同键保留谁、墓碑在什么条件下才敢丢、以及整件事怎么在不打断并发读的前提下原子切换。

<figure class="wiki-viz" data-viz="weaviate-compaction-merge-machine" data-kind="step-machine" data-title="两段有序键流归并成一段、旧版本与墓碑被丢弃的推进过程"></figure>

## 一句话职责

`compactOnce`/`compactOnceAbortable` 由 `findCompactionCandidates` 挑出一对相邻同层级且尺寸合规的段，按策略调对应 compactor（Replace 走 `compactorReplace.writeKeys` 双游标归并）把所有键有序写出成一个新段，在归并里丢弃被新版本盖住的旧值与满足 `cleanupTombstones` 条件的墓碑，最后经 `switchOnDisk`/`switchInMemory` 原子换段并 `addSegmentsToAwaitingDrop` 等引用归零删除老段——用一次写放大同时降低读放大与空间占用。

## 机制是什么

### 读放大与空间放大：合并要同时还两笔债

LSM 的写入很快，因为写只进内存表与 WAL、刷盘是顺序追加。但这份「写友好」是以读与空间为代价的。读放大指一次查询可能要探测很多段——每段都有布隆过滤器兜底，但段数多了，`Test` 调用次数本身就线性增长。空间放大指一个对象的历史版本与墓碑尸体都还占着盘。两者同源：段不可变导致旧数据不能原地删除，只能靠「写一份新的、删掉旧的」来收敛。

合并的动作恰好同时命中两个目标：把 N 个小段合成 1 个大段，段数下降 → 读探测次数下降；归并时只写最新版本、丢掉墓碑 → 空间下降。但合并不是免费的：要读出老段的全部键、排序、再写一遍新段，这是写放大。所以合并策略的核心是在「读/空间收益」与「写放大成本」之间找平衡——这解释了为什么它不全段一起合，而是挑相邻小段。

### 两两相邻合并：为什么不是全段一起合

`findCompactionCandidates` 返回一对位置 `pair []int` 和一个新层级 `level uint16`。它不是把所有段排序后整体重写，而是从最新段往老段扫描，找相邻两个层级相同、尺寸合规的段。层级（level）是本仓的一种合并代数：新刷出的段 level 0，两个 level 0 合成 level 1，两个 level 1 合成 level 2……越大表示被合并过的次数越多、通常也越大。只有同层的相邻段才配对，等价于经典 LSM 的「同层两两归并」。

这个策略的好处是写放大可控：一次只碰两段，合并任务粒度小、可中断、内存占用有上限；活跃的、正在被高频查询的最新小段可以频繁合并，而已经很大的老段不必反复重写。注释里明确「newest segments are prioritized, loop in reverse order」——从数组尾部往前找，优先合并最新的相邻对。

### 墓碑清理的条件：只有最老段参与时才敢丢

墓碑（tombstone）表示「这个键已删除」，它的作用是屏蔽更老段里的旧值。合并时能不能把墓碑丢掉，取决于是否还有更老的段可能藏着旧值。`compactOnceAbortable` 里的判定是 `cleanupTombstones := !sg.keepTombstones && pair[0] == 0`——只有参与合并的左段位置是 0（最老段）时才清理墓碑。因为最老段下面再没有段了，墓碑已经没有需要屏蔽的对象，此时丢掉墓碑与它覆盖的旧值是安全的。

如果合并的是中间两层（pair[0] > 0），下面还有更老段，墓碑必须保留——否则更老段的旧值会「复活」重新可见。这条条件把「墓碑能否清理」和「段在数组中的位置」绑定，是整页最关键的边界之一。`compactorReplace` 结构体的注释也写明了：`c1` 总是较老段，冲突时 `c2`（较新段）胜出——Replace 语义由游标顺序保证。

### 归并排序：两个有序游标线性合并

每个段内部按键有序排列（这是段格式保证的）。`compactorReplace.writeKeys` 持有两个游标 `c1`（老段）与 `c2`（新段），各调 `first()` 拿首节点，然后进入循环：比较 `key1` 与 `key2`，小的先写出并推进那个游标；相等时两个都推进，但只写 `res2`（新段）的值；`key1 == nil && key2 == nil` 时循环结束。这是标准的二路归并，时间复杂度 O(N+M)，不需要在内存里对全量键排序——因为输入本来就有序。

「相等键只写新段」这一条就是版本裁决：`c2` 是较新段，它的值盖住 `c1` 的旧值。若新段该键恰好是墓碑且 `cleanupTombstones` 为真，连墓碑都不写——`if !(c.cleanupTombstones && lsmkv.IsDeleted(err2))` 这个条件在三个分支里都出现，是墓碑清理的实际落点。于是归并一趟同时完成了「排序」「去重」「删墓碑」三件事。

### 可中断：长时间合并要能被叫停

合并可能扫过几百万个键，跑很久。`compactOnceAbortable` 接一个 `shouldAbort cyclemanager.ShouldAbortCallback`，用 `watchAbort` 把它桥接成 context 取消；`compactorReplace.writeKeys` 每处理 `compactor.AbortCheckEveryN` 个键就检查一次 `ctx.Err()`。取消返回 `context.Canceled`/`DeadlineExceeded` 时 `runCompactor` 把它翻译成 `aborted=true, err=nil`——上层据此安静退出，不记失败指标。这让集群关闭、分片卸载等场景能及时停掉在途合并，而不是干等它跑完。

### 原子切换：先写 tmp，再换盘，再换内存，最后删老段

合并绝不在原地改老段。流程是：创建 `segment-<id1>_<id2>.db.tmp`，游标归并写满，`f.Sync()` + `f.Close()`，用 `preinitializeNewSegment` 打开这个 tmp 段做预校验，再 `newSegmentReplacer(...).switchOnDisk()` 完成磁盘上的换段（此处把 `discardNewSegment` 置 false，表示新文件可以保留），`switchInMemory()` 在内存中把老段换成新段，最后 `addSegmentsToAwaitingDrop(oldLeft, oldRight)` 挂起老段等引用归零。任何一步失败，延迟函数会用 `discardSegmentFile` 删掉 tmp，不留半截文件给启动时的挂载逻辑。

<figure class="wiki-viz" data-viz="weaviate-compaction-candidate-flow" data-kind="flow-chart" data-title="挑选哪两个相邻段参与本次合并的分叉判定流程"></figure>

## 数据结构长什么样

### `compactorReplace` 的两个游标与缓冲区

`compactorReplace` 持有 `c1, c2 *segmentCursorReplaceReusable`——两个可复用的段游标，`c1` 恒为较老段、`c2` 恒为较新段。它有 `currentLevel uint16`（合并后新段的层级）、`cleanupTombstones bool`（是否清墓碑）、`secondaryIndexCount uint16`（二级索引数）、`w io.WriteSeeker` 与 `bufw compactor.Writer`（输出）、`mw *compactor.MemoryWriter`（可选的内存写入器）、`arena keyArena`（键字节的稳定副本池）、`writeBuf [9]byte`（复用的写缓冲）、`primaryIndexSize`/`secIndexSizes`（预计算的索引大小）、`valueTransformer`（可选的值改写器）。这一堆字段的共同目标是：归并热路径上尽量零分配、一次扫描算完索引大小。

### `arena` 为什么必须存在

可复用游标每次 `next()` 都会复用内部缓冲，所以 `ki.Key`/`ki.SecondaryKeys` 若直接指向游标缓冲，下一次迭代就被覆盖，攒在 `kis` 切片里的键全部损坏。`writeIndividualNode` 用 `c.arena.CopyKey(key)` 把键字节拷进稳定内存再存进 `kis`。而 value 不拷——因为它被同步写进 `bufio.Writer`，`Write` 返回前已经把字节复制到内部缓冲，游标缓冲可以安全复用。这个「键要拷、值不拷」的区分，是热路径上精打细算 allocation 的直接体现。

### `SegmentGroup` 一侧的配置与待删列表

合并发生在 `SegmentGroup` 上，因此它能看到桶的全部配置：`keepLevelCompaction`（保持不变层级，用于数据重灌场景）、`compactLeftOverSegments`（是否合并层级不同但尺寸相近的「零头」段）、`maxSegmentSize`（配对合并的尺寸上限）、`keepTombstones`、`enableChecksumValidation`。合并产物写回后，老段进 `segmentsAwaitingDrop`——这是段组里一个带时间戳的列表，等引用计数归零才真正 `os.Remove`。

### 层级与新段命名

`findCompactionCandidates` 返回的新 `level` 一般是 `lLvl + 1`（两个同层合一层），但 `keepLevelCompaction` 为真时保持 `lLvl`。若开了 `writeSegmentInfoIntoFileName`，新段文件名形如 `segment-<id1>_<id2>-<level><strategy>.db.tmp`，把参与合并的段 id、层级与策略都写进名字——启动时可以从文件名恢复合并状态，也能识别哪些 tmp 是合并中途留下的。

### 合并后的段仍是普通段

新段用 `preinitializeNewSegment` 按和普通段一样的 `newSegment` 打开，带布隆、稀疏索引、末尾 CRC32 校验和（受 `enableChecksumValidation` 控制）。`compactorReplace.do` 收尾时调 `compactor.WriteHeader(...)` 写头、`segmentFile.WriteChecksum()` 写校验。也就是说，合并产出的段和 memtable 刷出的段在格式上完全一致——读路径不需要知道这个段是「原生的」还是「合并来的」。新增的 `getCountNetAdditions()` 计数继承两个老段的净增之和，让基于计数的快速判空在合并后依旧准确。

### 三张图对应的三组结构视角

理解合并最好把结构分成三层看：`findCompactionCandidates` 面对的是「段组数组 + 每段 level/size」这组元数据，它决定合谁；`compactorReplace` 面对的是「两个有序游标 + 输出缓冲 + arena」这组归并工具，它决定怎么写；`segmentReplacer` 与 `segmentsAwaitingDrop` 面对的是「磁盘文件 + 内存数组 + 引用计数」这组生命周期状态，它决定何时切换与删除。三组结构彼此不共享可变状态，只在 pair 与 level 上交接——这正是合并能长时间跑又不干扰并发读的结构基础。

## 怎么实现的

### 第一步：候选段挑选的入口与只读短路

`compactOnce` 是循环调用的主入口，直接委托 `compactOnceAbortable(ctx, nil)`（无中止回调）。`compactOnceAbortable` 先打指标（`IncCompactionInProgress`），用 defer 统一收尾：出错记 `IncCompactionFailureCount`，没合记 `IncCompactionNoOp`，成功记 `ObserveCompactionDuration`。紧接着调 `findCompactionCandidates()`，`pair == nil` 就直接返回 `(false, nil)`——没有可合的段不算错误。若分片已进入只读状态，`findCompactionCandidates` 在开头 `sg.isReadyOnly()` 为真时返回 nil，合并整体暂停。这是第一个分叉：只读分片不做任何后台写盘。

### 第二步：findCompactionCandidates 的从新到老扫描

`findCompactionCandidates` 在 `maintenanceLock.RLock()` 下从 `i := len(segments)-2` 递减到 0，每次看相邻 `(i, i+1)` 两段的 `getLevel()`。它维护几组候选状态：`matchingPairFound`（同层且尺寸合规，最优）、`leftoverPairFound`（不同层但尺寸相近，开启 `compactLeftOverSegments` 时的次选）、以及层级乱序时的修复候选。注释给出一大段例子说明层级数组可能因历史合并顺序而「乱序」（左段层级小于右段），此时若没找到正常配对，就挑一对层级乱序的段合并来「修复」层级顺序，让数组最终恢复递减——这是本仓处理层级不变量的懒修复策略。

### 第三步：同层配对的判定

当 `lLvl == rLvl` 时，调 `sg.compactionFitsSizeLimit(lSeg, rSeg)` 检查合并后尺寸是否超限：未超限就把 `(lPos, lPos+1)` 记为 matching pair，新层级 `lLvl+1`（若 `keepLevelCompaction` 为真则保持 `lLvl`）。若超限但已经找到过 matching pair，就把新层级压回 `lLvl`，避免合并出一个层级虚高的大段。找到 matching pair 后立即 `break`/返回，不再往更老段扫——「优先合并最新的相邻对」。

### 第四步：尺寸相近的「零头段」兜底

若两段的 `lLvl != rLvl` 且开启了 `compactLeftOverSegments`，代码用 `isSimilarSegmentSizes(lSeg.Size(), rSeg.Size())` 判断尺寸是否落在同一档（函数内部按 MiB/GiB 设了多档阈值）。尺寸相近的不同层段配成 leftover pair，新层级取左段的 `lLvl`。这条路径服务于「层级乱了但尺寸其实相当」的段，避免它们永远卡在那里不被合并。matching pair 优先级高于 leftover pair：只有前者没找到才用后者。

### 第五步：内存压力与中止桥接

拿到 pair 后，`compactOnceAbortable` 先查 `allocChecker.CheckAlloc(100*1024*1024)`——若可用内存不足 100MB 就跳过合并（合并会产生需要 GC 的垃圾，内存吃紧时宁可不做）。若传了 `shouldAbort`，用 `watchAbort` 起一个 poller 把回调转成 context 取消。这两道门都是「合并是非必需的后台工作，资源紧张就让步」的体现。随后在 `RLock` 下取出 `left = sg.segments[pair[0]]`、`right = sg.segments[pair[1]]`。注释解释这里只需短暂持锁：除合并外数组只会 append，不会换内容，所以只需防数据竞争，不必全程锁住。

### 第六步：建 tmp 文件与确定清理标志

代码用 `segmentID(leftPath) + "_" + segmentID(rightPath)` 拼出 tmp 文件名并 `os.Create`。`discardNewSegment := true` 加 deferred `discardSegmentFile` 保证任何提前返回都删掉 tmp——「在 switch 之前，两个源段仍然拥有新文件的全部内容，丢掉它零成本」。然后取 `secondaryIndices := left.getSecondaryIndexCount()`、`cleanupTombstones := !sg.keepTombstones && pair[0] == 0`、`maxNewFileSize := left.Size() + right.Size()`。这三个变量决定了 compactor 怎么写、能不能丢墓碑、写多大就 abort。

### 第七步：按策略分派到对应 compactor

`switch strategy` 按段策略选 compactor：`StrategyReplace` 用 `newCompactorReplace`（可能带 `valueTransformer` 做值改写），`StrategyInverted` 用 `newCompactorInverted`（传 BM25 的 k1/b 与 `avgPropLen`），集合/位图各有自己的 compactor。Replace 是唯一消费 transformer 的策略——它能在合并时改写每个非墓碑、非空值（例如剥离被删除的向量）。所有 compactor 都遵守同一个 `do(ctx) error` 接口，由 `runCompactor` 统一包装：context 取消翻译成 `aborted=true, err=nil`，其他错误原样上抛。倒排合并完还要 `reconcileAveragePropertyLength(oldLeft, oldRight, newSegment)` 修正 BM25 的平均属性长度账。

### 第八步：compactorReplace.do 的两路游标归并

Replace 合并的核心是 `compactorReplace.do`：`init()` 先写一个 16 字节的哑头（末尾再回填真实头，因为写之前不知道 `dataEnd`），建 `SegmentFile`，然后 `writeKeys(ctx, segmentFile)` 做归并。`writeKeys` 取 `c1.first()`、`c2.first()`，offset 从 `HeaderSize` 起，循环里比较两个 key：相等时只写 `res2`（新段）且两个游标都推进；key1 更小时写 `res1` 并推进 c1；否则写 `res2` 并推进 c2。每写一个节点都用 `if !(cleanupTombstones && IsDeleted(...))` 判断是否跳过墓碑，用 `accumulateIndexSizes(ki)` 累加索引大小。每 `AbortCheckEveryN` 个键查一次 `ctx.Err()` 实现可中断。

### 第九步：写节点、回填头、写校验

`writeIndividualNode` 若有 `valueTransformer` 且非墓碑非空值就先改写 value，用 arena 拷键与二级键，构造 `segmentReplaceNode` 后 `KeyIndexAndWriteToWithBuf` 同步写进缓冲。`do` 收尾：`writeIndexes` 用预计算的大小一次写成索引区，`bufw.Flush()` 后按 `kis` 最后一个键的 `ValueEnd` 算 `dataEnd`，`compactor.WriteHeader(...StrategyReplace)` 回填真头，`segmentFile.WriteChecksum()` 写尾部 CRC32。至此一个新段在 tmp 文件里完整成型。

### 第十步：原子切换老段与新段

新段 `f.Sync()`、`f.Close()` 后，`preinitializeNewSegment(path, pair[0], pair[1])` 打开它做预校验，并把两个老段的 `getCountNetAdditions()` 累加进新段的计数（net additions 是相对下层的净增计数，合并必须继承）。`newSegmentReplacer(sg, pair[0], pair[1], newSegment)` 构造换段器，`switchOnDisk(func(){ discardNewSegment = false })` 先在磁盘上把 tmp 扶正、老段标记待删——回调里才关闭 discard，确保换盘成功后 tmp 不再被误删。随后 `switchInMemory()` 在内存数组里用新段替换两个老段。两步分开是因为换盘可以先做、内存切换要短暂持写锁。

### 第十一步：删除协调与账本收尾

`addSegmentsToAwaitingDrop(oldLeft, oldRight)` 把老段挂进待删列表，`waitForReferenceCountToReachZero` 在真正删除前等它们引用归零——上一页讲的一致性视图此刻发挥作用：若还有查询在跑，老段引用没归零，删除就等一等。若开启了 edit-ops 且是 Replace 策略，`recordCompactionEditOps` 把这次合并记进旁路账本；因为它带 3 次重试与 repair 兜底，注释详述「段已经换了，账本失败会让记录指向已删文件」的风险。最后 `DecSegmentTotalByStrategy` 把段总数减一（两段合一段），`ObserveSegmentSize` 记录新段大小，合并完成。

### 第十二步：把收益与代价算清楚

一趟合并结束，段数从 N 降到 N-1，读探测少一段；同一键的多版本归并成一份，墓碑在最老段参与时清除，空间下降；代价是两个老段的全量键被重写一遍（写放大）。当 `shouldAbort` 触发或内存吃紧时，合并安静放弃，tmp 被丢弃，系统维持原状——「合并可跳过、可重试、可中断」是这套设计能长期在后台跑的前提。

<figure class="wiki-viz" data-viz="weaviate-compaction-version-diff" data-kind="state-diff" data-title="合并前后同键版本数与墓碑数的差异对照"></figure>

## 一次操作里数据怎么变

以 Replace 桶有两个 level 0 段（s_old 老、s_new 新）合成为 level 1 段为例。键 k 在 s_old 是值 v1，在 s_new 是值 v2；键 g 在 s_old 是值 vg、在 s_new 是墓碑；两段都是最老段参与（pair[0]==0）：

| 步 | 动作 | k 的状态 | g 的状态 |
|---|---|---|---|
| 0 | 候选挑中 (s_old, s_new) | 两段各有 v1 / v2 | 两段各有 vg / 墓碑 |
| 1 | 归并：比较 k 与 k 相等 | 只写 c2 的 v2，v1 丢弃 | — |
| 2 | 归并：比较 g 与 g 相等 | — | cleanup 为真且 c2 是墓碑 → 都不写 |
| 3 | 写头/索引/校验到 tmp | 新段只有 k→v2 | g 彻底消失 |
| 4 | switchOnDisk + switchInMemory | 段组数组换成新段 | 同左 |
| 5 | 老段引用归零后删除 | v1 所在段释放 | vg 所在段释放 |

关键看第 1、2 步的差别：k 是「新值盖旧值」，保留 c2；g 是「新值是墓碑且可清理」，连墓碑带旧值一起丢。两个决定都来自同一个条件表达式 `!(cleanupTombstones && IsDeleted(err2))` 与「相等键写 res2」的组合。合并后 `Get(k)` 返回 v2、`Get(g)` 返回不存在——与合并前语义完全一致，但段数减一、体积下降。

若 pair[0] 不为 0（中间两层合并），第 2 步的 `cleanupTombstones` 为假，g 的墓碑会被写进新段——因为下面还有更老段可能藏着 g 的旧值，墓碑必须继续屏蔽它。同一份输入，只因参与段的位置不同，墓碑的命运就不同，这正是合并正确性最微妙的地方。

再换一个视角看这次变化：`Get(k)` 在合并前要跨两段做两次布隆探测与一次索引下降，命中 s_new 的 v2；合并后只有一段，一次探测就拿到同一份 v2。结果相同、探测更少——读放大的下降正是这样一次一次合并累积出来的。`Exists` 快路径同理，只是连载荷复制都省了。空间侧，`k:v1`、`g:vg`、墓碑三条记录被回收，段文件的索引区也因为键数变少而收缩。

这个表的另一层含义是「哪些状态没有变」：段的物理格式没变、策略没变、二级索引数没变、`dataEnd` 仍由最后一个键的 `ValueEnd` 决定。合并只改变「有多少段、每段里留了哪些键」，不改变「段怎么解释」——所以读路径一行都不用改。

## 关键取舍

### 取舍一：相邻两两合并，而非全量重写

只挑相邻同层两段合并，粒度小、可中断、内存有界；代价是段数下降慢，读放大要多次合并才收敛。**用「渐进式多轮合并」换掉了「一次性全量排序的高峰成本」**——后台任务不能长时间霸占 IO 与内存。

### 取舍二：墓碑只在最老段参与时清理

`cleanupTombstones = !keepTombstones && pair[0]==0` 把清理条件卡在最老段。**用「保守保留墓碑」换掉了「跨段复活旧值的风险」**——只要下面还有段，墓碑就得留着屏蔽；只有确认到底了才敢删。

### 取舍三：可复用的游标 + arena 换零分配

游标可复用、键拷进 arena、值靠缓冲同步写、索引大小一趟算完。**用「精细的内存管理」换掉了「归并热路径上的大量临时分配」**——合并要扫百万键，每次分配都会被放大。

### 取舍四：tmp + 原子换段，而非原地修改

先写 tmp、预校验、换盘、换内存、挂起老段、等引用归零删除。**用「多步切换 + 引用协调」换掉了「原地修改导致的读中断」**——任何时刻老段都还完整可读，直到查询把引用交回。

## 边界与常见误解

**误解一：以为合并在任何时候都能丢墓碑。** 不能。只有 `pair[0]==0`（最老段参与）且 `!keepTombstones` 时才 `cleanupTombstones`。中间层合并必须留墓碑，否则更老段的旧值复活。

**误解二：以为合并把所有段排序重写一遍。** 不是。它挑相邻两个同层段做二路归并，输入本来就按键有序，O(N+M) 线性扫完，不在内存里全排序。

**误解三：以为冲突时较老段的值胜出。** 相反。`c1` 恒为较老段、`c2` 恒为较新段，相等键只写 `res2`，新值胜出——这是 Replace 语义。

**误解四：以为合并失败会留下半段污染数据。** 不会。`discardNewSegment` 默认真，任何提前返回都删 tmp；只有 `switchOnDisk` 成功后回调才把它置假。

**误解五：以为切换是原子的单步。** 是「换盘 → 换内存 → 挂起老段 → 等引用归零删除」四步，读者靠引用计数在切换期间继续安全读老段。

**误解六：以为相同键的新值是墓碑就等于删除立刻完成。** 物理删除要等最老段参与合并、墓碑与旧值一起被丢掉；在那之前删除只是逻辑可见性。

**误解七：以为合并不会被打断。** `shouldAbort` 通过 `watchAbort` 转成 context 取消，每 `AbortCheckEveryN` 个键检查一次；内存不足 100MB 时也会跳过。

**误解八：以为所有策略的合并都走 compactorReplace。** 不是。倒排走 `compactorInverted`（还要修 BM25 长度账），集合/位图各有自己的 compactor，Replace 是唯一消费 `valueTransformer` 的策略。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/segment_group_compaction.go` | `findCompactionCandidates` | 挑相邻同层段与层级修复 |
| `adapters/repos/db/lsmkv/segment_group_compaction.go` | `compactOnceAbortable` / `watchAbort` | 可中断的合并主流程 |
| `adapters/repos/db/lsmkv/segment_group_compaction.go` | `newSegmentReplacer` / `switchOnDisk` / `switchInMemory` | 磁盘与内存的原子换段 |
| `adapters/repos/db/lsmkv/segment_group_compaction.go` | `addSegmentsToAwaitingDrop` / `waitForReferenceCountToReachZero` | 按引用删老段 |
| `adapters/repos/db/lsmkv/compactor_replace.go` | `compactorReplace` / `writeKeys` | 双游标二路归并 |
| `adapters/repos/db/lsmkv/compactor_replace.go` | `writeIndividualNode` / `arena` | 版本裁决、墓碑清理与零分配 |
| `adapters/repos/db/compactor/compactor.go` | `AbortCheckEveryN` / `WriteHeader` | 中止采样与段头回填 |
| `entities/lsmkv/errors.go` | `Deleted` / `IsDeleted` | 墓碑判定 |

## 参考

- [Weaviate 官方仓库：segment_group_compaction.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/segment_group_compaction.go)：候选段挑选、换段与删除协调的源码。
- [Weaviate 官方仓库：compactor_replace.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/compactor_replace.go)：Replace 双游标归并的实现。
- [LSM-tree 论文](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：读放大、空间放大与合并的理论基础。
- [RocksDB Wiki：Compaction](https://github.com/facebook/rocksdb/wiki/Compaction-Styles)：层级合并与写放大的工程对照。

## 与主核 / AI 的关系

主核 `engine/db/` 的 B+ 树页式存储用原地修改与页分裂维护索引，Weaviate 用不可变段加后台合并。对照这一页，五条工程启示：

1. **合并是拿写放大还读/空间两笔债。** 批量重写换掉多次探测与僵尸版本——所有 append-only 存储都要算这笔账。
2. **删除的可见性与物理回收要分离。** 墓碑逻辑删即时生效，物理删等最老段合并；「确认到底才敢丢墓碑」是可安全回收的判据。
3. **后台任务必须可跳过、可中断、资源可让步。** `shouldAbort`、100MB 内存门、tmp 丢弃保证合并随时能让路而不留垃圾。
4. **切换要原子，删除要等引用归零。** 多步换段加引用计数让并发读全程安全——「谁还在读」只有段组知道。
5. **对 AI 工程：知识库的版本收敛可借鉴这套归并。** 同一事实的多条更新按新旧归并、最新胜出、删除标记在确认无更老依赖时才清；但要把「何时可安全清理」的判据写死，避免记忆被误删复活。
