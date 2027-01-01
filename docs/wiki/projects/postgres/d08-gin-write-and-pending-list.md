---
project: postgres
feature: gin-write-and-pending-list
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/gin/gininsert.c
    symbols: [ginEntryInsert, ginbuild]
  - path: src/backend/access/gin/ginfast.c
    symbols: [ginHeapTupleFastInsert, ginInsertCleanup]
---

# GIN 写入与 pending list

<figure class="wiki-viz" data-viz="postgres-d08-gin-write-and-pending-list" data-kind="flow-chart" data-title="GIN 写入与 pending list：先追加，后聚合合并"></figure>

## 一句话职责


GIN 写入把 heap tuple 拆成倒排键项，并可先追加到 pending list，再批量并入主索引以降低逐项写树成本。

GIN 的写入在启用 fastupdate 时先经 `ginHeapTupleFastInsert` 把一批「键 + TID」条目追加到 pending list 这个页链的尾部（在 metapage 锁与 tail 页锁下，更新 `GinMetaPageData` 的 head/tail 与计数，按需写 WAL）；清理时 `ginInsertCleanup` 读这些页、用一个累加器按相同键聚合 TID，再经 `ginEntryInsert` 批量写入主索引，并把处理完的页从链表摘除。

## 先讲个场景


GIN（Generalized Inverted Index）是一种倒排索引，最典型的用途是给数组列、全文检索的文档、JSONB 字段建索引。它的基本模型是：把一个被索引的值拆成一组**键**（对数组就是数组的各元素，对文档就是词位），每个键对应一组「含有这个键的堆行位置（TID）」。查询「包含这些键的行」时，它按键取出各自的 TID 集合，做交集、并集之类的运算。
从写的一侧看，这种模型有个很大的麻烦：插入一行时，这一行可能产生很多个键（一个长文档可以产生成百上千个词位），而每个键都要在索引里找到它的位置、修改它的 TID 集合。这些键在索引里散布得很开，于是插入一行就变成许多次随机读改，每一次都可能拿页锁，还可能造成页分裂。如果每插入一行都这样做，写入会非常慢、锁竞争也很严重。
GIN 的办法是引入一个 **pending list**（待处理列表）：插入时先不碰主索引，而是把「键 + TID」的记录追加到一个线性页链的尾部；这个追加通常只是往一页的剩余空间里写一些字节，很快。之后在某个时机（列表太大、vacuum、analyze、或者用户显式要求）再把这些记录由后台/当前进程整理合并，按相同的键聚在一起，一次性地写进主索引。代价是查询：查询必须同时查 pending list 和主索引，而 pending list 只能顺序扫描。这一页讲 pending list 的页结构、追加时的锁与元数据更新、清理（cleanup）的聚合过程与锁策略，以及普通清理与强制清空的不同。

## 数据结构长什么样


### 两个部分：主索引与 pending list

主索引里，一个键的条目指向它的 TID 集合：可能是页内的一段压缩的「posting list」（一串按 TID 差值编码的字节），也可能是一棵单独的 **posting tree**（TID 太多时按 TID 排成树）。键本身的定位靠 entry tree —— 一棵 B 树风格的树，叶子页里放着键与对 posting 的引用。pending list 则是另外一条页链：它不按任何顺序，每页里是一串串联的索引项（每项是某个键加一个 TID，来自一次插入产生的键）；页与页之间用链表连接。两部分的元数据都记录在索引的第 0 块 —— meta 页的 `GinMetaPageData` 里。

### `GinMetaPageData`

它对主索引与 pending list 都有记录：主索引的根块号（entry tree 的根）、`gin_entries` 之类的计数、`gin_pending_tuples` 与相关标志（是否有待清空的列表、是否有可回收的列表页）；pending list 的 `head` 块号、`tail` 块号、`tailFreeSize`（tail 页剩余可追加的字节数）；还有 `gin_version`、`gin_prop` 等。head 是第一个未清理的页，tail 是最后一个可以追加的页。对 pending list 的修改（追加条目、改链接、更新计数）几乎都在持有 metapage 的排他锁时进行：这把锁就是「pending list 的元数据锁」，它让链表的修改与计数有一致的串行顺序。

### `GinTupleCollector` 与 accumulator

两者都是临时结构，但角色不同。**收集器**用于一次插入：把一个堆行产生的全部键/TID 收集成一个缓冲（GIN 的插入接口一次给一组值，把值拆成键）。它最终形成一个「条目数组」，每个条目是一个索引元组 + TID。**累加器**（`BuildAccumulator` / `GinBuildAccumulator`）用于清理：它读 pending list 里许多「键 + TID」的条目，把相同键的 TID 累积到一组（去重、排序），等到积累够量（超过一定大小），就通过 `ginEntryInsert` 把这一批按「键 → TID 数组」的形式批量写入主索引。累加器需要临时内存（在其自己的内存上下文里），用完后释放。

### pending 页里的记录

每个 pending 页的页类型是 `GIN_DATA`（或类似）；页里是若干 `ItemPointerData`+ 索引元组的记录，每条记录对应一次插入里的一个键。由于键可能是变长数据（`text` 词位、JSONB 键），这些记录大小不一，页里用普通的行指针 organisé（偏移数组）。追加时根据剩余空间判断是否有地方放一条记录；不够就开新页。

### meta 页里与 pending list 有关的字段

`GinMetaPageData` 中与这条链有关的是：`head`（第一个未清理的页面块号）、`tail`（最后一个可追加的页面块号）、`tailFreeSize`（tail 页剩余可用的字节数），以及 `gin_pending_tuples` 这个计数（也可以理解为这个列表里有多少条待处理的记录）。`head` 若为 `GIN_NO_BLOCK` 就说明列表为空。meta 页自己也会有「有回收列表被入口更新」的位。因为 head/tail/freeSize/计数这几个字段的所有者就是这张 meta 页，所以对它们的修改都在持有 meta 页排他锁的区间里，这正是为什么追加与清理都要先拿到这把锁。

## 机制是什么



GIN 将一个 heap tuple 的多个属性键映射为 entry tree 中的键，并在键下维护对应 heap TID 集合。`ginbuild` 以 bulk-build 方式扫描 heap 并填充索引；常规 `aminsert` 则可按 fastupdate 配置将收集到的键/TID 先写入 pending list，稍后统一合并到常规 entry/posting 结构。

pending list 是查询必须考虑的索引组成部分，不是可忽略的缓存；搜索会同时查 pending list 与主索引。它不负责决定 heap tuple 的事务可见性，回表后的 heap/table-AM 仍执行可见性判断。`ginEntryInsert` 的定义在 `gininsert.c`；pending-list cleanup 位于 `ginfast.c`，会调用该入口把聚合键写入主索引。

pending list 是一种「缓写」结构：把随机分布到很多键的写操作，先顺序记到一个线性的地方，再在批处理时重排。它换来的好处有两点：一是写路径只涉及一次（或少数几次）追加，不需要为每个键定位主索引；二是清理时可以按 key 聚合，把同一个键的许多 TID 合成一次 posting 更新，而不是许多次。它的代价在查询侧：pending list 是无序的，只能线性扫；它越大，读越慢、清理越久。

pending list 是一种「缓写」结构：把随机分布到很多键的写操作，先顺序记到一个线性的地方，再在批处理时重排。它换来的好处有两点：一是写路径只涉及一次（或少数几次）追加，不需要为每个键定位主索引；二是清理时可以按 key 聚合，把同一个键的许多 TID 合成一次 posting 更新，而不是许多次。它的代价在查询侧：pending list 是无序的，只能线性扫；它越大，读越慢、清理越久。

还有一点是它服务的操作只有插入：GIN 的删除处理并不经过 pending list —— 行的删除不会立刻改 GIN 索引项，是 VACUUM 把死行对应的 TID 从 posting 里去掉。所以 pending 只是「新来的键与 TID」的暂存，而不是索引内容的普遍缓冲。

## 怎么实现的



1. GIN AM 插入入口收集一个 heap tuple 的属性键，生成按键聚合的 `GinTupleCollector`，其中包含对应 IndexTuple/TID 数据；未启用 fastupdate 时，键逐项走主索引插入路径。
2. fastupdate 路径调用 `ginHeapTupleFastInsert`。它计算是否能追加至当前 tail page；若收集批次超过单页容量或 tail 空间不足，则先构造 sublist，再在 metapage 独占 buffer lock 下接到 pending list 尾部。
3. 追加页内容时持有 metapage 与 tail buffer 的排他锁，并更新 `GinMetaPageData` 的 head/tail、tailFreeSize、pending page/tuple 计数。修改按 `RelationNeedsWAL` 选择 WAL 记录；写入时也检查 Serializable predicate conflict。
4. pending list 达到清理阈值等条件时，可触发 `ginInsertCleanup`。常规插入触发的 cleanup 以条件页锁尝试独占 metapage；若另一个 cleanup 正在运行便退出，让并发清理者继续处理。VACUUM、ANALYZE 或显式清理等强制路径则等待取得锁。
5. cleanup 记录开始时 tail 作为处理边界，读取 pending pages 并用 `BuildAccumulator` 聚合同键 TID；到达 flush 条件时先释放当前 pending page 锁，将聚合键经 `ginEntryInsert` 写入主索引，然后重新加锁并检查该页在未锁期间是否新增条目。
6. 确认已转入主索引的 pending pages 通过 shiftList 从链表移除并回收；强制清空会继续处理新追加内容，普通清理则至少处理开始时已观察到的 tail。清理结束后可更新 FSM，临时聚合状态在操作 memory context 中释放。

关于锁的一个要点：pending list 的头尾与计数都在 metapage 里，所以 appends 与 cleanup 都要拿 metapage 的排他锁来修改这些字段。这把锁是整条 pending list 的串行点，因此源码尽量把其他工作放在它之外：比如清理时把握着 pending 页的锁放掉去写主索引。还有一点是「对页内容的读取」与「对链表的修改」分开：读待处理的页只是读页内容，而把它从链表摘掉、改 head、计入回收的回收操作是在之后按协议做的，并检查这段时间页是否又变了（新追加的条目）。

另外，删除走的不是 pending list：行的删除不会立刻改 GIN 索引项 —— 索引项的删除是 vacuum 把死行对应的 TID 从 posting 里去掉。所以 pending 只服务于插入侧。

关于锁的一个要点：pending list 的头尾与计数都在 metapage 里，所以 appends 与 cleanup 都要拿 metapage 的排他锁来修改这些字段。这把锁是整条 pending list 的串行点，因此源码尽量把其他工作放在它之外：比如清理时把握着 pending 页的锁放掉去写主索引。还有一点是「对页内容的读取」与「对链表的修改」分开：读待处理的页只是读页内容，而把它从链表摘掉、改 head、计入回收的回收操作是在之后按协议做的，并检查这段时间页是否又变了（新追加的条目）。

另外，追加条目的空间计算要包括页头与每一条记录的行指针开销；而当一次插入产生的记录太多、一个页放不下时，`ginHeapTupleFastInsert` 会把它们拆成若干段（sublist）接到链的尾部。这就是为什么 cleanup 要能处理「一次追加跨了多页」，并且如果并发追加落到了正在处理的页，要重新看一遍该页。

## 一次操作里数据怎么变


### 未启用 fastupdate 时

insert 路径（`gininsert`）在 `fastupdate` 关闭时把收集来的条目逐个交给 `ginEntryInsert`，后者到 entry tree 里找到键的位置，然后把 TID 加入该键的 posting（可能修改页内的 posting list，或插入 posting tree）。这是最直接的方式，每条记录都要一次随机定位。

### 启用 fastupdate：追加到 pending list

启用时调用 `ginHeapTupleFastInsert(ginstate, collector)`：它先算出收集器里的条目总计需要多少空间，并把它放进一个缓冲（可看成要写入的一组条目）。然后取 metapage 的排他锁（buffer lock 写模式），读 `ginMetaData` 里的 `tail`、`tailFreeSize`：

- 若 `tailFreeSize` 足够容纳这些条目（加上页头的开销），就把它们追加到 tail 页的剩余空间里（用页面的追加操作）；把 `tailFreeSize` 减少、`gin_pending_tuples` 增加。
- 若不够（或还没有任何 pending 页）：新建一个页（从空闲空间映射或扩展），把它接到链表的尾部（旧的 tail 的 next 指向新页），更新 `tail` 为新页的块号、`tailFreeSize` 为新页剩余空间；把条目的**第一部分**放进新页（可能新页也放不下全部，则剩下的部分再开新页 —— 也就是把条目拆成若干 sublist 接在链表上）。
- 最后按 `RelationNeedsWAL(rel)` 决定是否写 WAL（一条 `XLOG_GIN_INSERT` 的 pending 追加记录，记录被追加到的页与数据）。
- 更新 metapage 后解锁。若是在可串行化事务里，还会检查/记录谓词冲突的标记（predicate conflict），因为新索引项可能影响别的序列化事务。

注意这个「追加」不做任何聚合：同一行产生的同键若出现两次（比如数组里有两个相同元素），就是两条条目；不同行产生的同一个键，也是各写各的条目。聚合是清理时 accummulator 的事。

### 清理：ginInsertCleanup

这是一次「把 pending list 的内容转入主索引」的过程。触发者有多种：`gininsert` 在追加后检查列表是否太大（`gin_pending_list_limit`），`VACUUM`/`ANALYZE`、以及 `gin_clean_pending_list` 函数。函数参数里有 `forceCleanup`（是否清空整个列表，含并发新加的）。过程大致如下：

1. 锁住 metapage（普通清理用条件获取，失败则返回；强制清理等待）。读 pending list 的 `head`、`tail`，把**当前的 tail** 记为一个「处理边界」—— 后面并发追加的新页不算在本次清理里。如果 `head` 无效（没有 pending 页）就结束。若在等锁时另一个清理已经做完了，就无事可做。
2. 初始化一个累加器（`BuildAccumulator`）。从 `head` 开始逐页处理：按锁协议读该页（通常是要释放 metapage 锁再对该页加读锁？具体是读页内容、把每条记录解出来，把「键 + TID」放进累加器里）。
3. 累加器达到一定量时：先把当前 pending 页的锁释放（并在之后再取），调用 `ginEntryInsert` 把累加器里的内容按「键 → TID 列表」批量插入主索引（一个键一次，插入会更新 posting 或 posting tree），然后清空累加器。这把锁放出去是为了避免持着 pending 页锁去做主索引的修改（会锁住很久）。
4. 处理完若干页后，将它们从链表中摘掉（更新 `head`，使它们成为可回收的页；页的回收或用空间记录到 FSM 等）。
5. 普通清理：处理到开始时的 tail 为止（或达到一定数量后停止）；强制清理：继续处理，直到列表为空 —— 期间并发新加的页也会被处理（因此强制清理的调用者期望「返回时列表必然是空的」）。
6. 完成后更新 metapage 的计数，释放页与 metapage 的锁，释放累加器。源码还注意了一个细节：在我们放掉页锁去写主索引期间，可能有别人往我们正在处理的这页里追加了新条目；所以重新加锁后要检查这一页是否多了新条目（若有，把新条目也处理掉，或把该页留在链表上）。

### 普通清理与强制清理的差别

`forceCleanup` 为真的路径是 `VACUUM`、`ANALYZE` 与显式函数所走的：它要等到拿到锁、并且处理到列表真正为空。为假的路径是插入后触发的检查：若别人正在清理，它不去争这个锁（拿不到直接返回），让那个清理者继续；它也不会追着新追加的页跑，只处理到开始时的 tail 为止。这样的分工让普通写入不被清理阻塞，而维护命令得到确定的「清空」结果。

### 查询时怎么读 pending list

GIN 扫描（entry tree 与 pending list 两条路径）会把 both 的结果合并：查询键时，既查 entry tree 里该键的 posting，又线性扫一遍 pending list 页，把「键相同」的条目里的 TID 取出。因为 pending list 是按追加顺序存放、没有按 key 排序，查它只能逐页逐条扫描（所以列表越长，读越慢）。这也是为什么列表需要定期清理的另一个原因：读的代价与它的大小成正比。

## 边界与常见误解


- 以为 pending list 是可选缓存：不是，它是索引中真实的一部分，查询必须查它；只是它被设计成「写快读慢」。
- 以为 pending list 里的记录已经按键聚合：没有。它按插入顺序追加，同一个键会出现多次；聚合发生在清理时。
- 以为启用 fastupdate 后插入就完全不碰主索引：是的（正常情况），但代价是查询变慢；未启用时直接走主索引。
- 以为每次插入都会触发清理：只在列表达到阈值（以及 vacuum 等）时才做，而且由执行插入的进程做。
- 以为普通清理与强制清理只是「清多少」的差别：还有锁等待的差别。普通清理拿不到锁就退出；强制清理会等。
- 以为清理时会把并发追加的新页也处理：普通清理只处理开始时的 tail 之前；强制清理才处理到空。
- 以为清理全程持着 metapage 锁去改主索引：它会放掉页锁去做 `ginEntryInsert`，之后再加锁检查。
- 以为清理后这些页会立刻从文件消失：页只是从链表上摘下、标为可回收，供以后追加或由 vacuum 回收。
- 以为 GIN 自己判断行的可见性：不是。它只存 TID；回表取行与判断可见性是堆表的事。
- 以为 `tailFreeSize` 只是给 tail 页用的一个小估算：它是判断能否直接追加的依据，追加前要按它决定是否开新页。
- 以为 fastupdate 在删除时也有作用：删除走另一条路（vacuum 时从 posting 删 TID）；pending list 是插入侧的东西。

## 关键取舍


- **源码事实：**pending list 允许把多条写入先追加为线性页链，cleanup 再用 accumulator 聚合同键并批量插入；GIN 查询会先扫描 pending list 再扫描主索引。**架构推论：**以查询需额外扫描未清理内容、并可能有 cleanup 延迟为代价，减少每条 heap tuple 都随机更新主索引树的成本；若完全禁止缓冲写入，可降低读路径状态，却增加写放大与页锁竞争。
- **源码事实：**普通插入触发 cleanup 若抢不到 metapage 页锁就直接返回，强制清理则阻塞等待。**架构推论：**后台/普通写者避免在并发 cleanup 时堆积等待，VACUUM 和用户显式清理则提供必须清空的完成语义；所有场景都阻塞会延长写事务，所有场景都立即退出则无法满足强制清理调用者的预期。
- **源码事实：**cleanup 先记住初始 tail，避免持续并发追加使普通清理无法结束；强制清空会忽略该界限继续处理。**架构推论：**将有界进度与“清空到空”语义分开，可维持普通插入进度并为维护命令提供完整清理；若所有清理追逐最新 tail，持续写入下可能长期不结束。

- **写时追加一个线性列表，清理时聚合**：插入快、一次写只改一页；代价是查询要扫这个列表。
- **列表头尾与计数在 metapage 锁下**：串行但简单；代价是整条链共有一个锁点。
- **普通清理条件拿锁、失败即退出**：不让写入被清理卡住；代价是清理最终可能由别人来做。
- **强制清理等锁并处理到空**：为维护命令提供确定的清空；代价是该调用会阻塞更久。
- **清理时放掉页锁去写主索引**：缩短持锁时间；代价是需重新检查页有没有新内容。
- **清理只处理开始时的 tail（普通）**：有界、会结束；代价是持续写入时列表不会一次清空。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/gin/gininsert.c` | `ginEntryInsert` | 函数定义于此，负责将键及 TID 集合并入 GIN 主结构；cleanup 从 `ginfast.c` 调用。 |
| `src/backend/access/gin/gininsert.c` | `ginbuild` | heap bulk build 入口，初始化并执行 GIN 索引构建。 |
| `src/backend/access/gin/ginfast.c` | `ginHeapTupleFastInsert` | 把收集的索引项追加到 pending list 并维护 metapage/WAL。 |
| `src/backend/access/gin/ginfast.c` | `ginInsertCleanup` | 聚合 pending entries、写入主索引并移除已处理页面。 |

- `src/backend/access/gin/gininsert.c`：`ginEntryInsert`、`ginbuild` 与插入路径。
- `src/backend/access/gin/ginfast.c`：`ginHeapTupleFastInsert`、`ginInsertCleanup`、`ShiftList`、累加器相关的代码。
- `src/include/access/gin_private.h`：`GinMetaPageData`、pending 页格式与相关宏。
- `src/backend/access/gin/ginutil.c`：meta 页的初始化与访问。

- `src/backend/access/gin/gininsert.c`：`ginEntryInsert`、`ginbuild` 与插入路径。
- `src/backend/access/gin/ginfast.c`：`ginHeapTupleFastInsert`、`ginInsertCleanup`、`ShiftList`、累加器相关的代码。
- `src/include/access/gin_private.h`：`GinMetaPageData`、pending 页格式与相关宏。
- `src/backend/access/gin/ginutil.c`：meta 页的初始化与访问。
- `src/backend/access/gin/ginvacuum.c`：vacuum 对 posting 的清理与对 pending list 的调用。

## 参考



- [PostgreSQL 文档：GIN 索引](https://www.postgresql.org/docs/current/gin.html) —— 说明 GIN 的倒排结构及 fastupdate/pending list 行为。
- [PostgreSQL 官方源码：GIN pending list](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginfast.c) —— 对照追加、清理和并发锁处理。

- [PostgreSQL 官方文档：GIN 索引与 fastupdate](https://www.postgresql.org/docs/current/gin.html)
- [PostgreSQL 官方文档：gin_pending_list_limit](https://www.postgresql.org/docs/current/runtime-config-resource.html)
- [PostgreSQL 源码：ginfast.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginfast.c)
- [PostgreSQL 源码：gininsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/gininsert.c)

- [PostgreSQL 官方文档：GIN 索引与 fastupdate](https://www.postgresql.org/docs/current/gin.html)
- [PostgreSQL 官方文档：gin_pending_list_limit](https://www.postgresql.org/docs/current/runtime-config-resource.html)
- [PostgreSQL 源码：ginfast.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginfast.c)
- [PostgreSQL 源码：gininsert.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/gininsert.c)
- [PostgreSQL 源码：gin_private.h](https://github.com/postgres/postgres/blob/master/src/include/access/gin_private.h)

## 与主核 / AI 的关系


暂无直接对应。pending list 可作为“前台追加、后台批量归并”索引写优化的参照；主核采用前需评估查询合并成本、事务可见性和崩溃恢复一致性。

pending list 是「把随机写变成顺序写、把逐项改变成批量改」的又一例，与 LSM 树的写缓冲、日志结构的 WAL 有相似的动机，区别是它不负责持久性的恢复语义（WAL 负责），只为了写路径的效率。它教的一课是：让写变快的东西往往会向读转移代价 —— 所以要设计一个清理/合并机制，并给它明确的触发条件和锁协议。

