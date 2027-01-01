---
project: postgres
feature: gin-data-pages
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/gin/gindatapage.c
    symbols: [GinDataLeafPageGetItems, GinDataPageAddPostingItem]
---

# GIN 数据页

<figure class="wiki-viz" data-viz="postgres-d10-gin-data-pages" data-kind="flow-chart" data-title="GIN 数据页：分段的 TID 列表与 PostingItem 导航"></figure>

## 一句话职责


GIN 数据页负责以有序 TID posting list 保存词项关联的堆位置，并支持范围定位、重压缩和页分裂。

数据页是 GIN posting tree 的存储单元：叶页用分段压缩存储有序 TID 列表，内部页用 `PostingItem`（TID 下界 + 子页块号）导航。`GinDataLeafPageGetItems` 解码叶页（可整段跳过），`GinDataPageAddPostingItem` 在内部页插入一项；插入、删除与分裂都是先拆成段链、重打包，再在临界区里应用。

## 先讲个场景


GIN 索引里，一个键可能对应极多的堆行位置（TID）。最简单的存法是在一张页里排一串 TID —— 这就是「posting list」；但一页只能放那么多 TID，一个常见的词（或者一个在大部分行里都出现的标签）可能对应几万甚至几百万个 TID。一旦一页放不下，PostgreSQL 就把这些 TID 改存成一棵**posting tree**：一棵按 TID 排序的树，叶子页里装着成批的 TID，内部页里挂着「从哪个 TID 起归到哪个孩子」的分隔项。
这页要讲的是这棵树的**数据页**是怎么组织的：叶子页里的 TID 不是穷举地一个个存着，而是分成了若干「段」，段里用差值加变长字节的压缩编码；内部页里每一项是一个 `PostingItem`（一个 TID 加上一个子页块号）。同时还要讲如何改一页：插入、删除或追加 TID 时，先把这页拆成一条「段的链」，把新 TID 合并进去、去重，再按几个尺寸常量把段重新分配打包，最后在临界区里把算好的页内容拷贝到缓冲区。不需要分裂时直接写一页；需要时把段的序列分给左右两页。
它只讲数据页本身的结构与修改，不讲怎么从键找到 posting tree 的根（那是 entry tree 的事），也不讲堆表可见性的判断。

## 数据结构长什么样


### 叶页的格式：段（posting segment）

一个数据叶页的页内容是一个「段」的序列。每个段的结构大致是：一个段头（`ItemPointerData` 的大小或一个有变长信息的首字节，记录这个段里 TID 的个数/字节长度）；后面是 TID 的差值编码：第一个 TID 原样存，后续每个 TID 编码成它与前一个的差值，差值按大小占 1、2、3 或 4 个字节（首字节的高位标志告诉读取方这个差值占几个字节）。段的第一个字节同时是「变长标志」：读方先看第一个字节就知道这个段一共有多少项。页的 opaque 里有与段相关的信息（例如最后一个段的偏移、段的数量或布局），页头的 `pd_lower/pd_upper` 与普通的页一样是行指针/数据区的边界。旧格式的页（没有分段）也有：从数据区读、用 opaque 里的最大偏移取 TID。页的标志里有「压缩」位（`GIN_DATA_LEAF_COMPRESSED` 之类）来区分。

### `PostingItem`：内部页的项

内部页里的每项是 `PostingItemData`，两个字段：`ItemPointerData key`（一个 TID：这个子树的 TID 都 ≥ 它，用一个 TID 作下界）与 `BlockNumber child_blkno`（孩子页的块号）。内部页的项按 `key` 升序；查找某个 TID 时二分这些 key 找到最后一个不大于它的项、跟着它的 `child_blkno` 下去。内部页没有普通行指针（或按固定大小的项排），`GinPageGetOpaque` 里有 `maxoff` 字段记项数。`GinDataPageAddPostingItem` 是在指定的位置插入一项：从最后一项开始把每个后继项向后挪一份，写入新项，更新 `maxoff` 与页头的数据区下界（`pd_lower` 等）。

### 段链与重打包的临时结构

修改叶页时代码并不是在页上原地改，而是先把这个页的内容拆成一条由 `leafSegmentInfo` 组成的双向链：每个段记录了它的原始字节、解码出来的 TID 数组（或段长度、TID 数）、以及「对这个段要做的动作」：`UNMODIFIED`（不动）、`INSERT`（新插入的 TID 形成的段）、`REPLACE`、`ADDITEMS`（与旧的合并过）、`DELETE`（删除了一些 TID）。此外还有待加入的新 TID 与要删的 TID 数组。重打包时按三个常量控制：`GinPostingListSegmentMaxSize`（段的最大字节数，超过就得切开）、`GinPostingListSegmentTargetSize`（重打包时大概希望达到的大小）、`GinPostingListSegmentMinSize`（小于它就考虑与相邻的段合并）。这些常量都定义为与页大小相关的数值，源码注释说明了它们之间的比例与理由。

### 页的标志与 opaque

数据页有自己的页类型标志（`GIN_DATA`）与一个 opaque（`GinDataPageOpaqueData`）：里面有 `maxoff`（页里项的最大偏移；对叶页是段的数量或相关计数，对内部页是 `PostingItem` 的个数）以及一个标志 `flags`，其中包含「叶页的数据是压缩段格式」的位（`GIN_DATA_LEAF_COMPRESSED`）。读取方首先要看这个标志决定按段解码还是按旧格式读。页头本身沿用通用的页头（`PageHeaderData`），有 `pd_lower`/`pd_upper` 这些字段 —— 但数据页的「行指针数组」与普通堆页的含义有差别，这里段与 `PostingItem` 的布局是 GIN 自己的约定。

## 机制是什么



GIN 将词项到堆元组 TID 的关联存放在 posting list；数据树叶页承载 posting tree 的叶端列表，内部页以 `PostingItem` 的键界和子块号导航。叶页可为压缩格式，读取时统一解码成有序 TID 数组；内部页则通过插入、删除 `PostingItem` 维护分支。

本机制只管理 posting tree 数据页上的 TID 序列及结构，不负责词项键到 posting tree 根的 entry tree 查找，也不替代堆可见性检查。调用者负责定位目标数据页并持有恰当 buffer 锁；本文件预备页映像后在 critical section 应用变更，持久化恢复由 GIN WAL redo 层负责。

数据页的基本问题是「如何在一页里有序存下许多 TID、且能局部地修改」。答案是用段：每段是一小串差值编码的 TID；修改只影响相关的几个段，重打包时再统一调整段的大小。段的存在多了一层「分块」：读取可以按段跳过、写入可以按段重组，但每段有头开销，所以又要控制段的数量。页与页之间由树（内部页的 `PostingItem`）组织，内部页的项很稀疏，主要是导航。

数据页的基本问题是「如何在一页里有序存下许多 TID、且能局部地修改」。答案是用段：每段是一小串差值编码的 TID；修改只影响相关的几个段，重打包时再统一调整段的大小。段的存在多了一层「分块」：读取可以按段跳过、写入可以按段重组，但每段有头开销，所以又要控制段的数量。页与页之间由树（内部页的 `PostingItem`）组织，内部页的项很稀疏，主要是导航。

## 怎么实现的



1. `GinDataLeafPageGetItems` 检查页是否压缩：压缩页根据首个 posting segment 及长度，按需跳过整个首值不大于 `advancePast` 的段，再解码剩余段；旧式未压缩页则从数据区和 opaque 的 `maxoff` 取得 TID，并复制到调用者数组。提示只跳过整段，返回结果仍可能包含小于界值的 TID，调用者需要再筛选。
2. 插入准备阶段把页拆解为 `disassembledLeaf` 的双向链段；每个 `leafSegmentInfo` 保存段内容、TID 数量及 `UNMODIFIED/INSERT/REPLACE/ADDITEMS/DELETE` 动作。新 TID 与对应旧段合并并去重，空页则直接形成新段。
3. 重打包按 `GinPostingListSegmentMaxSize`、target、min 三个源码常量控制段最大、目标和合并下限；超长段再切分，过小段尝试与后段合并。容量不够则计算左右分段边界，非建索引插入倾向均衡；尾部追加则倾向为后续追加预留空间。
4. 若能留在一页，先在临时结构中完成重编码和 WAL 数据准备，再进入 critical section 改写页、置脏并登记 WAL buffer。`GinDataPageAddPostingItem` 在内部页按 offset 移动后续条目、写入新的 `PostingItem` 并更新 `maxoff` 与数据区下界。
5. 若需分裂，叶页先构造左右临时页映像和右界；内部页则把旧条目、新条目及更新后的 downlink 合并后分配到两页。上层 GIN 树维护流程负责分配新页及递归插入 downlink。

关于为什么在读取时要「整段跳过」而不是「只跳过前方若干项」：段内是压缩的差值编码，要找到段内某个位置之前的最后一个 TID，只能从头解一遍；而如果整个段的首值都已经被越过了（都不大于 advancePast），就根本不需要解码它。这个「整段」的粒度让跳过的判断非常便宜（只需读首值），代价是段内粒度没法再做优化。反过来，如果段的首值大于 advancePast，那整段都接在后面（因为有序），可以整段解码后追加。

另一个是关于删除：删除一个 TID 时不需要重写整个页面 —— 它只是在对应的段里把这个值去掉（可能需要重新编码该段），或把段标为 `DELETE` 由重打包跳过。但如果一页上要删的 TID 很多（例如 VACUUM 一次扫过的死行），会一次性做（一组 TID 的批量删除），这样只需要重打包一次。

关于为什么在读取时要「整段跳过」而不是「只跳过前方若干项」：段内是压缩的差值编码，要找到段内某个位置之前的最后一个 TID，只能从头解一遍；而如果整个段的首值都不大于 advancePast，就根本不需要解码它。这个「整段」的粒度让跳过的判断非常便宜（只需读首值），代价是段内粒度没法再做优化。反过来，如果段的首值大于 advancePast，那整段都接在后面（因为有序），可以整段解码后追加。

另一个是关于删除：删除一个 TID 时不需要重写整个页面 —— 它只是在对应的段里把这个值去掉（可能需要重新编码该段），或把段标为 DELETE 由重打包跳过。但如果一页上要删的 TID 很多（例如 VACUUM 一次扫过的死行），会一次性做（一组 TID 的批量删除），这样只需要重打包一次。

还有一点是写入方与读取方的责任边界：读取方给出页与 `advancePast`，拿回一个数组，自己再筛；写入方拿到页与一组要增删的 TID，负责重编码与重打包，页的定位（这个键的 tree 在哪、哪个叶页包含这个 TID）由上层（`ginentrypage.c` 与 `gindatapage.c` 里更高层的 `ginInsertItemPointers` 等）完成。

## 一次操作里数据怎么变


### 读一个叶页

`GinDataLeafPageGetItems(page, &nitems, advancePast)`：先看页的 opaque 里的压缩标志。

- 压缩页：从第一个段开始，读其首字节（变长标志）得到段长度。若这个段里第一个 TID 都「不大于」`advancePast`，则整个段都已经被越过了 —— 跳过整段（不解码）。否则解码这个段：读第一个 TID，其后每个 TID 用上一个加上解出的差值得到；直到读出的 TID 大于 `advancePast` 的项开始，把它们放进返回数组（或在 `advancePast` 无效时全部返回）。逐段继续直到所有段。
- 未压缩的旧格式页：从数据区按旧的 TID 数组格式读出（用 opaque 的 `maxoff` 之类），构造返回数组。

返回的是一个 TID 数组（若调用者要求复制，则分配新内存；否则可能直接指向解码后的临时缓冲）。注意「跳过整段」判断只看段的首值：一个段的首值可能确实不大于 `advancePast`，但段里后面的项呢？那一定更大（段内有序）—— 首值都不大于 advancePast 时整段确实都被越过；反之首值大于 advancePast 时整个段都在它之后（也成立）。如果首值恰好…… 这判断在注释里特意提了：它只能整段跳过，不能保证返回的每一项都大于 advancePast（解码是从段首开始的），调用者需再筛。

### 修改一个叶页：从段链到新页

以「插入一组 TID」为例（`ginInsertItemPointers` 等上层调用）：

1. 如果页是空的或原本没有段：直接由新的 TID 形成几个段（按尺寸切分）。否则先把页解码成段链。
2. 把新 TID 排序后与链中的段逐个合并（`mergeItemPointers` 或类似合并去重的辅助）：对每个段，判断新 TID 与它的 TID 范围的关系 —— 落在范围外就按相对顺序形成新段或与某个段合并；落在范围内就把它并入这个段（该段标成 `ADDITEMS` 或重建），若有重复的 TID 则去掉。删除同理：标记 `DELETE` 或生成过滤后的段。
3. 重新打包：依次看每个段（合并后形成的或原来的）。若段超过最大尺寸，就要按 TID 的边界切成若干段（不能在段内切，至少要保证每个段首是某个 TID）；若一个段太小，试着把它与后面的段合并（只要合并后不超过最大尺寸）。
4. 计算打包后的字节数：若能放进一页（空间足够），就构造新页：初始化页头与 opaque，把段逐段写进数据区，更新行的布局与最大偏移等；然后按协议写 WAL 并把页内容应用。若放不下，就需要分裂（见下）。
5. 应用与 WAL：先在临时内存里准备好页的新映像以及重放所需的记录数据（例如记录里带上正在做的段序列或「旧段到新段」的描述），再进入临界区把页拷贝、设 LSN、标脏并登记记录。所以一页的内容要么是旧样子、要么是完整的新样子，不会出现中间状态。

### 分裂

如果重打包后的一串段放不进一页，需要把这段序列分成两部分。算法在段的边界上枚举切分位置，按场景选：
- 普通插入：尽量让两边的字节数均衡（约一半），受两侧最小/最大尺寸约束；
- 尾部追加（新 TID 大于页中全部 TID）：允许左边装得更多（大约四分之三容量），给后面继续追加留出右边；
- 建索引（bulk build）：尽量把左边填满。

切分点决定后，得到一个「右界 TID」（右半部分的第一个 TID）。把这个右界与右页的块号作为新的 `PostingItem`，由上层的 GIN 树维护逻辑插进内部页（可能再引起内部页的分裂）。叶页自身只负责把段分别放到左右两个页映像里，然后分别应用并写 WAL 记录（记录两个页的变化，通常还包括它们的兄弟链接/父页 downlink 修改）。

### 内部页的修改

内部页的项是 `PostingItem`。插入一个 downlink：`GinDataPageAddPostingItem(page, item, offset)` 在指定位置插入 —— 若当前项数少于允许的最大数（由页的空间算），把偏移之后的项（从最后一项开始）各往后挪一格，写进新的 `PostingItem`，更新 opaque 的最大偏移与页头的下界。若放不下，就把原来的项与新的项合并成一个有序列表，在中间找一个边界，把一半放到新的右页，一半留在原页 —— 同时向上插入「右页的最小 key 与块号」。内部页的分裂与叶页一样：先构造两个临时页映像，再在临界区里改。

## 边界与常见误解


- 以为一个键对应的 posting tree 是一串 TID 不分页：不是，TID 多了要建树，叶页与内部页各有自己的结构。
- 以为叶页里的 TID 是原样存的一串数值：不是，是分段加差值变长编码。
- 以为读一个叶页要解整页：不一定，传入 `advancePast` 时可以整段跳过旧段；但跳过后返回的数组里仍可能含 ≤ advancePast 的项，调用者需要再筛。
- 以为页修改是直接在缓冲页上逐项改：不，先拆成段链、重组、算好结果、在临时页里拼好，临界区里只做拷贝与标记。
- 以为分段大小是随意的：不是，有三个常量（最大、目标、最小）控制，超长的段要切、过小的段要合。
- 以为分裂就在段中间一刀切：不会，切分只能在段边界（即 TID 的边界）上进行。
- 以为各种情况的分裂都是对半分：不是，追加场景左页可约到四分之三，建索引尽量填满左页。
- 以为 posting tree 的 key 就是某个 TID：内部页的 `key` 是子树中最小 TID 的下界（具体约定由源码的 PostingItem 语义决定），用来做二分导航。
- 以为叶页与内部页的修改流程一样：页内布局与各项的表示不同（TID 段 vs PostingItem），但「先临时构造再临界区应用」的思路相同。
- 以为数据页的 WAL 记录里是整页镜像：不一定，也可能是描述增删项与段的操作，由 GIN 的 redo 解释。
- 以为数据页会检查 TID 指向的堆行是否可见：不会，它只存 TID。

## 关键取舍


- 源码事实：压缩叶页拆成多个 posting segment，常量把 segment 控制在有限字节区间；较小段便于随机访问，代价是段头开销和更多边界管理。单个超大 posting list 虽省结构开销，却会让随机查找解码工作扩大。
- 源码事实：尾部追加在无法一页容纳时可把左页目标控制在约四分之三容量；普通插入则趋向两页平衡，build 过程可尽量填满左页。架构推论：这在顺序追加预期与一般后续负载之间折中，避免每次追加都立即产生低利用率新右页。
- 源码事实：预备阶段不修改原 buffer，真实提交在 critical section 内进行；这避免页分裂计算或分配失败时把部分构造状态暴露为已修改页面。代价是需要临时页映像及额外内存拷贝。

- **分段 + 差值变长编码**：一页能装下大量 TID；代价是读取需要解码、修改需重编码段。
- **段有大小上下限（三个常量）**：既控制头开销又不让单段过长；代价是重打包要切分合并段。
- **读取时按 advancePast 整段跳过**：跳过判断很便宜；代价是不能在段内提前停止（只能解码整段）。
- **按场景选择分裂策略（均衡/给追加留空/填满）**：不同负载下页的利用率合理；代价是分裂逻辑多分支。
- **先构造临时页映像，临界区里应用**：临界区内不会失败；代价是需要额外的内存与拷贝。
- **内部页用 PostingItem 而非完整 TID 列表**：导航结构简单；代价是更新时需移动其后的项。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/gin/gindatapage.c` | `GinDataLeafPageGetItems` | 解码 posting leaf 的 TID，支持跳过完整 segment 的定位提示 |
| `src/backend/access/gin/gindatapage.c` | `GinDataPageAddPostingItem` | 在内部页插入子树指针并同步 opaque 条目数及标准页边界 |

- `src/backend/access/gin/gindatapage.c`：`GinDataLeafPageGetItems`、`GinDataPageAddPostingItem`、`GinDataPageSplit`、重打包与段链相关函数。
- `src/backend/access/gin/ginpostinglist.c`：posting list 的编码/解码（`ginCompressPostingList`、`ginPostingListDecodeAllSegments`、`ginMergeItemPointers` 等）。
- `src/include/access/gin_private.h`：`PostingItemData`、`GinDataPageOpaqueData`、页标志与相关常量。
- `src/backend/access/gin/ginvacuum.c`：vacuum 时对数据页的批量删除。

- `src/backend/access/gin/gindatapage.c`：`GinDataLeafPageGetItems`、`GinDataPageAddPostingItem`、`GinDataPageSplit`、重打包与段链相关函数。
- `src/backend/access/gin/ginpostinglist.c`：posting list 的编码/解码（`ginCompressPostingList`、`ginPostingListDecodeAllSegments`、`ginMergeItemPointers` 等）。
- `src/include/access/gin_private.h`：`PostingItemData`、`GinDataPageOpaqueData`、页标志与相关常量。
- `src/backend/access/gin/ginvacuum.c`：vacuum 时对数据页的批量删除。
- `src/backend/access/gin/ginutil.c`：页的初始化与 flag 设置。

## 参考


- [PostgreSQL 文档：GIN 索引](https://www.postgresql.org/docs/current/gin.html) —— 说明 GIN 倒排索引和 posting list 的总体用途。
- [PostgreSQL 官方源码：GIN 数据页](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/gindatapage.c) —— 支撑叶页 posting segment 读写与拆分实现。

- [PostgreSQL 源码：gindatapage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/gindatapage.c)
- [PostgreSQL 源码：ginpostinglist.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginpostinglist.c)
- [PostgreSQL 官方文档：GIN 索引](https://www.postgresql.org/docs/current/gin.html)
- [PostgreSQL 官方文档：GIN 内部结构（源码注释）](https://www.postgresql.org/docs/current/gin.html)

## 与主核 / AI 的关系


暂无直接对应。主核可借鉴“排序列表分段、以页边界作导航”的结构思路，但其 TID 语义、WAL 与并发协议不能由此页直接替代。

数据页是「压缩的块内列表」与「树结构」的结合：段内用差值编码压缩有序整数、段的边界给了修改与读取的粒度；页间的树（PostingItem）把很多这样的页组织成一个整体。这种「块内有序压缩 + 块间索引」的分层，可以推广到任何需要存「大量有序整数且要局部修改」的场景：块内的压缩牺牲了随机定位，块间的索引弥补了跨块的查找。

