---
project: postgres
feature: gist-build-and-page-split
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/gist/gistbuild.c
    symbols: [gistbuild]
  - path: src/backend/access/gist/gistutil.c
    symbols: [gistfillbuffer, gistfitpage]
---

# GiST 构建与页拆分

<figure class="wiki-viz" data-viz="postgres-d12-gist-build-and-page-split" data-kind="flow-chart" data-title="GiST 构建与页拆分：排序、缓冲与 picksplit 分组"></figure>

## 一句话职责


GiST 构建把堆行转成索引项并形成多层树，页填充工具检查容量并按指定顺序写入索引 tuple。

`gistbuild` 是 GiST 的建索引入口：它按 opclass 是否有排序支持及内存条件，选择排序构建（扫描堆 → tuplesort 排序 → 自底向上按层生成页）、缓冲构建（先在内存的缓冲树里攒批，满一批再写入对应页），或退回逐条 `gistdoinsert`；`gist_split` 用 opclass 的 picksplit 分组，`gistfitpage` 与 `gistfillbuffer` 负责容量判断与填充。

## 先讲个场景


和 B 树一样，GiST 索引也可以有两个时期：平时一条一条地插入，和「一次性建一个新索引」。一次性建索引时（`CREATE INDEX` 在一个已经有大量行的表上，或者 `REINDEX`），我们手里有全部的行，不需要每来一条就跑去树里找它该放哪。此时有几种做法。
最朴素的做法是逐条插入：对每一行调用 `gistdoinsert`，从根开始走，可能更新父项的摘要，到叶子插入，满了就分裂。这跟普通写入完全一样，只是没有并发。另一种做法叫**缓冲构建**（buffering）：不直接改树，而是先在内存里维护一个「按树的层级组织的缓冲」：每条新元组先按它该走的路放进某个父节点对应的缓冲里，等那个缓冲积累够了（内存允许的量），再一次性把它对应的那一页写入（必要时分裂）。这样，对同一页的很多次插入被合成了少数几次写与一次分裂判断。第三种是**排序构建**：如果所有索引列都支持排序（opclass 提供了 sort support），就扫描堆表、把索引元组交给排序器，然后按排序好的顺序自底向上地把它们填进叶页、用 union 生成上一层、一层层直到根 —— 这与 B 树的批量构建是同一个思路。
这一页讲这几种构建方式的流程、它们如何决定选哪一种、页面的填充与容量判断（`gistfitpage` 与 `gistfillbuffer`）、`picksplit` 如何把一页分成两组并生成各自的摘要、以及构建时的分裂与运行时的分裂差异。

## 数据结构长什么样


### 排序构建的状态

排序构建用到一个排序器（`tuplesort`）以及一个「当前正在累积的页」的列表（每层一个）。对每一层，代码持有一个「这一层当前的页」：一个项的数组与块号，以及是否已经有某些项。每装满一页就把它写出并算它的摘要（union 所有键），作为一项加入上一层的当前页。所以状态是「每层一个待完成页」，与 B 树批量构建的 `BTPageState` 类似；区别在于这里每页的项是 GiST 的索引元组（含各列的键），而父项是对这些键的 union。

### 缓冲构建的 `GISTBuildBuffers` 与 `GISTNodeBuffer`

缓冲构建在内存里建一棵「缓冲树」。`GISTBuildBuffers` 是整棵缓冲树的根状态：它记录树的层级、为每个节点（页）分配的 `GISTNodeBuffer` 的链表或数组、每个缓冲的已用空间、以及在内存中的总用量。`GISTNodeBuffer` 是一个节点（某页）的未写入元组的列表：它有一个元组的数组（按插入顺序或用链表）、已用字节数、所属页的块号/层号、指向父节点缓冲的指针。`gistBusyBuffer` 之类表示缓冲正在被清空。缓冲的「层级」（level step）决定哪些层有缓冲：内存有限时，可能只在最底下几层或每 k 层放缓冲，中间的直接穿过。

### `gistfitpage` / `gistfillbuffer` 的输入

它们操作的是「一个索引元组的数组」。`gistfitpage(IndexTuple *itemvec, int ntup)` 遍历数组累加每个元组的 `IndexTupleSize` 加上每个行指针（`sizeof(ItemIdData)`）以及页头的开销，与 `GiSTPageSize`（即 `BLCKSZ` 或按 fillfactor 算得的值）比较。`gistfillbuffer(page, itemvec, ntup, offset)` 按顺序调用 `PageAddItem` 把元组装进页，`offset` 为 `InvalidOffsetNumber` 时表示追加。失败会直接报错，因为调用者本应先调用 `gistfitpage` 确认能放下。

### `picksplit` 的输出

`picksplit`（由 opclass 提供）接收一个 `GistEntryVector`（页上的项与一个新项）与一个 `GistSplitUnion` 或 `GistSplitVector`，输出：左页的摘要键（union）与右页的摘要键；以及分组的归属（通过一个偏移映射数组或「多少个项分到左边」）。GiST 的核心据此把项分别放进两个页，并得到两条 downlink：一条指向左页（原来的页）、一条指向新的右页。

### 排序构建里「每层的当前页」

排序路径用一个按层索引的数组记录每层正在累积的页：每层有一个索引元组数组、一个项数、以及该页将来要放的块号。叶层由排序流一项项填；填满（用 `gistfitpage` 判断下一页放不下）时，把它写出去，并把它的摘要（由该页所有键 union 得到）作为一个新的索引元组递给上一层。上一层的数组同样累积，同样满了再写出并向上递。所以每一层只有一个「打开」的页，无需同时记很多页；当上层由若干未决的下层摘要组成一页时，就调用 `picksplit` 来决定如何把它们分到两个页（因为可能「这一页的摘要」的容量超了）。

## 机制是什么



构建器可选排序自底向上、普通逐项插入，或在非排序构建中采用缓冲构建；排序构建要求所有索引列提供 sort support。无论路径如何，internal tuple 由 opclass union support 形成子树摘要，分裂时由 picksplit support 决定分组。

本文涵盖构建策略选择及页 tuple 填充/容量核验，不负责运行期并发插入的锁协议，也不定义某个 opclass 的摘要正确性。`gistfitpage` 做向量大小可容纳性判断，不实施 fillfactor；页面空间策略和向上插入 downlink 由更高层调用流程配合。

这页讲的核心是「构建时如何利用没有并发的优势」。运行时 GiST 的插入要考虑页锁升级、并发分裂、rightlink 跟随，开销不小；建索引时没有别人，可以换一种更合适的方式：排序后顺序写页（省掉随机访问），或者把许多插入按目标页归到缓冲里一次处理（省掉反复改同一页）。所有这些做法最后产出的是与运行时插入完全相同的树结构与摘要，所以建立之后它和逐条插入建出来的索引没有区别。

这页讲的核心是「构建时如何利用没有并发的优势」。运行时 GiST 的插入要考虑页锁升级、并发分裂、rightlink 跟随，开销不小；建索引时没有别人，可以换一种更合适的方式：排序后顺序写页（省掉随机访问），或者把许多插入按目标页归到缓冲里一次处理（省掉反复改同一页）。所有这些做法最后产出的是与运行时插入完全相同的树结构与摘要，所以建立之后它和逐条插入建出来的索引没有区别。

与 B 树的批量构建对照，GiST 多了一个「摘要」的层次：一页的父键要等这一页的项都确定之后才能用 union 算出来。这也是为什么它的排序构建是「每层只打开一个当前页、满了就写出并向上递」的节奏，而缓冲构建也要在节点清空时才真正更新那页的摘要。

## 怎么实现的



1. `gistbuild` 检查新索引为空，初始化 `GISTSTATE` 与每 tuple 临时 memory context，并依据 reloptions 选择 buffering 模式；若所有 key opclass 都有 sort support，则优先采用排序 build（除显式强制 buffering 的情况）。
2. 排序路径扫描 heap，将压缩后的 index tuple 放入 `tuplesort`，完成排序后由 `gist_indexsortbuild` 分层缓存页并逐层 flush。每个分组产生 union downlink，若当前层累积页需分组则调用 GiST split 算法，再将父 downlink 加入上层。
3. 非排序路径初始化 root 并扫描 heap，回调逐条构造 tuple；缓冲未启用时直接 `gistdoinsert`，缓冲启用时先下行到节点缓冲，缓冲达到阈值后级联清空。buffering 仅在估算缓存与 `maintenance_work_mem` 约束允许时切换。
4. `gistfitpage` 累加每个 tuple 的 `IndexTupleSize` 和 line pointer 空间，并与 `GiSTPageSize` 比较；若不合适，`gistSplit` 递归分组，直到各组适合或单 tuple 本身过大而报错。
5. `gistfillbuffer` 将向量按传入 offset 顺序逐项 `PageAddItem`；`InvalidOffsetNumber` 表示追加到空页起点或已有最大 offset 之后。添加失败立即报错，说明调用者应先完成容量判断。
6. 普通运行期页拆分由 `gistplacetopage` 建立左右页及 downlink，并在 critical section 写页与 WAL；build 期间无并发扫描，代码可采用较简单的拆分标记处理，最终按构建路径的 WAL 要求记录新页。

补充关于 `gistSplit` 与 `picksplit` 的接口约定：`picksplit` 拿到的是页上的全部项（包括可能要加入的新项），要返回两个 union 键（左、右页的摘要）以及分组结果。分组结果可能以「左边的项数」表示（要求按某个顺序的前若干项在左），也可能直接给每个项一个归属的映射。不同 opclass 选的算法差别很大：几何的 box 会尝试找到让重叠最少的切分；有的 opclass 则按某列的值排序后平分。GiST 核心不关心算法，它只把项按分组分为两个数组、分别检查容量并填充。

还有一个细节是「排序构建时页的填充」与 B 树的批量构建有所不同：B 树依排序流，页边界是按「下一个键」切的，简单且标准；GiST 因为父键是摘要，每一页的摘要只能用 union 在页装满之后才算出来。所以「先累计到放不下、再 union 出摘要、再把摘要丢到上一层」是这个流程的固定节奏。

补充关于 `gistSplit` 与 `picksplit` 的接口约定：`picksplit` 拿到的是页上的全部项（包括可能要加入的新项），要返回两个 union 键（左、右页的摘要）以及分组结果。分组结果可能以「左边的项数」表示（要求按某个顺序的前若干项在左），也可能直接给每个项一个归属的映射。不同 opclass 选的算法差别很大：几何的 box 会尝试找到让重叠最少的切分；有的 opclass 则按某列的值排序后平分。GiST 核心不关心算法，它只把项按分组分为两个数组、分别检查容量并填充。

还有一个细节是「排序构建时页的填充」与 B 树的批量构建有所不同：B 树依排序流，页边界是按「下一个键」切的，简单且标准；GiST 因为父键是摘要，每一页的摘要只能用 union 在页装满之后才算出来。所以「先累计到放不下、再 union 出摘要、再把摘要丢到上一层」是这个流程的固定节奏。

## 一次操作里数据怎么变


### 入口：gistbuild

`gistbuild(heap, index, indexInfo)`：确认这个索引是空的（还没有写入过页面）；构建 `GISTSTATE`（拿 opclass 的 support function）；如果选择的是排序构建，检查各列的 opclass 是否都支持排序（`sort_opfamily` 有对应的排序支持函数），并准备排序用的比较信息。然后决定路径：若支持排序且没有显式强制 buffering → 排序构建（`gist_indexsortbuild`）；否则若缓冲可用（`maintenance_work_mem` 足够、索引不是很小）→ 缓冲构建（`gistbuildbuffers` + 扫描堆，走 `gistbufferinginserttuples`）；否则直接扫描堆逐项 `gistdoinsert`。最后收尾：结束写入、释放状态、返回 `IndexBuildResult`（堆元组数、索引元组数）。

### 排序构建

扫描堆：对每一行算出索引列值，压缩成 `IndexTuple`，把堆 TID 填入，送进 `tuplesort`（排序比较使用各列的 sort support）。`tuplesort_performsort` 之后，`gist_indexsortbuild` 按下面的循环消费排序流：

- 把元组放进当前层的当前页数组，直到下一页放不下（`gistfitpage`）。此时把这一页的项分别做 union 得到一个摘要键，并（若需要）用 `picksplit` 把这页里的项分组 —— 排序构建下，通常相邻的项自然就该在一组里，但仍有容量限制：一页装不下时，要把当前数组分成两页。
- 每完成一页：写出它（`smgr` 的批量写或直接写），记下它的块号与摘要；把「摘要 + 块号」作为一个 `IndexTuple` 加入上一层（作为上层的一个 downlink 项）。当上一层积累满一页时，同样处理 —— 逐层向上。
- 最后剩下的最高层就是根。它与它的孩子页一起写出；如果是多于一页，同样会向上再开一层。

### 缓冲构建

非排序构建时若启用 buffering：在内存里维护缓冲树（`GISTBuildBuffers`）。对每一条来自堆扫描的元组，`gistbufferinginserttuples` 把它从根往下走（逻辑上的路径，不必真的读页）：到某个节点（某页）时，把它加进该节点的 `GISTNodeBuffer`；若缓冲已满，就触发清空：把这个缓冲的元组实际插入到它对应的页里（可能触发该页分裂，并相应地建立新页的缓冲与更新父缓冲）。清空从该节点开始，可能级联向上（父节点的缓冲也要处理）。这种「攒批」减少了同一页被反复访问的次数。若构建过程中发现内存或规模不适合，可能退回普通插入（把已有缓冲清空后逐项插入）。

### 页容量与填充

`gistfitpage(itemvec, ntup)` 累加 `IndexTupleSize(itemvec[i])` 与行指针大小，与 `GiSTPageSize` 比较（如果开了 fillfactor，还要考虑预留）。它不决定「应该留多少空」，只回答「这 N 项放不放得下这一页」。`gistfillbuffer(page, itemvec, ntup, offset)` 在确认放得下之后把项逐个放进页；它在失败时 `elog(ERROR)`（调用者应已检查）。在分裂时，核心用 `picksplit` 得到分组后，分别用这两个函数检查并填充左右页；如果某一组仍放不下（例如 split 不均），则递归调用 `gistSplit` 继续分，直到每组都能放下一页，或某个单项自身过大大到放不下（那么报错）。

### 分裂与构建时的差异

运行期的分裂（`gistplacetopage`）要处理并发：置 `F_FOLLOW_RIGHT`、新的 NSN、写 WAL、升级父页的 downlink，并允许同时在读的其他进程通过 rightlink 右移。构建期间没有别的进程访问这个索引，所以同一段逻辑可以简单些：不需要在页上留「跟随右链」的标记，也不需要处理别人可能已经在读这一页。但页的格式（opaque、nsn、level、链接）最终必须与运行期产生的页一样，否则后续的扫描与插入无法正确处理它们。

`gistSplit` 是分组的核心：它调用 opclass 的 `picksplit`（若提供了），否则退回到一个默认的「把项分两半」的做法（或由 `gistSplitByKey` 之类的通用算法按列排序后切）。得到分组后，用 union 计算左页与右页各自的摘要键（`gistunionsubkey` 之类的辅助对每个被索引列调 union）；把右页分配到新块号，设置链接；然后把右页的 downlink 交给「向父页插入」的流程。

## 边界与常见误解


- 以为所有 GiST 索引都会走排序构建：不是，只有当所有索引列都提供排序支持、且没有被强制 buffering 时才优先用。
- 以为缓冲构建不查树：它仍然从根开始「走」路径，只是把修改攒到缓冲里再批量做。
- 以为 `gistfitpage` 会应用 fillfactor：不会，它只判断「放不放得下」；填充策略由调用者的空间判断与 build 的步骤处理。
- 以为 `gistfillbuffer` 失败会优雅处理：不会，它 `elog(ERROR)`；调用前必须先确认能放下。
- 以为分裂一定是均分：不是，`picksplit` 由 opclass 决定分组（可能按几何分布、按成本最小化等）。
- 以为构建时的分裂与运行时的相同：思路相同（构造两页与两条 downlink），但构建期间没有并发，能省去 rightlink 过渡态与锁的处理。
- 以为排序构建的父键是拼出来的：它是用 opclass 的 union 把子项的键合并得到的摘要。
- 以为缓冲可以无限大：受 `maintenance_work_mem` 等条件限制，太大或不合适时会退回普通插入。
- 以为构建期间写入的页面已经能被并发查询看到：新索引在构建中不会被登记为可用的索引（并发构建是另一套流程，这里讲的是普通构建）。
- 以为排序构建不关心页的容量：每一步都要用 `gistfitpage` 检查，满了就分页（必要时 split）。

## 关键取舍


- 源码事实：有 sort support 的 opclass 可走排序自底向上构建；没有时回退到逐条插入及可选 buffering。排序有机会批量形成紧凑层级，但需要排序能力和临时排序状态；逐条插入兼容性更广，代价是反复树下降和页面更新。
- 源码事实：缓冲构建先累计中间节点 tuple，再分批向下清空，且据缓存规模及维护内存选择 level step；若无法满足约束就回退普通插入。替代的一律 buffering 将强制占用较大内存并可能使子树超出缓存，失去减少 I/O 的效果。
- 源码事实：`gistfitpage` 注释明确暂不考虑 fillfactor；它回答的是当前 tuple 集是否能装入页，而不是构建时预留空间策略。将二者合并会把容量正确性检查与负载策略耦合，改变调用者当前空间判断语义。

- **排序构建优先（当支持时）**：顺序写页、随机访问少；代价是需要排序列与排序的临时空间。
- **缓冲构建**：把许多插入按页攒批，减少页的反复修改与分裂；代价是内存管理与缓冲树的状态复杂。
- **退回普通插入**：兼容性最好；代价是慢。
- **`gistfitpage` 只管容量不管 fillfactor**：把「能不能放下」与「想留多少空」分开；代价是填充策略要由调用者另行考虑。
- **`picksplit` 由 opclass 提供**：分组质量取决于用户实现；代价是核心无法对所有索引作统一种平衡保证。
- **构建期简化并发协议**：更快更简单；代价是这套代码不能直接用于运行期（运行期需要另一套带锁与 rightlink 的路径）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/gist/gistbuild.c` | `gistbuild` | 选择 build mode、初始化状态并驱动 heap 扫描和建树 |
| `src/backend/access/gist/gistutil.c` | `gistfillbuffer` | 按 offset 把 tuple 向量逐项写入目标页 |
| `src/backend/access/gist/gistutil.c` | `gistfitpage` | 以 tuple 与 line pointer 总空间判断分组能否适配一页 |

- `src/backend/access/gist/gistbuild.c`：`gistbuild`、`gist_indexsortbuild`、`gistBuildCallback`、缓冲构建的相关流程。
- `src/backend/access/gist/gistbuildbuffers.c`：`GISTBuildBuffers`、`GISTNodeBuffer` 与缓冲的清空逻辑。
- `src/backend/access/gist/gistsplit.c`：`gistSplit`、`gistSplitByKey`、`gistunionsubkey`。
- `src/backend/access/gist/gistutil.c`：`gistfitpage`、`gistfillbuffer`、`gistPageGetFreeSpace`。

- `src/backend/access/gist/gistbuild.c`：`gistbuild`、`gist_indexsortbuild`、`gistBuildCallback`、缓冲构建的相关流程。
- `src/backend/access/gist/gistbuildbuffers.c`：`GISTBuildBuffers`、`GISTNodeBuffer` 与缓冲的清空逻辑。
- `src/backend/access/gist/gistsplit.c`：`gistSplit`、`gistSplitByKey`、`gistunionsubkey`。
- `src/backend/access/gist/gistutil.c`：`gistfitpage`、`gistfillbuffer`、`gistPageGetFreeSpace`。

## 参考


- [PostgreSQL 文档：GiST 索引](https://www.postgresql.org/docs/current/gist.html) —— 介绍 GiST 构建所依赖的可扩展摘要键与 split 支持函数。
- [PostgreSQL 官方源码：GiST 构建](https://github.com/postgres/postgres/blob/master/src/backend/access/gist/gistbuild.c) —— 支撑排序构建、缓冲构建及策略回退细节。

- [PostgreSQL 官方文档：GiST 索引](https://www.postgresql.org/docs/current/gist.html)
- [PostgreSQL 官方文档：GiST 的缓冲构建](https://www.postgresql.org/docs/current/gist.html)
- [PostgreSQL 源码：gistbuild.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gist/gistbuild.c)
- [PostgreSQL 源码：gistbuildbuffers.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gist/gistbuildbuffers.c)

## 与主核 / AI 的关系


暂无直接对应。主核索引构建可参考批量形成层级、容量预检和资源约束回退的思想；具体 GiST 支持过程不可直接复用。

和 B 树的批量构建对照，GiST 的构建把「没有并发时能做什么」这一点表现得更明显：排序顺序写（像 B 树那样）或者攒批（buffering，B 树没有这种）。它们的共同前提是「构建期间索引不可见、无人访问」。另一个值得记的是「建立时的简化版」与「运行时的完整版」要用同一套格式：构造出的页必须能被运行时的读路径正确处理，否则这个捷径就不成立。

