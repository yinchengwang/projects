---
project: solr
feature: block-cache-bank-empties
title: "块缓存的槽位分配：多银行位图找空位，构造时故意留一个空块给并发写入"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/blockcache/BlockCache.java
    symbols: [BlockCache, OnRelease, _128M, _32K, cache, banks, locks, lockCounters, blockSize, numberOfBlocksPerBank, maxEntries, metrics, onReleases, release, releaseLocation, store, fetch, findEmptyLocation, checkLength, getBank, getSize]
  - path: solr/core/src/java/org/apache/solr/blockcache/Metrics.java
    symbols: [Metrics, blockCacheSize, blockCacheHit, blockCacheMiss, blockCacheEviction, blockCacheStoreFail, shardBuffercacheAllocate, shardBuffercacheLost]
---

# 块缓存的槽位分配：多银行位图找空位，构造时故意留一个空块给并发写入

## 先讲个场景

索引文件按固定大小的块读取，每块可能被多个读者同时请求。缓存要做三件事：给定一个块键，找到它的位置；没有位置就分配一个；已满就淘汰。分配不能用「先算空闲数再选一个下标」——两个线程同时算出同一个下标就会互相覆盖。

并发还有第二种麻烦：一个线程正在读某块时，另一个线程把它淘汰并复用了同一段内存。此时「读到的是不是请求的那块」无法由读之前的任何检查回答，只能在读完之后再确认。

Solr 的 `BlockCache` 把内存切成若干「银行」（bank），每个银行再切成固定大小的块，用一张位图记录哪些块被占用。分配时在位图上做一次原子 `set`：成功即占用，失败就重来。这套做法的关键细节都藏在构造与分配两处，本页把它们逐条拆开。

## 一句话职责

`BlockCache` 持有 `ByteBuffer[] banks`（每个银行一块连续内存）、`BlockLocks[] locks`（每个银行一张位图）、`AtomicInteger[] lockCounters`（每个银行已占用数），外加一个 Caffeine 缓存把块键映射到 `BlockCacheLocation`。`store` 负责分配与写入，`fetch` 负责按位置读取，`releaseLocation` 在条目被移除时把位图位置归还。

## 机制是什么

### 容量算出来的是 maxEntries，比总块数少一

构造器里三行算术定义了整个布局：`numberOfBlocksPerBank = slabSize / blockSize`；`numberOfBanks = totalMemory / slabSize`；`maxEntries = numberOfBlocksPerBank * numberOfBanks - 1`。最后那个 `- 1` 不是笔误——注释里另一处写道「代码似乎依赖于只留一个空块」，`findEmptyLocation` 在找不到空位时直接返回 `false` 并累加 `blockCacheStoreFail`。

为什么留一个空块？源码注释给了一个观察：缓存满时两次并发写入会导致其中一个失败，因为分配前没有先做淘汰。留一个空位不会解决并发竞争，但与「Caffeine 的 `maximumSize` 是 `maxEntries`、而真实块数是 `maxEntries + 1`」这一组合一起，让「淘汰发生在插入之后」这条路径上始终有一块可退。

### 分配是在位图上做原子 CAS，失败即重扫

`findEmptyLocation` 有两层循环：外层最多 10 轮，内层遍历每个银行。进银行前先用 `lockCounters[bankId].get() == numberOfBlocksPerBank` 做一次快速判断——如果该银行已满就直接跳过，省掉一次位图扫描。

银行未满则调 `bitSet.nextClearBit(0)` 找第一个为 0 的位置，再用 `bitSet.set(bit)` 尝试占用。`set` 返回 `false` 说明被别的线程抢先，于是 `bit = bitSet.nextClearBit(0)` 从 0 重新扫描——注释解释了为什么要回到 0：「另一个块可能在本次执行期间被解锁」。取到位置后立即写回 `bankId` 与 `block`，并把计数器加一。

两层循环的组合给出一个明确的失败语义：10 轮都扫不到空位就返回 `false`。外层为什么是 10 而不是「直到成功」？源码没有解释；从形式看，它把「长期竞争」转成「有限次重试后放弃」，避免调用方在极端争用下无限自旋。

<figure class="wiki-viz" data-viz="solr-f27-blockcache-layout" data-kind="layer-graph" data-title="三层布局：银行、银行内的块、以及每银行一张位图与一个计数"></figure>

### 已存在的块不允许被覆盖

`store` 先查 `cache.getIfPresent(blockCacheKey)`。命中时它**不做写入**，直接 `return false`，注释引用了 SOLR-10121 并解释原因：更新已有块时，该块可能正被并发移除并重新分配给别人，写入会覆盖新用途；即便客户端从不更新，两个客户端也可能同时缓存同一个块。因此「更新已有块」的能力被移除了。

未命中则新建一个 `BlockCacheLocation`、找空位、写入数据，最后 `cache.put(blockCacheKey.clone(), location)`。`clone` 是关键：注释说明块键在插入前被克隆，客户端可以复用自己那份。写入顺序也讲究——先把数据写进 bank，再 `put` 发布，注释写明「确保所有修改完成后再发布」。

<figure class="wiki-viz" data-viz="solr-f27-blockcache-store-fetch" data-kind="flow-chart" data-title="store 的三条出路与 fetch 的「读完再查是否已被移除」"></figure>

## 数据结构长什么样

### 位置对象带三个状态位

| 对象 | 字段 | 本页关注的边界 |
|---|---|---|
| `banks` | `ByteBuffer[numberOfBanks]` | 每个银行一段连续内存，直接分配或堆内分配由构造参数决定。 |
| `locks` | `BlockLocks[numberOfBanks]` | 每个银行一张位图，位为 1 表示该块已被占用。 |
| `lockCounters` | `AtomicInteger[numberOfBanks]` | 与位图同步维护的已占用数，用于跳过已满银行。 |
| `BlockCacheLocation` | 银行号、块号、移除标记 | 移除标记在释放前先置位，供读者事后判断。 |

`BlockCacheLocation` 由 `findEmptyLocation` 就地填充（`setBankId`、`setBlock`），说明这个对象是可变的、且只在分配路径上被写。一旦它进入 `cache`，后续只有 `touch()` 与 `setRemoved(true)` 两个写操作。

`Metrics` 里有五个主要计数器：`blockCacheSize`、`blockCacheHit`、`blockCacheMiss`、`blockCacheEviction`、`blockCacheStoreFail`，另有若干 `_last` 前缀的私有字段用于计算增量。它们各自对应一条路径：`store` 成功加 size、失败加 storeFail；`fetch` 命中加 hit、未命中或命中但已移除加 miss；`releaseLocation` 若移除原因是「被淘汰」则加 eviction，并减 size。

### 银行数与块数是两个独立的除法

`slabSize` 决定「一个银行的字节数」，`blockSize` 决定「一块的字节数」，两者相除得每银行块数；`totalMemory` 除以 `slabSize` 得银行数。三条算式彼此独立：改 `slabSize` 会同时改动每银行块数与银行数，改 `blockSize` 只动每银行块数。构造后这些量都不可变，`maxEntries` 也随之固定。

| 量 | 由什么算 | 影响什么 |
|---|---|---|
| `numberOfBlocksPerBank` | `slabSize / blockSize` | 每张位图的位数、每个计数器的上限 |
| `numberOfBanks` | `totalMemory / slabSize` | 银行数组的长度、分配时外层循环的次数 |
| `maxEntries` | `本银行块数 × 银行数 - 1` | Caffeine 的 `maximumSize`，决定何时触发淘汰 |

`banks[i]` 的分配方式由 `directAllocation` 决定：真则 `allocateDirect`，假则 `allocate`。类型统一是 `ByteBuffer`，于是上层取数据时用 `position` + `put`/`get` 的相对接口，不关心是否直接内存。`getBank(bankId)` 就是一次数组下标访问，没有额外校验。

三个平行数组（`banks`、`locks`、`lockCounters`）用同一个下标索引，长度都是 `numberOfBanks`。这种「按银行平行展开」的布局让分配路径可以只用一个循环变量贯穿三者；代价是任何一处忘记同步更新就会造成位图与计数器不一致。构造器里三者一起分配，是为数不多保证它们长度一致的地方。

`metrics` 与 `onReleases` 是两个跨银行的共享成员：前者记录全局计数，后者是释放回调列表。它们都不是每银行一份，因此分配与释放的统计天然是全局视角。

`cache` 这一层把块键映射到位置，它的容量上界就是 `maxEntries`；Caffeine 在移除条目时回调 `releaseLocation`，于是「容量淘汰」与「显式释放」共用同一条归还路径。`release(key)` 只做一件事——`cache.invalidate(key)`——把归还的细节交给监听器，避免出现「两套归还逻辑」。

## 怎么实现的

### 释放先标「已移除」再解锁

`releaseLocation` 的顺序是：`location.setRemoved(true)` → `locks[bankId].clear(block)` → `lockCounters[bankId].decrementAndGet()` → 通知所有 `OnRelease` 回调 → 按移除原因更新计数。

第一句与第二句的先后有明确理由，注释写的是「在释放锁之前标记块已被移除，以便它能被复用」。若反过来——先解锁再标记——那么在「解锁」与「标记」之间的窗口里，另一个线程可能已经用这个位置装入了新块，而原读者还在判断这份数据是否有效。先标记让「复用」这件事对原读者可见。

`OnRelease` 是一个回调列表，类型是 `CopyOnWriteArrayList`。它在释放时逐个调用，参数是**被移除的块键**。于是「某个块被淘汰了」这件事可以被外部观察并做出反应，而不只是数字变化。

### fetch 把有效性检查放在读之后

`fetch` 先查位置，未命中直接记 miss。命中则算出银行与块偏移、`location.touch()`、把数据 `get` 进调用方缓冲区。**然后**才检查 `location.isRemoved()`：若已移除，记一次 miss 并返回 `false`。

注释点明为什么必须放在读之后：「银行可能已在读取之前或期间被复用于另一个块」。也就是说「读到的可能是别人的数据」这件事在并发下真实存在，唯一能区分的方式是读完再看那个标记。检查放在读之前会漏掉「读的过程中被复用」的情形；放在读之后也不能保证数据正确，它只能保证「若已被复用，本次读不被当作命中」。

## 一次操作里数据怎么变

设 `totalMemory` 与 `slabSize` 使 `numberOfBanks = 2`、`numberOfBlocksPerBank = 4`，于是总块数 8、`maxEntries = 7`。两个银行各分配 `4 × blockSize` 字节，各有一张 4 位位图和一个计数 0。

第一次 `store(K1, ...)`：缓存未命中，`findEmptyLocation` 从银行 0 开始，`nextClearBit(0)` 得 0，`set(0)` 成功，位置记为「银行 0、块 0」，计数器变 1；数据写入 `banks[0]` 的偏移 `0 * blockSize`；`put(K1.clone(), loc)` 发布。

再 `store(K1, ...)`：缓存命中，直接返回 `false`——即使调用方想用新数据覆盖，也不会发生。此时 size 计数不变，也不计 storeFail（注释明确说「冗余 store 不算失败」）。

`fetch(K1, buf)`：命中位置，`touch()`，从银行 0 偏移 0 读出整块，检查未移除，记 hit 并返回 `true`。

若此时 K1 因容量压力被 Caffeine 淘汰：`releaseLocation` 先把位置标记为已移除，清掉银行 0 的位 0，计数减回 0，并通知回调。之后若有线程仍持有旧位置并调用 fetch 的读路径，它会在读完数据后看到「已移除」，于是返回 miss 而不是 hit——即便它读到的字节此刻仍属于刚被复用的块。

再看空位竞争：设两个线程同时 `store(K2)` 与 `store(K3)`，都未命中，都进入 `findEmptyLocation`。两者几乎同时算出 `nextClearBit(0) == 1`（块 0 已被 K1 占用），于是都尝试 `set(1)`——只有一方成功。失败的一方按注释「从 0 重新扫描」，拿到下一个空位 2。若三次尝试都被抢先，它会继续内层循环；内层扫完仍无空位才轮到下一个银行。外层最多 10 轮，全部落空则返回 `false`，`store` 记一次 `blockCacheStoreFail` 并返回 `false`。

若缓存已满（`maxEntries` 个块都在用），新的 `store` 会走另一条路径：`findEmptyLocation` 找不到空位（因为 `maxEntries` 比块数少一，理论上总有一块空），此时若恰好有其他写入正在占用那一块，本次就可能失败。这正是注释里那句「缓存满时两次并发写入会导致其中一个失败」的具体形态。

最后看一次显式释放：调用方读完某块后调 `release(K1)`，`cache.invalidate` 触发监听器，`releaseLocation` 把位图位 0 清掉、计数减一、通知回调。此时 `blockCacheSize` 也减一，但 `blockCacheEviction` 不变——因为移除原因不是「被淘汰」。两个计数器的差别正好区分「主动归还」与「容量挤出」。

## 关键取舍

- **位图 CAS 分配而不是加锁选下标。** 用 `nextClearBit` + `set` 的原子性让「选位」与「占用」合成一步；代价是竞争时要从头重扫，最坏情况下 10 轮空转后失败。
- **禁止更新已有块。** 直接放弃「覆盖」能力以避免并发复用的覆盖风险（SOLR-10121）；代价是同一块被反复写入时后续写入全部静默失败。
- **`maxEntries` 比真实块数少一。** 让容量压力下始终有一块可用；代价是有效容量比物理容量少一块，且这段余量并不解决并发争抢。
- **有效性检查放在读取之后。** 承认「读到的可能是别人的数据」，只保证不误报命中；代价是每次命中多一次标记读取，且无法保证返回内容与键一致。

## 边界与常见误解

- **`store` 返回 `false` 有两种含义。** 一是「缓存里已经有这个块」（不算失败），二是「找不到空位」（计入 `blockCacheStoreFail`）。只看布尔值无法区分这两种情况。
- **「已移除」标记不等于数据无效。** 标记只说明位置被归还并可能被复用；读完再检查能让本次读不被当作命中，但不能证明读到的字节属于请求的块。
- **`OnRelease` 回调在持有内部状态的路径上被调用。** 它逐个同步执行，若回调里再调 `store` 或 `fetch`，就会与当前释放路径交错；源码没有为这种重入做保护。
- **构造参数决定三个量，不能事后改。** `slabSize` 与 `blockSize` 一旦定了，每银行块数与银行数就固定，`maxEntries` 也随之固定；把它当可调参数会与已分配布局不符。
- **分配失败只记一次计数，不区分原因。** `findEmptyLocation` 返回 `false` 只意味着「10 轮内没找到空位」，不区分是银行全满、还是每次 `set` 都被抢先；用 `blockCacheStoreFail` 做容量规划会掩盖竞争导致的失败。
- **`touch()` 不改变位图。** `fetch` 命中时调 `touch()` 只影响位置对象自身的状态（供淘汰策略参考），不会重新占用或移动块；把它当作「刷新缓存位置」会误以为读操作有副作用。

## 源码落点

- [字段与容量算术](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCache.java#L31-L83)：`_128M`/`_32K` 常量、两个数组与两个标量、`numberOfBlocksPerBank`/`numberOfBanks`/`maxEntries` 的算法与 `- 1`。
- [释放顺序与回调](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCache.java#L85-L112)：先标移除、再清位、再计数、再通知，以及淘汰计数的分支。
- [store 的三条出路](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCache.java#L113-L176)：长度校验、命中即拒写、找不到空位计失败、写后克隆键并发布。
- [fetch 的读后检查](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCache.java#L178-L213)：`touch` 与「读完再查是否已移除」的顺序说明。
- [位图分配的双层循环](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCache.java#L214-L253)：满银行快判、`nextClearBit` 重扫与 10 轮上限。
- [五个计数器](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/Metrics.java#L32-L48)：size/hit/miss/eviction/storeFail 与缓冲分配相关的两项。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/blockcache/` 下的 `BlockCache.java` 与 `Metrics.java`，本页符号出处。
- [Caffeine 的 maximumSize 语义](https://github.com/ben-manes/caffeine/wiki/Eviction)：`maximumSize` 与移除监听器的触发时机；本页只用它核对「淘汰发生在插入之后」这一前提。

## 与主核 / AI 的关系

块缓存决定了「索引文件的哪些部分常驻内存」。这里的几个细节直接影响检索侧的行为：已存在块不可覆盖意味着重复写入静默失效；「已移除」检查在读之后意味着并发淘汰下可能读到别人的字节；找不到空位返回失败意味着缓存不保证写入。把这些当成普通的「缓存命中率」问题，会在并发淘汰与复用的交叉点上误判数据来源。
