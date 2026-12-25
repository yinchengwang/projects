---
project: elasticsearch
feature: local-checkpoint-bitset-blocks
title: "本地检查点：按 1024 号切块的位图，整块填满就丢掉内部位图只留一个「全已处理」"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java
    symbols: [LocalCheckpointTracker, BIT_SET_SIZE, processedSeqNo, persistedSeqNo, processedCheckpoint, persistedCheckpoint, nextSeqNo, generateSeqNo, generateSeqNos, advanceMaxSeqNo, markSeqNoAsProcessed, markSeqNoAsPersisted, markSeqNosAsPersisted, markSeqNo, getProcessedCheckpoint, getPersistedCheckpoint, getMaxSeqNo, getStats, hasProcessed, updateCheckpoint, getBitSetKey, getBitSetForSeqNo, seqNoToBitSetOffset, lastSeqNoInBitSet]
  - path: server/src/main/java/org/elasticsearch/index/seqno/CountedBitSet.java
    symbols: [CountedBitSet, get, set, cardinality, length, isInternalBitsetReleased]
---

# 本地检查点：按 1024 号切块的位图，整块填满就丢掉内部位图只留一个「全已处理」

## 先讲个场景

分片上的每个写操作都会分配一个递增序号。系统要随时回答两个问题：「在这之前的所有操作是否都已处理完」与「在这之前的所有操作是否都已持久化」。答案不能是「最大的那个已处理序号」——操作可能乱序完成，序号 5 结束了但 4 还没结束，此时检查点只能停在 3。

这两个问题还必须能分别回答：处理完成发生在内存索引里，持久化完成发生在刷盘之后，两者之间有真实的时差。若只维护一个进度值，就无法表达「已经进内存但还没落盘」这个中间状态。

于是需要记住「哪些序号已完成」而不是「最大已完成」。但序号会无限增长，位图不能无限大。ES 的做法是按 1024 号为一块，只在需要的块上分配位图，块内位全部置起后就把内部位图整块丢掉，只留一个「这 1024 个全已处理」的标记。

## 一句话职责

`LocalCheckpointTracker` 维护三个 `AtomicLong`：`nextSeqNo`（下一个可用序号）、`processedCheckpoint`、`persistedCheckpoint`；再加两张 `Map<Long, CountedBitSet>`，分别记录「已处理」与「已持久化」的块。`generateSeqNo` 分配序号，`markSeqNoAsProcessed` 与 `markSeqNoAsPersisted` 记账并尝试推进检查点，`getStats` 与 `hasProcessed` 负责查询。

## 机制是什么

### 两块位图各自独立加锁

`processedSeqNo` 与 `persistedSeqNo` 是两张互不相干的映射，`markSeqNoAsProcessed` 在 `processedSeqNo` 上加锁，`markSeqNoAsPersisted` 在 `persistedSeqNo` 上加锁。类注释专门解释了这个选择：两把锁独立，因此「标记已持久化」不会阻塞「标记已处理」，反之亦然。若共用一把锁，持久化路径（写磁盘之后）就会拖住处理路径。

两个检查点本身是 `AtomicLong`，读写不需要持锁。加锁只保护位图与「推进检查点」这段复合操作。

<figure class="wiki-viz" data-viz="es-f43-checkpoint-marks" data-kind="state-diff" data-title="同一个序号在两张位图上的独立旅程，以及各自推进自己的检查点"></figure>

### 推进只在「紧邻的下一位已置起」时发生

`markSeqNo` 的逻辑是：先 `advanceMaxSeqNo(seqNo)` 保证最大序号至少到这里；若序号不大于当前检查点就直接返回（恢复期重放已复制过的操作属于正常情形）；否则取得该序号所在块的 `CountedBitSet`，把对应位置起；只有当 `seqNo == checkPoint.get() + 1` 时才调用 `updateCheckpoint`。

换句话说，检查点只在「刚刚补上缺口」时推进。乱序到达的序号只置位、不推进，直到缺口被填上的那一刻，才顺着位图向下走。

<figure class="wiki-viz" data-viz="es-f43-checkpoint-advance" data-kind="flow-chart" data-title="从置单一位到沿块连走：何时停、何时丢块、何时跨块"></figure>

## 数据结构长什么样

### 块键是「序号除以 1024」

`BIT_SET_SIZE` 是 `short` 类型的 1024。`getBitSetKey(seqNo)` 返回 `seqNo / BIT_SET_SIZE`，`seqNoToBitSetOffset(seqNo)` 返回 `seqNo % BIT_SET_SIZE` 并转成 `int`。`lastSeqNoInBitSet(key)` 是 `(1 + key) * 1024 - 1`，即该块的最后一个序号。三者合起来定义「一个序号属于哪一块、块内第几位」。

| 常量/函数 | 值 | 用途 |
|---|---|---|
| `BIT_SET_SIZE` | 1024 | 分块宽度，也是单个 `CountedBitSet` 的容量。 |
| `getBitSetKey` | `seqNo / 1024` | 映射键；块按需创建。 |
| `seqNoToBitSetOffset` | `seqNo % 1024` | 块内位偏移。 |
| `lastSeqNoInBitSet` | `(1 + key) * 1024 - 1` | 判断「检查点是否走到该块末尾」。 |

`CountedBitSet` 是一个带计数的包装：内部持有 `FixedBitSet` 与一个 `short` 类型的 `onBits`。`set(index)` 用 `getAndSet` 判断该位原本是否为 0，是则 `onBits++`；当 `onBits` 等于位图长度时把内部 `BitSet` 置成 `null`。此后 `get(index)` 直接返回 `true`——用「位图为空」表示「这一块全已置起」。

### 两种查询走不同的路径

| 查询 | 先查什么 | 需要加锁吗 | 能回答什么 |
|---|---|---|---|
| `getProcessedCheckpoint` / `getPersistedCheckpoint` | 只读一个 `AtomicLong` | 否 | 连续已完成到哪一位 |
| `getMaxSeqNo` | `nextSeqNo - 1` | 否 | 已分配出去的最大序号 |
| `hasProcessed` | 两次无锁快判 + 持锁复查 + 查位图 | 是 | 某个具体序号是否已处理 |
| `getStats` | 先读检查点、再读最大序号 | 否 | 一份满足单调关系的三元组 |

四种查询的代价不同，能回答的问题也不同。检查点类查询便宜但在乱序时偏保守；`hasProcessed` 更精确但要持锁；`getStats` 则用读取顺序换一致性的弱保证——先读检查点保证后读到的最大序号至少同样新，从而不会出现「检查点大于最大序号」的矛盾快照。

构造函数对两个入参各做一次校验：`localCheckpoint` 与 `maxSeqNo` 都必须是「非负」或者恰好等于哨兵值 `NO_OPS_PERFORMED`。之后 `nextSeqNo` 置为 `maxSeqNo + 1`，两个检查点都置为 `localCheckpoint`。注意「已持久化检查点」也从同一个值起步，因此新建分片时两者相等，之后才因处理与持久化的时差分开。

`NO_OPS_PERFORMED` 是一个负数哨兵。它出现在 `maxSeqNo` 上时表示「从未分配过序号」，于是 `nextSeqNo` 初始为 0；出现在 `localCheckpoint` 上时表示「尚未确认任何一条」。于是「空分片」与「有分片但一条没完成」在类型上共用同一个对象状态，只能靠 `nextSeqNo` 是否为 0 区分。

构造之后两者独立演进：`nextSeqNo` 只在分配或恢复时被抬升，两个检查点只在记账推进时被抬升。三者都是 `AtomicLong`，没有任何一把锁同时保护它们，因此读到的三个值不保证来自同一瞬间；`getStats` 用「先检查点后最大序号」的顺序把不一致压到只剩「检查点与全局检查点的关系」这一层，由调用方自己核对。

<figure class="wiki-viz" data-viz="es-f43-checkpoint-bitset-release" data-kind="matrix-grid" data-title="CountedBitSet 的三种状态：有空位、刚填满、已释放内部位图"></figure>

## 怎么实现的

### 推进循环里会丢块并跨块

`updateCheckpoint` 先断言「检查点后一位已置起」，然后取当前检查点所在块；若该块已被移除（说明检查点恰好停在上一个块的末尾），就把键加一取下一块。接着进入 `do-while`：每次把检查点加一，若加完之后正好等于该块的最后一个序号，就从映射里 `remove` 掉这块并前进到下一块；循环条件是该块非空且「检查点后一位」在该块里已置起。

这里有两个容易误读的点：一是 `remove` 之后 `current` 被重新取成下一块，因此「跨块」在同一个循环里完成，没有第二次调用；二是循环条件在块被移除后仍会询问 `current.get(...)`，若下一块尚未创建（`current == null`）循环就终止——缺口在下一块，等它被填上时再推进。

`hasProcessed` 也走位图：先做两次无锁快判（序号不小于 `nextSeqNo` 直接假、不大于处理检查点直接真），再持锁复查一次检查点，最后才查位图。注释说「check again under lock」，因为无锁读到检查点之后它可能已经前进。

### 批量持久化在同一个临界区里逐条记账

`markSeqNosAsPersisted(LongsRef)` 在 `persistedSeqNo` 上加锁，然后对数组里每个序号调一次 `markSeqNo`。这与逐条调用 `markSeqNoAsPersisted` 的语义一致，区别只在于整批共享一次加锁。`generateSeqNos(count)` 则用 `getAndAdd` 一次预留一段连续序号，返回这段里最小的那个，调用方拥有 `[result, result + count - 1]`。

`getStats(globalCheckpoint)` 里有一段顺序说明：先读 `persistedCheckpoint` 再读 `maxSeqNo`，因为写者总是先推进 `maxSeqNo` 再推进 `persistedCheckpoint`，所以这样读到的一对必然满足 `persistedCheckpoint <= maxSeqNo`。反过来读就可能拿到「检查点比最大序号还大」的矛盾组合。

## 一次操作里数据怎么变

设初始 `maxSeqNo = 5`、`localCheckpoint = 3`，于是 `nextSeqNo = 6`，两个检查点都是 3。分配序号 6、7、8 三条，处理顺序是 8、6、7。

先标记 8：`advanceMaxSeqNo(8)` 把 `nextSeqNo` 抬到 9；8 大于检查点 3，取块 `8/1024 = 0` 的位图，置第 8 位；8 不等于 4，不推进。再标记 6：置第 6 位，仍不等于 4，不推进。最后标记 7：置第 7 位，仍不等于 4。

此时 4、5 两条还缺，检查点停在 3。若这 4、5 也标记了：标记 4 时 `4 == 3 + 1` 成立，进入 `updateCheckpoint`，从 4 开始逐位检查——5、6、7 都已置起，8 也已置起，检查点一路走到 8。因为块 0 的最后序号是 1023，这一路没有触发丢块。

若在标记 8 与 6 之后先查一次 `hasProcessed(7)`：7 不小于 `nextSeqNo`？此时 `nextSeqNo` 已被 8 的标记抬到 9，所以不是；7 不大于检查点 3；于是持锁查块 0 的第 7 位——尚未置起，返回假。再标记 7 之后同样的查询返回真，但检查点仍是 3：`hasProcessed` 与检查点回答的是两个不同问题，前者精确到单个序号，后者只给连续段。

再看跨块情形：设检查点停在 1022，标记 1023 后进入推进；循环把检查点加到 1023，正好等于块 0 的末位，于是 `remove(0)` 并取块 1；此时若 1024 已置起，循环继续把检查点推到 1024；若 1024 尚未置起，`current.get(0)` 为假、循环终止，检查点停在 1023，块 0 已从映射里消失。

第三种情形是「整块被丢弃」：一块的 1024 位全部置起后，`CountedBitSet` 释放内部位图，`get` 恒为真。此后推进路径不再依赖块内位数，而是靠「检查点是否已到该块末位」来判断能否丢块。两条判断互相印证：块内全置是丢掉位图的条件，检查点走到末位是丢掉块条目的条件。

还有一种边界：切片里含重复序号时，第二次置位因 `getAndSet` 返回真而不增加 `onBits`，因此计数不会被重复累加。这让「恢复期重放同一条操作」在计数层面也是幂等的。

最后看「块被移除后又被查询」：设检查点已越过块 0，块 0 从映射里消失。此时若有人查 `hasProcessed(1000)`——1000 不大于检查点，走无锁快判直接返回真，根本不会去映射里找那个已经不存在的块。这条短路正是「丢块不会让查询出错」的原因；若没有这两次无锁快判，就得处理「块不存在但序号确实处理过」的分支。

同样地，`advanceMaxSeqNo` 在每次记账的最开头被调用，即使在「序号已不大于检查点」的早退路径上也会执行。这让「最大序号」始终不小于任何被标记过的序号，恢复时按最大序号重放就不会漏掉这些重复标记。

## 关键取舍

- **分块位图而非连续位图。** 用 1024 号一块把「无限增长的序号」压成「少量活跃块」；代价是每次记账都要算键与偏移，且跨块推进要处理「块已被移除」的分支。
- **整块填满即丢弃内部位图。** `CountedBitSet` 在 `onBits` 到顶时把位图置空，此后查询恒真；代价是丢掉之后无法再逐个回答「这一块里哪些位被置过」，只剩「全置」这一个结论——但推进路径恰好只需要这个结论。
- **两张位图各用一把锁。** 让处理与持久化互不阻塞；代价是「全局检查点」这类需要两表一致的操作必须由外层同步，不能靠单把锁保证。
- **乱序只置位不推进。** 检查点严格定义为「连续已完成的最高位」，一次缺口就让推进停下；代价是长时间存在缺口时位图会保留较多块，占用随缺口大小增长。

## 边界与常见误解

- **检查点不是「最大的已处理序号」。** 3、4、5 中只有 3 与 5 完成时，检查点仍是 3；把 `maxSeqNo` 当检查点是这里最典型的误读。
- **恢复期重复标记是正常的。** `markSeqNo` 对「不大于当前检查点」的序号直接返回，注释点明这是恢复时重放已复制操作的正常路径，不是错误。
- **丢块之后块内状态不可查。** `CountedBitSet` 释放内部位图后 `get` 恒为 `true`，无法区分「这块确实全处理了」与「这块已作废」；若外部逻辑需要逐位信息，必须自己保留副本。
- **两张表可以不同步。** 同一序号的「已处理」与「已持久化」各自推进，因此 `processedCheckpoint` 可能远大于 `persistedCheckpoint`；把两者当作「同一次推进的两个阶段」会误判持久化进度。
- **`NO_OPS_PERFORMED` 是哨兵而不是零。** 它让「从未分配序号」与「序号 0」区分开；把空分片的初值当成 0 会误以为已经分配过一条。
- **位图的块条目会随推进消失。** 检查点越过某块末位时该块从映射里移除，之后再查询更早的序号只会看到「不大于检查点即为真」，不会再去查块。

## 源码落点

- [字段与常量](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java#L20-L62)：`BIT_SET_SIZE`、两张块映射、三个 `AtomicLong` 与构造校验。
- [序号分配与最大序号推进](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java#L64-L108)：`generateSeqNo`、`generateSeqNos` 的区间预留与 `advanceMaxSeqNo` 的 `accumulateAndGet`。
- [两条独立的记账路径](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java#L110-L180)：`markSeqNoAsProcessed`、`markSeqNoAsPersisted`、批量版本与各自的锁对象。
- [置位与推进判定](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java#L182-L196)：`markSeqNo` 的三段早退与「紧邻下一位」条件。
- [查询与快照](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java#L198-L232)：`getStats` 的读取顺序说明与 `hasProcessed` 的持锁复查。
- [沿块推进](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/LocalCheckpointTracker.java#L234-L293)：`updateCheckpoint` 的丢块、跨块与位图键值换算。
- [带计数的位图包装](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/index/seqno/CountedBitSet.java#L15-L62)：`onBits` 计数、整块填满后释放内部位图与「空即位全置」的语义。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`index/seqno/LocalCheckpointTracker.java` 与同目录 `CountedBitSet.java`，本页符号出处。
- [Lucene 的 FixedBitSet](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/util/FixedBitSet.html)：`getAndSet` 的语义来源；本页只用它核对「置位返回旧值」这一前提。

## 与主核 / AI 的关系

把「哪些操作已完成」压成位图并让检查点只在连续段推进，是分片复制与恢复能判断「从哪继续」的基础。对检索索引而言，恢复时重放的起点、副本间比较的基准都取这个检查点；把它误当成最大序号，或误以为两张位图同步推进，会直接导致恢复起点算错。
