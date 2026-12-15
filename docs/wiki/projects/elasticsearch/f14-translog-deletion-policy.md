---
project: elasticsearch
feature: translog-deletion-policy
title: TranslogDeletionPolicy：按已提交位置决定删哪些日志
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogDeletionPolicy.java
    symbols: [TranslogDeletionPolicy, translogRefCounts, localCheckpointOfSafeCommit, setLocalCheckpointOfSafeCommit, acquireTranslogGen, releaseTranslogGen, getMinTranslogGenRequiredByLocks, getLocalCheckpointOfSafeCommit, pendingTranslogRefCount, assertNoOpenTranslogRefs]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [trimUnreferencedReaders, getMinReferencedGen, minGenerationForSeqNo, deleteReaderFiles, acquireRetentionLock, acquireTranslogGenFromDeletionPolicy, closeFilesIfNoPendingRetentionLocks, getMinFileGeneration]
  - path: server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java
    symbols: [updateRetentionPolicy, getSafeCommitInfo]
  - path: server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java
    symbols: [minTranslogGeneration, maxEffectiveSeqNo]
---

# TranslogDeletionPolicy：按已提交位置决定删哪些日志

## 先讲个场景

一个分片持续写入几个小时，translog 一代接一代地滚，磁盘上的 `translog-{gen}.tlog` 越堆越多。如果这些文件永不删除，日志会无限增长，直到撑爆磁盘；但如果删得太激进，又会把恢复还需要的文件删掉，重启后分片直接加载失败。这里有一对典型的矛盾：写入越快、flush 越不频繁，未提交的日志越多；而恢复必须能重放所有"提交点之后"的操作，一条都不能少。

难点在于"哪些文件可以删"不是单看文件大小或时间就能决定的。它同时取决于三件事：安全提交点已经推进到哪个序号、当前有没有只读快照（比如一次 peer recovery 或一次搜索）还引用着老代、以及每代文件里实际覆盖的序号范围。一个正在进行中的副本恢复可能持有几代之前的文件，此刻删除它们会让恢复失败；而一个已经完成、提交点早已跨过的老代，则应该尽快回收。`TranslogDeletionPolicy` 就是为这个决定而生的：它维护"安全提交位置"和"每代的保留锁计数"，让 `Translog.trimUnreferencedReaders` 能算出一个既可删又安全的最小代号。理解它，就理解了 ES 怎样在"日志不无限涨"与"恢复不丢数据"之间划线。

<figure class="wiki-viz" data-viz="es-tdp-trim-steps" data-kind="step-machine" data-title="提交后计算可删除文件范围的步骤"></figure>

## 一句话职责

TranslogDeletionPolicy 记录安全提交的本地检查点与每代 translog 的保留锁计数，供 `Translog` 计算"仍被需要的最小代"，从而在提交后安全地删除不再引用的日志文件，防止 translog 无限增长。

## 机制是什么

### 它只做决定，不做删除

先厘清职责边界。`TranslogDeletionPolicy` 本身不碰任何文件，它是一份账本：一边记着"安全提交的本地检查点推进到哪"，一边记着"每一代被多少个快照持有"。真正执行删除的是 `Translog.trimUnreferencedReaders`——它先向删除策略要一个"仍被需要的最小代"，再把代号小于它的 reader 逐个关掉、删掉。这种"策略与执行分离"让删除条件可以被单独测试和推理，而文件操作集中在 `Translog` 一处，不会出现两处代码同时删同一个文件的竞态。

### 两条约束取最小值

可删除上界由两条独立约束共同决定，取二者的最小值（更保守的那条）。第一条是**保留锁约束**：`getMinTranslogGenRequiredByLocks()` 返回所有仍被持有锁的代号中最小的那个，任何大于等于它的文件都不能删。第二条是**提交位置约束**：从安全提交的本地检查点加一开始算，找到第一个仍需要该序号的代——`minGenerationForSeqNo(localCheckpointOfSafeCommit + 1, current, readers)`。两条约束合起来，就是 `getMinReferencedGen()` 里的 `Math.min(...)`。为什么要加一？因为序号 ≤ 安全提交点的操作已经固化进 Lucene 提交点，不必再从日志重放；真正的下界是它的下一条。

### 安全提交点从哪来

删除策略并不自己判断什么是安全提交，这个值由上层喂进来。`CombinedDeletionPolicy.updateRetentionPolicy()` 在安全提交切换时，从提交点的 userData 里读出 `LOCAL_CHECKPOINT_KEY`，解析成 `localCheckpointOfSafeCommit`，然后同时喂给软删除策略和 translog 删除策略——调用 `translogDeletionPolicy.setLocalCheckpointOfSafeCommit(localCheckpointOfSafeCommit)`。也就是说，"哪个提交点是安全的"是 engine 层的决定（`findSafeCommitPoint` 那一套），删除策略只是被动接收这个进度并据此划线。这也解释了为什么它叫"DeletionPolicy"而非"CommitPolicy"。

### 保留锁是快照的生命周期句柄

每个 translog 快照（一次恢复、一次 peer recovery 的读视图）在建立时都会通过 `acquireTranslogGen(viewGen)` 在对应代上加一个计数。计数是引用计数：同一代可被多个快照同时持有，计数加减由 synchronized 方法保护。快照关闭时计数减一，减到零就把这一代从 map 里移除。为什么需要它？因为快照一旦打开，它读的是那批不可变 reader；如果此时删除把它们删掉，正在进行的恢复就会读到不存在的文件。`getMinTranslogGenRequiredByLocks` 把"最老的那个仍被持有的代"报出来，正是为了给删除划一条不能越过的线。

<figure class="wiki-viz" data-viz="es-tdp-file-set" data-kind="state-diff" data-title="删除策略执行前后的文件集合"></figure>

## 数据结构长什么样

### 每代计数的 Map

`translogRefCounts` 是一个 `Map<Long, Counter>`，键是代号，值是 `Counter`。`acquireTranslogGen` 用 `computeIfAbsent(translogGen, l -> Counter.newCounter(false)).addAndGet(1)` 加计数，返回一个 `Releasable`；关闭时通过 `releaseTranslogGen` 减计数，减到零就从 map 移除。Counter 用的是 Lucene 的并发计数器，但访问它的入口都加了 synchronized，所以这里的并发保护是"双保险"——既靠方法锁保证 map 的一致性，也靠 Counter 本身的原子性。为什么不用简单的 `Set`？因为同一代可能被多个快照共用，集合无法表达"还有几个引用"，一关就把代放开会误删仍在使用的文件。

### 单调推进的提交位置

`localCheckpointOfSafeCommit` 初始值来自 `SequenceNumbers.NO_OPS_PERFORMED`，通过 `setLocalCheckpointOfSafeCommit` 更新。这个方法有一条硬约束：新值小于当前值就抛 `IllegalArgumentException`，错误信息写明"local checkpoint of the safe commit can't go backwards"。为什么禁止倒退？因为一旦允许倒退，删除策略就会把"已经可以删的文件"重新纳入保留范围，但实际上那些文件可能已经被删了，状态无法回退。用方法级的单调断言代替运行时补偿，是这类进度指针一贯的处理方式。

### 断言态的引用追踪

在开启断言时（`Assertions.ENABLED`），类里还有一个 `openTranslogRef` 映射，用来追踪每个"关闭句柄"是否被重复关闭。`assertAddTranslogRef` 在加入时若发现同一对象已存在就抛 `AssertionError`——"double adding of closing reference"；`assertRemoveTranslogRef` 在移除时要求对象存在。`assertNoOpenTranslogRefs` 可以在分片关闭时检查是否所有代都被释放，未释放就把各句柄的创建栈作为 suppressed 异常附上，方便定位泄漏。这套机制只在测试/开发期生效，生产环境里 `openTranslogRef` 是 null，不付出额外开销。

### 与序号范围的对接

删除策略提供的是"安全提交位置"，而把它翻译成"哪些代"要靠 `minGenerationForSeqNo`。这个静态方法从 writer 的代号起步，遍历所有 reader，凡 `seqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 就把候选代号取更小值。`maxEffectiveSeqNo()` 是 `Checkpoint` 里对裁剪的处理：未被裁剪时返回 `maxSeqNo`，否则返回 `min(trimmedAboveSeqNo, maxSeqNo)`。于是"被裁剪失效的老操作"不会让一个明明可以删的老代被误保留——删除判断和读取判断共用同一套有效上界语义。

### reader 列表的隐含顺序

`Translog` 的 reader 列表按代号升序保存，`getMinReferencedGen()` 正是靠这个顺序做判断。`trimUnreferencedReaders` 遍历 readers 时，一旦遇到 `reader.getGeneration() >= minReferencedGen` 就 `break`——因为后面都是更年轻的代，肯定都该保留。这个"有序列表 + 提前退出"的约定让删除成为一次线性扫描，代价与将被删的代数成正比，而不是与总代数成正比。列表顺序是 `recoverFromFiles` 末尾 `Collections.reverse` 建立的，删除逻辑依赖它却不重复维护它。

<figure class="wiki-viz" data-viz="es-tdp-retention-scale" data-kind="space-scale" data-title="保留范围与总日志量的对比"></figure>

## 怎么实现的

### 第一步：提交切换时推进安全位置

flush 产生新提交点后，`CombinedDeletionPolicy` 选出安全提交，调用 `updateRetentionPolicy()`，从提交点 userData 解析 `LOCAL_CHECKPOINT_KEY`，把值写进 `translogDeletionPolicy`。这一步只是更新一个数字，不做任何删除——它把"安全前沿已推进"这个事实记进账本，为后续删除提供输入。注释还特意说明安全提交信息稍旧无妨，最坏只是多保留一点历史、多做几次基于操作的恢复。

### 第二步：快照打开时锁定代

当一次读视图建立时，`Translog.acquireRetentionLock()` 取 `getMinFileGeneration()` 作为 viewGen，经 `acquireTranslogGenFromDeletionPolicy` 调 `deletionPolicy.acquireTranslogGen(viewGen)` 加计数。锁的关闭动作被包装成：先释放计数，再调 `trimUnreferencedReaders()` 与 `closeFilesIfNoPendingRetentionLocks()`。也就是说，每次快照结束都会顺手触发一次回收尝试——删除不是后台定时线程，而是由"锁释放"这类事件驱动的。

### 第三步：提交后触发回收

`trimUnreferencedReaders()` 先用读锁做一次快速判断：若分片已关闭，或 `getMinReferencedGen() == getMinFileGeneration()`（没有可删的代），直接返回，避免拿写锁。若确有可删代，先 `sync()` 把尚未落盘的操作刷下去，其目的是"把数据搬到磁盘以减少持有写锁的时间"。随后拿写锁，进入正式的删除循环。

### 第四步：逐个关闭并删除

在写锁内重新检查 closed 状态，算出 `minReferencedGen`，遍历 readers：代号小于它的 reader 被 `iterator.remove()` 移出列表、`IOUtils.closeWhileHandlingException(reader)` 关闭，再由 `deleteReaderFiles(reader)` 删掉 `.tlog` 与同名 `.ckp`。每次删前先 `current.sync()` 把新的 `minTranslogGeneration` 写进检查点——注释强调这样能保证"最多只有一个未引用代"。这里的顺序是先更新检查点、后删文件，正是为了兼容崩溃发生在二者之间的情形。

### 第五步：删除后的断言

循环结束后有一条断言：若 readers 已空，则 `current.generation == minReferencedGen`。这保证不会把最后一个可用代也删掉——否则恢复时连一个 reader 都打不开。注释还点明 `recoverFromFiles` 留有对"检查点已同步但文件尚未删除"这种情况的兼容，所以"先记账后删文件"的顺序即使中途崩溃也能被下一次恢复容忍。

### 第六步：关闭与异常处理

删除过程中若抛异常，走 `closeOnTragicEvent` 把 translog 标记为悲剧性失败并关闭，避免在不一致状态下继续服务。若删除策略的锁全部释放且 translog 已关闭，`closeFilesIfNoPendingRetentionLocks()` 会一次性关闭 readers 与 current。整条路径没有"删除失败就重试"的循环——删除是幂等的，下次快照释放时会再试一次。

## 一次操作里数据怎么变

跟踪一次提交如何把一批老文件从"必须保留"变成"可删"。

| 步 | 输入 | 输出 | 关键不变量 |
|---|---|---|---|
| 0 | 新安全提交点 | `localCheckpointOfSafeCommit` 前进 | 单调不倒退 |
| 1 | 安全 lc + 1 | `minGenerationForSeqNo` 得到提交约束下的最小代 | 已提交操作不再需要日志 |
| 2 | 各快照的保留计数 | `getMinTranslogGenRequiredByLocks` 得到锁约束下的最小代 | 活跃快照的文件不删 |
| 3 | 两条约束取 min | `minReferencedGen` | 取更保守的一条 |
| 4 | 小于该代的 reader | 关闭并从磁盘删除 | 先同步检查点，后删文件 |

### 为什么两条约束缺一不可

只看提交位置会在活跃快照仍引用老代时误删文件，导致进行中的恢复失败；只看保留锁会在快照都关闭后仍然保留已被提交覆盖的老代，日志无限增长。两者取最小值，等价于"所有理由要求保留的最老那代"——比它年轻的，无论从哪个角度看都可以删。这种"多个独立理由取最保守者"的模式在分布式存储里非常常见，它把复杂的存活性判断拆成几个各自简单的下界。

### 删除是事件驱动而非周期任务

没有后台清理线程定时扫描，删除由两个事件触发：快照关闭时 `acquireTranslogGenFromDeletionPolicy` 的回调，以及 `trimUnreferencedReaders` 被恢复/flush 路径显式调用。好处是删除时机与"锁刚好释放"对齐，不需要额外的调度与取消逻辑；代价是若没有任何快照打开过、也没有显式调用，老代可能暂时滞留——但下一次恢复或提交路径会触发，最终仍会回收。

### 一次提交到底改了几个量

把五步再看一遍，一次提交对删除策略只改两个量：`localCheckpointOfSafeCommit`（单调前进）与各快照的 `Counter`（增/减）。由这两个量派生出的 `minGenerationForSeqNo`、`getMinTranslogGenRequiredByLocks`、`minReferencedGen` 都不存储，每次查询时现算——这是"策略只维护原始事实、不缓存派生结论"的设计。好处是快照关闭时计数一减，新的下界立即生效，不会出现缓存与计数不一致；代价是每次查询要遍历快照列表求最小值，快照多时略有开销，但相比文件删除的 IO 可以忽略。

### 计数归零的那个瞬间

考虑两个快照同时持有第 5 代：计数是 2。第一个快照关闭，计数降到 1，第 5 代仍不可删——此时若只看"有没有快照引用"的布尔值就会误判为可删。第二个快照关闭，计数降到 0，`acquireTranslogGenFromDeletionPolicy` 释放锁，删除回调被触发，`minReferencedGen` 重新计算后第 5 代才进入可删区间。这一进一出的边界正是引用计数相对布尔标记的必要性：它把"最后一个持有者"这个状态显式编码为计数归零，而不是靠遍历快照列表猜测。

## 关键取舍

### 策略与执行分离 vs. 合在一起

删除策略只维护数字与计数，文件删除集中在 `Translog`。好处是"能不能删"的判断可以独立测试，不需要构造真实文件；代价是两边要约定同一套代号语义（reader 列表升序、加一下界）。实践中这个约定靠构造顺序与断言维持，而不是靠接口类型强制。

### 引用计数 vs. 单一标记

用 `Counter` 记录每代被多少快照持有，而不是用一个"是否被占用"的布尔标记。好处是多个快照可安全共享同一代，任意一个关闭不会误放；代价是多了计数维护与"重复关闭"的断言逻辑。恢复场景下多快照并存是常态，这个代价是必要的。

### 先记账后删文件 vs. 先删后记账

先同步检查点推进 `minTranslogGeneration`，再删文件，换来崩溃安全的语义：中途崩溃时检查点可能领先于实际删除，但绝不会落后到引用已删文件。`recoverFromFiles` 还专门留了兼容分支处理"检查点已写、文件还在"的中间态。这是 durability 路径上"宁可多留、不可误删"原则的又一次体现。

## 边界与常见误解

**误解一：以为删除策略自己删文件。** 它只维护安全位置与引用计数，真正删除在 `Translog.trimUnreferencedReaders`。

**误解二：以为提交位置可以回退。** `setLocalCheckpointOfSafeCommit` 对新值小于当前值直接抛异常，禁止倒退。

**误解三：以为只看安全提交就够了。** 还必须看活跃快照的保留锁，两条约束取最小值。

**误解四：以为保留锁是布尔开关。** 它是引用计数，同一代可被多个快照持有，计数归零才释放。

**误解五：以为删除由后台线程定时做。** 它由快照释放与显式调用事件驱动，没有独立清理线程。

**误解六：以为先删文件再更新检查点。** 顺序相反——先 `current.sync()` 推进检查点，再 `deleteReaderFiles`。

**误解七：以为 `minGenerationForSeqNo` 直接返回提交位置。** 它返回的是"某个序号落在哪一代"的映射：安全提交点先由 `localCheckpointOfSafeCommit` 记录，再经 `minGenerationForSeqNo` 翻译成代号，最后与锁约束取最小值。序号与代号是两套坐标，混用会把"位置"当"文件号"删错代。

**误解八：以为删除失败会无限重试。** `trimUnreferencedReaders` 没有重试循环；删除是幂等的，失败的代会保留到下次快照释放或显式调用再试。若失败源于 translog 已处悲剧状态，则由 `closeOnTragicEvent` 关闭，不再继续删——继续在不一致状态下删除比暂留老文件更危险。

**误解九：以为 `minReferencedGen` 会被缓存。** 它每次由两条约束现算，不落字段。快照关闭、安全提交前进都会改变下界，缓存反而会读到过期值。

**误解七：以为所有 reader 都会被检查一遍。** 删除循环遇到第一个不该删的代就 `break`，依赖 reader 列表按代号升序。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/TranslogDeletionPolicy.java` | `translogRefCounts` / `acquireTranslogGen` / `getMinTranslogGenRequiredByLocks` | 每代引用计数与最小保留代 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `getMinReferencedGen` / `trimUnreferencedReaders` / `deleteReaderFiles` | 两条约束取最小值与执行删除 |
| `server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java` | `updateRetentionPolicy` | 从安全提交点喂入本地检查点 |
| `server/src/main/java/org/elasticsearch/index/translog/Checkpoint.java` | `minTranslogGeneration` / `maxEffectiveSeqNo` | 删除账本字段与有效序号上界 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`TranslogDeletionPolicy` 与 `Translog.trimUnreferencedReaders` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：日志保留与删除语义说明。
- [Elasticsearch 分片恢复文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/recovery.html)：快照保留锁在恢复中的作用。

## 与主核 / AI 的关系

主核的 WAL 清理同样要在"日志不无限涨"与"回放不丢数据"之间划线，但用显式的检查点控制流；ES 用"安全提交位置 + 引用计数"两个数字表达同一约束。五条工程启示：

1. **策略与执行分离。** "能不能删"的判断独立维护，文件操作集中一处，避免并发删除竞态。
2. **多约束取最保守者。** 提交位置与活跃快照两条下界取 min，各自简单、合起来安全。
3. **引用计数表达共享。** 同一代可被多个快照持有，布尔标记不够用。
4. **先记账后删。** 检查点先推进，文件后删，崩溃中间态可被下次恢复容忍。
5. **事件驱动回收。** 锁释放时顺手清理，省去后台线程的调度与取消复杂度。
