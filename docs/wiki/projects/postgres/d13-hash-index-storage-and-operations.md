---
project: postgres
feature: hash-index-storage-and-operations
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/hash/hash.c
    symbols: [hashbuild, hashinsert, hashgettuple]
  - path: src/backend/access/hash/hashpage.c
    symbols: [_hash_getbuf, _hash_getinitbuf]
  - path: src/backend/access/hash/hashovfl.c
    symbols: [_hash_addovflpage, _hash_freeovflpage]
---

# Hash 索引操作与溢出页

<figure class="wiki-viz" data-viz="postgres-d13-hash-index-storage-and-operations" data-kind="flow-chart" data-title="哈希索引：桶、溢出页链与动态扩展"></figure>

## 一句话职责


Hash 索引把键映射到可扩展 bucket，并以溢出页链保存冲突 bucket 中的索引项。

哈希访问方法只实现等值索引：`hashinsert` 把键哈希成 32 位码连同 TID 存入由其低位决定的桶（主页 + 溢出页链），`hashgettuple` 沿桶链找 hash code 相等的候选并要求 recheck；`_hash_expandtable` 按需把一个桶分裂成两个，`_hash_addovflpage` 从 bitmap 找空闲块或在文件尾扩展新溢出页。

## 先讲个场景


Hash 索引是 PostgreSQL 里最简单的一类索引：它只服务一件事 —— 给出一个值，找出等于这个值的行。它不能做范围查询，也不能按顺序返回结果。正因为任务单一，它的结构非常直接：对要索引的值算一个 32 位的哈希码，把「这个哈希码 + 堆行位置」作为索引项；索引按哈希码的低位把项分到若干个「桶」（bucket）里，每个桶由一页（主页）加若干溢出页组成一个页链。
查询时，对查询的值也算同一个哈希码，算出它该去哪个桶，然后把这个桶的页链从头读一遍，把哈希码相等的索引项都当作候选返回。为什么只是「候选」？因为哈希会把不同的值映到同一个码（碰撞），而且索引为了小，根本不存原始值 —— 所以必须设 `xs_recheck` 让回表时用原始值再比较一遍。这也意味着哈希索引的结果永远是近似的，执行器要配合重检。
除了桶的页链之外，索引还有两个特殊的页：第 0 块的 metapage（存桶的数量、掩码、溢出页的 bitmap 等）和若干 bitmap 页（标记哪些块是正被使用的溢出页，用来复用被释放的溢出页）。随着索引增大，桶需要「分裂」：桶数从 2^k 变为 2^(k+1) 的过程中，逐步地把旧桶分成两个。
这一页讲哈希索引的结构与操作：桶与溢出页的页链、metapage 与 bitmap 页的字段、读页的辅助与检查、插入与扫描的流程、桶的扩展与溢出页的分配释放。它不负责原始键的比较与堆元组可见性，那些在回表时做。

## 数据结构长什么样


### 哈希索引的元组

索引的 `pg_index` 上定义了两个属性（`hash` 操作符类）：一个 `int4` 的 hash code（对原始值调用操作符类的哈希函数得到的 32 位值）与堆 TID（存在元组头的 `t_tid` 里）。所以一个哈希索引项其实很小：8 字节的 `IndexTupleData` 头里放 TID，加上一个 4 字节的 hash code。哈希索引还会使用一种「dead 标记」的元组（在 `LP_DEAD` 的项里放一个只有头的占位元组），用于标记已确认死亡的项。

### 页的 opaque：`HashPageOpaqueData`

每个哈希页（元页、桶页、溢出页、bitmap 页）都在页的 opaque 位里有一个结构：`prev` 与 `next`（前一个/后一个同属一个桶的页的块号；主页的 prev 是无效的）、`bucket`（这个页属于哪个桶的编号）、`high_mask` 与 `low_mask`（该桶编号在分裂过程中的掩码，用于判断桶是否还在旧的那一轮）、`level`（层级）、`page_id`（页类型的魔数：`LH_META_PAGE`、`LH_INDEX_PAGE` 或桶页、`LH_BUCKET_PAGE`、`LH_OVERFLOW_PAGE`、`LH_BITMAP_PAGE`）与 `flag`（标志，如 `LH_PAGE_FREE` 等）。`next` 就是「溢出页链」的下一块号：主页的 `next` 指向它的第一个溢出页（若有），溢出页的 `next` 指向下一个溢出页。桶的「尾页」就是链上最后一个溢出页（或主页）。读页的辅助函数靠 `page_id` 来校验页类型是否正确。

### `HashMetaPageData`（metapage，块 0）

它包含：`hashm_magic`、`hashm_version`、`hashm_blkno`（这个 metapage 的块号）、`hashm_bmsize`（每个 bitmap 页的位数？相关的大小）、`hashm_bmshift`（块号到 bitmap 位位置的移位）、`hashm_maxbucket`（当前定义的最大桶号）、`hashm_highmask`（对当前桶数 -1 的掩码，即 `2^(k+1)-1`）、`hashm_lowmask`（旧一轮的掩码，即 `2^k-1`）、`hashm_ffactor`（填充因子）、`hashm_ntuples`（估计的元组数）、`hashm_nmaps`（bitmap 页的数量）、`hashm_mapp` 数组（bitmap 页的块号：每个条目是一个 bitmap 页）、还有 `hashm_spares`（当前轮已分配的溢出页数）。它还有 `hashm_firstfree` 等历史字段。主要用途是：给 bucket 编号映射到「它所在的那一轮」（用 maxbucket、highmask 判断），以及记录 bitmap 页的位置。metapage 的修改都受它的排他锁保护。

### bitmap 页

它是一页普通的页，内容被当作一个位数组：第 i 位为 1 表示「第 i 个块是正在被使用的溢出页」。块的位位置由块号与 `hashm_bmshift` 换算成「第几个 bitmap 页」与「页内第几位」。分配溢出页时，算法从 bitmap 中找一个 0 位（特别是「最近释放过的」页），没有就向文件尾扩展一个新块；释放溢出页时把对应的位置 0。这样被释放的溢出页不会还给操作系统，只是等待下一次被分配 —— 文件的大小只增不减。

### 页的三种角色与它们共用的字段

哈希索引里一共有四类页，但除了 metapage 与 bitmap 页之外，真正装数据的是两类：bucket 主页（一个桶的第一页）与 overflow 页（同一个桶多出来的页）。它们共用同一种页头 opaque（`HashPageOpaqueData`）：都有 `prev` 与 `next` 两个相邻页的块号、`bucket`（所属桶编号）、`level`（层级）、`page_id` 与 `flag`。主页的 `prev` 无效，`next` 指向该桶的第一个溢出页（若有）；溢出页的 `prev` 指回前一页、`next` 指向下一页。这样，从主页出发沿 `next` 可以走完整个桶，从尾页沿 `prev` 可以往回走 —— 双向链是溢出页释放时能「把剩余项搬到前一页」的基础。

读到某一页时，靠 `page_id`（魔数）与 `flag` 就能判断它是什么角色：`LH_META_PAGE`、`LH_BUCKET_PAGE`、`LH_OVERFLOW_PAGE`、`LH_BITMAP_PAGE` 等等。若读到的页类型或魔数不对，`_hash_checkpage` 直接报错 —— 哈希索引的读页路径没有「可能是别的什么页」的余地。

### 为什么需要两套掩码

桶的编号是从哈希值里取低位得到的，取多少位由「当前桶数」决定。桶数在 2^k 与 2^(k+1) 之间时，情况是：编号较小的那一半桶已经被拆过（它们是「新」的），编号较大的一半仍是旧的。判断一个哈希值属于哪个桶，要分两种情况：把哈希值分别与 `highmask`（新掩码）和 `lowmask`（旧掩码）相与，看结果的桶号；落在已拆过范围内的桶要用 `highmask`，否则用 `lowmask`。这套「高位判定」之所以能用，是因为桶的编号是由哈希码的**低位**取的：把 2^k 个桶扩到 2^(k+1) 个，只是多看了一位哈希码，因此每个旧桶里的项恰好被分到「原编号」与「原编号 + 2^k」两个桶。这就是渐进扩展的数学基础，也解释了为什么查找、插入、拆分都围绕这两套掩码来做判断。

## 机制是什么



Hash AM 只支持等值检索，索引 tuple 存储 hash code 与堆 TID；同 bucket 的项放在主 bucket 页及零到多个 overflow 页链中。metapage 保存 bucket 数量、mask 和 overflow 空间映射，扫描由 hash code 计算 bucket 后沿页链找候选项，因 hash code 可能碰撞，结果需要重新检查。

本机制负责 bucket 数据页、溢出页分配/释放与主要 build/insert/scan 入口，不负责键的原始值比较、堆可见性或一般排序。页访问 helper 只保证 buffer pin、读写锁及页类型校验；bucket 拆分及扫描期间的维护约束需与 cleanup lock、WAL 一起遵守。

哈希索引把「值」直接映射到「桶」，于是等值查找只需读一个桶（通常一页）而不是从根到叶地走一棵树。它的结构因此非常扁平：metapage 说桶在哪里、有多少，桶是页链，页里只放 hash code 与 TID。代价是它只能等值、不能范围（哈希破坏了顺序），而且要处理碰撞（用 recheck）。另一个代价是「桶的个数需要动态增长」：数据量增加时桶太少会让页链变长，所以要把桶一分为二，而分裂期间新旧桶同时存在 —— 这就是为什么要维护两套掩码（high/low mask）以及用「一轮一轮」的方式扩展（所有旧桶都分过之后才进入下一轮）。

哈希索引所承载的操作只有三类：插入一个（哈希码，TID）的索引项、按哈希码扫描一个桶链、以及桶与溢出页的维护（扩展与清理）。它没有「范围扫描的前进/后退」、没有排序输出、也没有多列的复合比较 —— 键被哈希后成了一个无序的整数集合。

## 怎么实现的



1. `hashbuild` 先按估计行数调用 `_hash_init` 建立 metapage、初始 buckets 与 bitmap page；当预估规模达到排序阈值时先 spool，再按 bucket 排序写入，降低散乱访问。
2. `hashinsert` 通过 `_hash_convert_tuple` 得到 hash code，组装索引 tuple 和堆 TID，再交给 `_hash_doinsert`。目标 bucket 由缓存的 metapage masks 映射，常用元数据缓存减少每次寻址都读 metapage。
3. `hashgettuple` 把 `xs_recheck` 设为 true，经 `_hash_first` / `_hash_next` 遍历目标 bucket 链；dead tuple 可延迟记录并在离开页时统一处理。
4. `_hash_getbuf` 用 `ReadBuffer` 读取已存在块，按参数加 buffer lock，再执行 `_hash_checkpage`；`_hash_getinitbuf` 则对已存在块 zero-and-lock 后初始化。二者均禁止 `P_NEW`，扩展索引需走新页分配路径。
5. bucket 需要扩展时 `_hash_expandtable` 持 metapage 写锁，并尝试对旧 bucket 获取 cleanup lock；新 bucket 主页准备好后记录拆分状态，再遍历旧链把属于新 bucket 的项搬过去，最后清除进行中标志并标记旧 bucket 待 split cleanup。
6. `_hash_addovflpage` 先锁 bucket tail，再锁 metapage 并检索 bitmap 的空位；找不到可复用页则扩展关系。critical section 中同时更新 bitmap/metapage、overflow 页 header、前页 `hasho_nextblkno` 并写一个 WAL 记录，随后按调用约定释放或保留 primary pin。
7. VACUUM 清理时 `_hash_freeovflpage` 把待保留项移入写页，修复双向链邻接指针、重置被释放页并清空 bitmap bit；这些变化与 WAL 一体化，避免恢复后重复项或链断裂。

关于 bitmap 页的作用再说一句：哈希索引的溢出页来自两处 —— 向文件尾扩展分配新的块，或者复用以前释放过的溢出页。要能复用，就必须记住哪些块是「曾经分配出去、现在空闲」的。bitmap 页就是干这个的：位 1 表示正在使用，位 0 表示空闲（或从未用过？）。它们的页号记录在 metapage 的数组里。每增加一个可能用到的新块范围，就适当地准备好相应的 bitmap 页。

关于扩展的顺序：一个常见的概念是哈希索引的桶经过多轮裂变（从 2^k 到 2^(k+1)）后，桶数总是 2 的幂；「正在扩展」时的桶数介于 2^k 与 2^(k+1) 之间：前一半的桶已经拆过（它们本质上是「新」的，其编号的高位决定了它与旧桶的关系），后一半还没有。源码用 `hashm_maxbucket`、`highmask`、`lowmask` 三者来表达这一点：对哈希值应用掩码来确定它属于哪个桶，未拆的桶用旧掩码、已拆的桶用新掩码。

再加一句关于扫描与更新：插入时 `_hash_doinsert` 要沿桶链查重，如果页满了还可能先尝试把页上的 dead 项清掉（`_hash_vacuum_one_page` 一类的操作）再决定是否加溢出页；这与 B 树的「先回收 dead 项再分裂」是同一个思路。而扫描一侧用 `kill_prior_tuple` 把已确认死亡的项标成 dead，则让后续扫描少读一些项。

## 一次操作里数据怎么变


### 读一个页

`_hash_getbuf(rel, blocknum, access, flags)`：`ReadBuffer(rel, blocknum)`（拿到 pin，可能从磁盘读入），按 `access`（`HASH_READ` 或 `HASH_WRITE`）调用 `_hash_checkpage` 来校验页类型与魔数（不对则报「不是一个哈希索引页」的错误）。它之后由调用者加锁（或用 `_hash_getbuf` 已带的锁标志）拿到缓冲的锁。`_hash_getinitbuf` 用来「把某个已分配但未初始化的块变成新的页」：它对那个块做 `ReadBufferExtended` 的 zero-and-lock（清零并锁住）并做页初始化。`_hash_relbuf(rel, buf, access)` 释放锁与 pin（按 access 选的锁模式）。这两个函数都刻意不接受 `P_NEW`（用 `ReadBuffer` 的 `P_NEW` 去扩展文件）—— 扩展文件必须走哈希自己分配页的路径（因为要多写一条 WAL 记录、并设置 metapage 的字段等）。

### 插入

`hashinsert(rel, values, isnull, heap_t_ctid, heapRel, ...)`：先 `_hash_convert_tuple`（对索引列的值调操作符类的哈希函数，得到 32 位的哈希码），然后构造一个只含哈希码和 TID 的索引元组，调 `_hash_doinsert`。

`_hash_doinsert(rel, itup, heapRel, ...)`：从 metapage 读取（或从本地缓存读取）当前桶映射，由哈希码计算桶号（`bucket = hash & highmask`，若结果大于 maxbucket 则用 lowmask 重算，这是桶正在分裂时的处理）。如果算出的桶号还不存在（超过 maxbucket），先调用 `_hash_expandtable` 去建新的桶。拿到那个桶的主页缓冲（加锁），扫描它和它的溢出链，看是否已经有相同的 hash code + TID 的项（避免重复插入；若找到并且该项已被标为 dead，就把它复活）。若页空间不足，则 `_hash_addovflpage` 给这个桶加一个溢出页（并把新项放在那个新页里）；若页上有已确认死亡的项，也可以先清理它们以腾出空间。写入时按 `RelationNeedsWAL` 写一条 `XLOG_HASH_INSERT` 的记录，设页 LSN、标脏。

### 扫描

`hashgettuple(scan, dir)`：设置 `xs_recheck = true`（总是），然后（第一次）调用 `_hash_first`：根据扫描键（一个等值条件）的值算哈希码，算出桶；读主页，建立扫描的「当前页、当前偏移」状态。每次 `hashgettuple` 调用：从当前位置之后找下一个 hash code 相等的项 —— 如果找到了就把它交给上层（`scan->xs_heaptid` 填好，返回真）。若这一页找完了就去溢出链的下一页（`next` 块号）。若整个链读完则返回假。若上一次返回的项被上层标了 `kill_prior_tuple`（它指向的堆行已死），B 树式地：在离开那一页之前给那一项打个 dead 标记（`_hash_kill_items` 或类似函数，向页里写入 dead 标记）；跳过已标死的项。哈希索引的扫描不支持反向（只有正向）。

### 桶的扩展

`_hash_expandtable(rel, metapageBuf)`：要分裂的「旧桶」由 `hashm_maxbucket` 相关的指针（`hashm_highbucket`？实际是记录要扩展的位置）决定 —— 桶号从 0 开始一轮一轮地拆。过程：
1. 对 metapage 加写锁（调用者通常拿着它的缓冲）。确认要拆的旧桶。
2. 尝试对旧桶的主页获取 cleanup lock（`_hash_bucket_cleanup_lock` 之类）：如果拿不到（有并发读或别的操作），放弃这次扩展（释放锁并返回）—— 插入者之后还可以再试。
3. 分配一个新桶的主页（`_hash_alloc_buckets` 或复用），初始化它的页头（bucket 号、层级等）。
4. 旧桶与新桶的页头先记下「正在拆分」的标记（`LH_SPLIT_INPROGRESS` 或 high/low mask 的更新顺序）。这样扫描会因为看到这个状态而在两个桶之间正确查找（一个旧桶中的项可能正在被移到新桶，扫描者会用 lowmask 与 highmask 判断两个桶都要看？实际的机制是：把 metapage 的 maxbucket 先加一 并更新 mask，然后扫描者按新 mask 算桶，可能落到新桶；旧桶还未清空也没关系，因为扫描者用旧桶的「上一轮」桶号去查）。
5. 遍历旧桶的所有页，把哈希落在新桶的项（判断：用 highmask 与 lowmask 算）移到新桶的页。
6. 标记旧桶为「待 split cleanup」（供 vacuum/cleanup 完成），清除进行中标志，缩小旧桶的掩码到新一轮。
7. 更新 metapage 的 maxbucket、mask、spare 计数。如果所有旧桶都拆过一遍，一轮扩展完成，层数加一。

### 溢出页：分配与释放

`_hash_addovflpage(rel, metapagebuf, buf)`：先锁住指定 bucket 的尾页（`buf` 是当前尾页或主页，沿 next 找到尾页），再拿 metapage 的写锁。在 bitmap（`_hash_find_freebit`）里找空位：有就取该位对应的块号；没有就 `_hash_alloc_segment` 扩展关系（往往一次扩展若干个块），并把新块的位清为可用。然后在临界区里：在 bitmap 中置位；增加 metapage 的 `hashm_spares`；初始化新页的页头（类型为溢出页、bucket 号、prev=尾页、next=无效、level 等）；把旧尾页的 `next` 改为新页的块号；写一条 WAL 记录（把这几处修改一起记下，重放后一致）。结束临界区后按约定释放锁（可以保留 bucket 页的 pin 给调用者用）。`_hash_freeovflpage(rel, bucketbuf, ovflbuf, ...)`：VACUUM 在清理溢出页时，先把该页里仍有效的项搬到别的页（前一页或新分配一个写页），修复链表的 prev/next 指针，重置被释放页的页头为「空闲」，清 bitmap 位，减少溢出计数，并一起写 WAL。该页不归还文件，留待 `_hash_addovflpage` 再次分配。

## 边界与常见误解


- 以为哈希索引也可以做范围查询：不能，它只按哈希码找桶，哈希不打乱范围。
- 以为哈希索引存了原始键：不，只存 32 位的 hash code 与堆 TID；所以要 recheck。
- 以为 hash code 相等就是同一个值：不是，碰撞会让不同值共享一个码，所以要回表比较原值。
- 以为桶只有主页：不是，一个桶可以有零到多个溢出页，串成一个链。
- 以为被释放的溢出页会让文件变小：不会，释放只是清 bitmap 位留待复用。
- 以为读写一个哈希页可以直接用 ReadBuffer 的 P_NEW 来扩展：不允许；扩展必须经哈希自己的分配路径（要写 WAL、改 metapage/bitmap）。
- 以为一个桶被分裂时总能立即完成：拿不到旧桶的 cleanup lock 就放弃这次扩展，以后再试。
- 以为扫描时桶的编号是固定算出来的：不是，桶在整个扩展过程中会有「旧一轮」与「新一轮」两个掩码，扫描者据此判断项可能在哪个桶（正在分裂的桶可能两侧都有）。
- 以为扫描时会逐项比较原始键：不会，它只比 hash code；原值由回表时比较（recheck）。
- 以为哈希索引支持反向扫描（配合 ORDER BY 的 Backward）：不支持，只有正方向。
- 以为溢出页的 WAL 是分开写的（先分配页、后链接）：`_hash_addovflpage` 尽量用一条记录把页的初始化、bitmap/metapage 的修改与链表的更新一起记下。

## 关键取舍


- 源码事实：Hash AM 只保存 hash code，所以扫描总是有损并要求 recheck；相比保存原始键和比较排序，结构更紧凑且专注等值查找，代价是碰撞候选必须访问堆复核。
- 源码事实：overflow 页用 bitmap 复用而非删除后缩短文件；复用减少反复扩展文件，但分配需要维护 metapage、bitmap 与页链之间的一致性。
- 源码事实：overflow 分配尽量用单一 WAL 记录原子记录新页与 bucket 链接。拆成“先分配、后链接”两个记录可减少同时持锁的页面数，但若中间崩溃会遗留已分配却未链接的页。
- 源码事实：`_hash_expandtable` 获取不到旧 bucket cleanup lock 时可放弃本次 split；源码将此描述为无害，后续插入可再尝试。立即等待会阻塞扫描或并发维护，放弃则以暂时延迟扩容换取更短锁等待。

- **只存 hash code**：索引项极小（12 字节上下），查找只要读一个桶链；代价是必须有 recheck（候选不一定是匹配）。
- **桶 = 主页 + 溢出页链，页数可变**：处理一个桶里项多的情况；代价是链变长后查找要读更多页。
- **溢出页用 bitmap 复用而不缩短文件**：分配快、文件不缩；代价是占用的文件空间不一定回还。
- **两套掩码的渐进扩展**：扩展时不必停下来重建整棵索引；代价是查找与插入都要判断新旧桶的关系。
- **扩展拿不到 cleanup lock 就放弃**：不阻塞扫描；代价是可能延迟扩容（插入依旧要找到桶，桶可能因未扩展而长）。
- **一条 WAL 记录覆盖页初始化 + 链表 + bitmap/metapage 变化**：重放一致、不会出现半截状态；代价是同时在临界区里改多个结构。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/hash/hash.c` | `hashbuild` | 初始化索引并选择直接写入或 bucket 排序 spool 构建 |
| `src/backend/access/hash/hash.c` | `hashinsert` | 转换键、形成索引 tuple 并调用底层插入 |
| `src/backend/access/hash/hash.c` | `hashgettuple` | 执行扫描推进并声明结果需堆端 recheck |
| `src/backend/access/hash/hashpage.c` | `_hash_getbuf` | 读取现存 hash 页、取得所需锁并校验类型 |
| `src/backend/access/hash/hashpage.c` | `_hash_getinitbuf` | 读取并初始化现存块，供从零重用页 |
| `src/backend/access/hash/hashovfl.c` | `_hash_addovflpage` | 分配/复用 overflow 页并原子接入 bucket 链 |
| `src/backend/access/hash/hashovfl.c` | `_hash_freeovflpage` | 从链中摘除溢出页、搬移项并释放 bitmap 配额 |

- `src/backend/access/hash/hash.c`：`hashbuild`、`hashinsert`、`hashgettuple`、`hashbeginscan`、`hashrescan`、`hashendscan`。
- `src/backend/access/hash/hashpage.c`：`_hash_getbuf`、`_hash_getinitbuf`、`_hash_checkpage`、`_hash_expandtable`。
- `src/backend/access/hash/hashovfl.c`：`_hash_addovflpage`、`_hash_freeovflpage`。
- `src/backend/access/hash/hashutil.c` 与 `src/include/access/hash.h`：`HashMetaPageData`、`HashPageOpaqueData` 与工具函数。

- `src/backend/access/hash/hash.c`：`hashbuild`、`hashinsert`、`hashgettuple`、`hashbeginscan`、`hashrescan`、`hashendscan`。
- `src/backend/access/hash/hashpage.c`：`_hash_getbuf`、`_hash_getinitbuf`、`_hash_checkpage`、`_hash_expandtable`。
- `src/backend/access/hash/hashovfl.c`：`_hash_addovflpage`、`_hash_freeovflpage`。
- `src/include/access/hash.h`：`HashMetaPageData`、`HashPageOpaqueData` 与 `LH_*` 页类型常量。

## 参考



- [PostgreSQL 文档：Hash 索引](https://www.postgresql.org/docs/current/hash-index.html) —— 说明 Hash 索引等值查找和 hash code 存储特征。
- [PostgreSQL 官方源码：Hash 溢出页管理](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hashovfl.c) —— 支撑 overflow 页分配、链维护及回收实现。

- [PostgreSQL 官方文档：哈希索引](https://www.postgresql.org/docs/current/indexes-types.html)
- [PostgreSQL 源码：hash 目录](https://github.com/postgres/postgres/tree/master/src/backend/access/hash)
- [PostgreSQL 源码：hashpage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hashpage.c)
- [PostgreSQL 源码：hashovfl.c](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hashovfl.c)

- [PostgreSQL 官方文档：索引类型](https://www.postgresql.org/docs/current/indexes-types.html)
- [PostgreSQL 源码：hash 目录](https://github.com/postgres/postgres/tree/master/src/backend/access/hash)
- [PostgreSQL 源码：hashpage.c](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hashpage.c)
- [PostgreSQL 源码：hashovfl.c](https://github.com/postgres/postgres/blob/master/src/backend/access/hash/hashovfl.c)

## 与主核 / AI 的关系


暂无直接对应。若主核采用哈希 bucket 与链页，需另行定义哈希碰撞复核、扩容一致性和回收协议，不能仅复制页链结构。

哈希索引是一个「简单结构 + 动态重整」的案例：桶哈希表人人都懂，但让它在一个并发数据库里可靠地工作，需要处理碰撞（recheck）、页链（溢出页）、桶数的动态增长（渐进扩展与两套掩码）、空间复用（bitmap）与崩溃一致性（一条 WAL 覆盖多处修改）。这里的每个设计都值得在其他「可增长的哈希」实现里对照。

