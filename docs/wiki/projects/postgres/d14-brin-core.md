---
project: postgres
feature: brin-core
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/brin/brin.c
    symbols: [brininsert, brinbeginscan]
---

# BRIN 扫描与维护

<figure class="wiki-viz" data-viz="postgres-d14-brin-core" data-kind="flow-chart" data-title="BRIN：块范围摘要、逆映射与扫描"></figure>

## 一句话职责


BRIN 以堆页范围为单位保存摘要，快速排除不可能匹配的范围并把候选堆页交给 bitmap 扫描。

BRIN 是块范围索引：每 `pages_per_range` 个堆页存一条按列的摘要（`minmax` 的 min/max 等），插入时 `brininsert` 只把新值并入已有摘要（没有摘要则跳过），扫描时 `bringetbitmap` 逐范围问 opclass `consistent`，不能排除的整段页作为 lossy 页加入位图；摘要由 VACUUM 或 `brin_summarize_range` 通过扫描整段建立，reverse map 记录每个范围的摘要位置。

## 先讲个场景


BRIN（Block Range Index）处理的是「一种很常见的表」：按时间或序列顺序写入的日志。这样的表里，最新的行在最后一页，旧的行在前面，某一列（比如时间戳）的取值与其物理位置几乎单调相关。查询「最近一小时的数据」时，真正需要读的页只是末尾的少数几页。
要给这样的表做索引，B 树的做法是每行存一个键，索引体积和堆表差不多大 —— 为「排除掉大部分页」付出这么大的代价不划算。BRIN 换一种思路：把堆表每 `pages_per_range` 页（默认 128 页）分成一个范围，为每个范围只存一条摘要 —— 这个范围内的最小值与最大值。查询时看哪些范围的区间与条件相交；不相交的整段跳过。索引因此比 B 树小两三个数量级。
代价也很直接：摘要只告诉你「值在不在这个区间里」，不能告诉你「哪一行」。所以 BRIN 扫描的输出不是行号，而是候选页 —— 被选中的范围里的每一页都要读出来，再由堆表逐行判断。而且摘要必须由某个操作维护：插入时只「把新值并进已有摘要」，没有摘要的范围则完全不管，留给 VACUUM 或 `brin_summarize_range` 去扫描整段、建出摘要。在摘要建好之前，这段范围在查询里永远是候选。
这一页讲 BRIN 的核心：它存什么、每列的摘要长什么样、插入怎么并值、汇总怎么建、扫描怎么用摘要筛页，以及 reverse map。范围宽度、autosummarize、opclass 的具体算法等都围绕这几个动作。

## 数据结构长什么样


### 索引的页与摘要元组

BRIN 索引本身是一个普通的索引关系，由两种用途的页组成：第一页是元数据页（记录版本、`pages_per_range`、各列的类型与 opclass 参数等，由 `brinhandler` 与 `brinoptions` 设置），后面是存放摘要元组的数据页；此外还夹着 reverse map 的页。数据页上的一条索引项是一个 `BrinTuple`：它有固定的头（记录该摘要元组覆盖的堆范围起始块号），随后是各列的摘要数据，按列顺序排列、以对齐的偏移存放。

`brin_form_tuple` 负责把内存里的 `BrinMemTuple`（各列的 `BrinValues` 加上值数组）序列化成磁盘上的 `BrinTuple`；`brin_deform_tuple` 做反向。摘要数据的大小与内容由各列的 opclass 决定：`minmax` 每列是两个值（已算好的最小值与最大值，或对某些类型是一个区间的起始与长度）；`minmax_multi` 是一组有序的不相交区间（每段是一个「值范围」），外加值计数与若干标志；`inclusion` 则是一个集合（例如范围的并）。内存形态 `BrinMemTuple` 里每列有 `bv_values`（一个 `Datum` 数组）、`bv_hasnulls`、`bv_allnulls`、`bv_placeholder` 等标志，这些标志与摘要数据一起序列化。

### `BrinValues` 与「全 NULL / placeholder / 空」

每一列的摘要有三类「特殊情况」需要显式记在元组里，否则扫描时会误判：
1. **全 NULL**：这一段堆页里，该列要么全是 NULL，要么有值但摘要仍未收录任何非空值（例如插入时该列全为 NULL）。它记在元组的一个标志位里，扫描时若查询条件是「该列 IS NOT NULL」或一个不会匹配 NULL 的操作符，就能直接排除这一段。
2. **placeholder**：这个范围在 reverse map 里有位置，但摘要还没有真正填好（元组的内容是一个占位符）。这表示「未知，需要保守处理」，扫描时会把它当作候选。
3. **空（空集合）**：对多值摘要（如 inclusion 的集合）而言，这一段没有非空值，其值与个数为零。

### reverse map

反向映射（reverse map）是一个数组，索引是「堆范围的编号」（堆块号除以 `pages_per_range`），每个元素是一个 `ItemPointerData`（块号 + 页内偏移）：指向该范围摘要元组所在的页与偏移。数组本身存在索引里的若干页中。第一页（元数据页）之外有一个专门的 revmap 头页，记录 revmap 的起始块、每页条目数以及已经有多少范围被登记过。读取时 `revmap_get_blkno` / `revmap_get_buffer` 用「范围编号 ÷ 每页条目数」算出 revmap 页的块号，再在该页里找到对应的条目；扩展时按需追加 revmap 页。`brinRevmapInitialize` 初始化这个访问态。数组元素的无效值表示「这个范围还没有摘要」；还有一类「已废弃」的标记（desummarize 之后）。

### 元组在页里的存放

摘要元组用普通的索引页存放（`PageAddItem` 放入，没有 B 树那样的有序结构）：一个摘要元组就是一个新的索引项。更新一个范围的摘要，可以原地在同一个偏移上放新元组（`brin_doupdate`），也可以放一个新元组并让 revmap 指向它（旧元组变成死项）——选择哪一种取决于新旧尺寸与页上空间。页里因此可能同时存在同一范围的旧摘要（已死）与新摘要。

## 机制是什么



BRIN 的索引 tuple 汇总一个连续 heap page range，而不是逐行存键。`brininsert` 将新行值并入对应范围已有摘要；范围尚未 summarize 时不需要立刻建索引 tuple。扫描通过 reverse map 找到每个范围摘要，调用 opclass consistent procedure 判定是否可能匹配，命中范围内的页加入 TID bitmap。

BRIN 不负责精确返回行，也不保证摘要能排除所有不匹配页；不摘要或 placeholder 范围采取保守策略，仍纳入扫描。它不负责 heap 的可见性与最终谓词判定，也不负责单行索引定位；摘要范围维护、autosummarize 请求与扫描候选生成是其边界。

BRIN 与所有其他索引的根本差别是「索引粒度」：它不是行 → 位置，而是「页范围 → 摘要」。粒度粗带来空间上的极大节省（一个 128 页的范围只有一条索引项），也带来两个后果：查询输出是页而不是行（候选页里的所有行交给堆表过滤），以及维护方式不同（不需要、也不可能在删除时逐行更新索引，摘要只能由扫描整段来建立或由插入增量地并入）。

BRIN 与所有其他索引的根本差别是「索引粒度」：它不是行 → 位置，而是「页范围 → 摘要」。粒度粗带来空间上的极大节省（一个 128 页的范围只有一条索引项），也带来两个后果：查询输出是页而不是行（候选页里的所有行交给堆表过滤），以及维护方式不同（不需要、也不可能在删除时逐行更新索引，摘要只能由扫描整段来建立或由插入增量地并入）。

BRIN 的机制可以概括成三句话：**摘要按页范围而不是按行组织**（每 pages_per_range 页一条），**摘要是只增不减的保守下界**（插入只把新值并进去，从来不重新收窄），**扫描只用摘要做排除**（不能排除的整段交给堆表）。这三句话决定了它几乎全部的实现细节：为什么插入不需要建摘要、为什么删除不更新索引、为什么扫描结果是页、为什么摘要会随数据更新而越来越宽。

## 怎么实现的



1. `brininsert` 通过 statement 级 `IndexInfo.ii_AmCache` 保存 `BrinInsertState`，其中包含 `BrinRevmap`、`BrinDesc` 及 `pages_per_range`；由 heap TID 算出对应范围起点。
2. 若启用 autosummarize，插入新范围首条 tuple 时可向 autovacuum 请求汇总前一范围。随后 reverse map 查询当前范围 tuple；若该范围尚未汇总，当前插入无需改变 BRIN 索引。
3. 已有摘要时按共享 buffer 锁读取、deform 成 `BrinMemTuple`，把新值并入各列摘要。若摘要未变则解锁；若要更新则先复制旧 tuple、形成新 tuple，释放锁后由 `brin_doupdate` 尝试更新。
4. `brin_doupdate` 失败表示竞争期间 reverse map 指向或 tuple 状态变化；调用者 reset 临时 memory context 后从 reverse map 重新开始，以合并并发插入值，避免丢掉任一摘要贡献。
5. `brinbeginscan` 读取索引配置并建立 reverse map 访问态和 `BrinDesc`。`bringetbitmap` 遍历 heap 范围起点，取出摘要；无 tuple 或 placeholder 则无条件把范围加入 bitmap，否则逐列执行 null 检查及 opclass consistent 函数，任何列能排除时跳过该范围。
6. 确认候选范围后，将范围内 heap block 逐页加到 `TIDBitmap`。VACUUM cleanup 可扫描并汇总当前未汇总范围；常规 bulk delete 不逐行删除 BRIN tuple，因为索引并无逐行条目。

另外一个实现上的要点是锁与并发：读摘要用共享缓冲锁读，更新时先在共享锁下读出并变形，改完后释放共享锁、再取写锁并调用 `brin_doupdate`（该函数会验证读到的元组是否还是当前的那个摘要、以及 revmap 是否仍指向它）。如果验证失败就返回 false，由 `brininsert` 重置本地状态并重新读取。这样并发插入同一范围的多个值最终都能并入摘要，不会互相覆盖。

扫描的一个实际影响是：`bringetbitmap` 返回的是「页的集合」，这些页以 lossy 形式（只记页号、不记页内偏移）放在 `TIDBitmap` 里。位图堆扫描对 lossy 页的处理是读整页并对每行做可见性与条件检查，读页次数可能多于 B 树（后者只读有匹配行的页），但 BRIN 的索引扫描本身要读的摘要极少。

另外一个实现上的要点是锁与并发：读摘要用共享缓冲锁读，更新时先在共享锁下读出并变形，改完后释放共享锁、再取写锁并调用 `brin_doupdate`（该函数会验证读到的元组是否还是当前的那个摘要、以及 revmap 是否仍指向它）。如果验证失败就返回 false，由 `brininsert` 重置本地状态并重新读取。这样并发插入同一范围的多个值最终都能并入摘要，不会互相覆盖。

扫描的一个实际影响是：`bringetbitmap` 返回的是「页的集合」，这些页以 lossy 形式（只记页号、不记页内偏移）放在 `TIDBitmap` 里。位图堆扫描对 lossy 页的处理是读整页并对每行做可见性与条件检查，读页次数可能多于 B 树（后者只读有匹配行的页），但 BRIN 的索引扫描本身要读的摘要极少。

再补充两个实现细节。第一，`brininsert` 每次语句只初始化一次 `BrinInsertState`（缓存 `BrinDesc` 与 reverse map 的访问态，挂在 `IndexInfo.ii_AmCache` 上），所以同一语句里插入很多行的开销主要在摘要本身而不是重复准备 opclass。第二，摘要的更新走 `brin_doupdate`：它比较新旧元组的大小，能原地替换就原地（旧的 ItemPointer 仍指向同一页同一偏移），否则在页里另找空间放新元组并让「页内指向该元组的那处」改写。失败时（放锁期间摘要已被别人更新）由 `brininsert` 重新读取；这个「乐观尝试 + 失败重来」的模式与 B 树插入的冲突重试在思路上是同一类。

## 一次操作里数据怎么变


### 插入一行：`brininsert`

`brininsert(idxRel, values, nulls, ht_ctid, heapRel, ...)`。第一步是算出这个堆行的块号属于哪个范围：`heapBlk = ItemPointerGetBlockNumber(ht_ctid)`，范围起始块 = `heapBlk - (heapBlk % pages_per_range)`。`BrinInsertState` 是一个每次语句（statement）复用的缓存：它在语句开始时通过 `IndexInfo.ii_AmCache` 建立，包含 `BrinDesc`（该索引的各列 opclass 与参数）、`BrinRevmap`（reverse map 的访问态）与 `pages_per_range`。

随后它问 reverse map 要到这个范围的摘要元组（`brinGetTupleForHeapBlock`）：拿到后在共享锁下把元组 deform 成 `BrinMemTuple`，对每一列调用 opclass 的 `add_value`（比如 minmax 就是把值与现有 min/max 比较、必要时扩大范围），这发生在临时内存上下文里。如果所有列的摘要都没有变化，释放锁返回 —— 什么都不写。若有变化，就在内存里构造一个新的 `BrinMemTuple`，然后释放共享锁，调 `brin_doupdate` 去把新元组写进该页（可能需要独占锁、可能把新元组放不同偏移并更新 revmap 的 ItemPointer）。`brin_doupdate` 返回失败（例如在放锁的间隙别的插入者更新了摘要、或 revmap 指向的元组状态变了）时，就要丢掉本地副本，重置每次插入的临时内存上下文，从读摘要开始重来 —— 这样不会覆盖别人刚并入的值。

若这个范围根本没有摘要（reverse map 条目无效）或者摘要是 placeholder：`brininsert` 直接返回。插入不负责建摘要，它的作用只是把新值「喂」给已存在的摘要，让它在足够新鲜时仍然覆盖新数据。模式中还有 `autosummarize`：如果该索引开启了自动汇总，插入某个范围的第一个元组时可以发一个请求给 autovacuum，请它对前一个范围做汇总（源码把这种请求记为「autosummarize」的待办）。

### 汇总：`brin_summarize_range` 与 `summarize_range`/`brinsummarize`

`brin_summarize_range(reloid, blkno)` 是 SQL 可调用的函数：它对包含块 `blkno` 的整个范围（若传入的是块号，则按 `pages_per_range` 对齐）做汇总。实现是 `summarize_range`：为这个范围建一个 `BrinBuildState`（包括一个空的 `BrinMemTuple`、每列的 `BrinValues` 已初始化），然后扫描该范围中的每一页的堆行（用堆表的取页与行遍历接口），对每行的每列调用 `add_value`；扫描结束后用 `brin_form_tuple` 生成摘要元组，把它写进一个索引页并获得 ItemPointer，然后通过 `brinSetHeapBlockItemptr` 把 revmap 的条目改为指向它。

VACUUM 会调用 `brinvacuumcleanup`：它找到尚未汇总的范围（revmap 条目无效或指向 placeholder），用同样的方法汇总；`brin_summarize_new_values` 也是做这件事（汇总所有未汇总的范围）。对已经汇总过的范围，除非被显式要求（比如 `brin_summarize_range` 或 `brin_desummarize_range` 之后再汇总），VACUUM 一般不会重新扫描 —— 因此长期运行后摘要可能不再覆盖新值（如果插入时没有更新到，比如该列全为 NULL 后又有了值；正常插入是会调 add_value 的）。

### 扫描：`bringetbitmap`

`bringetbitmap(scan, tbm)` 的输入是通用的 `IndexScanDesc`：`scan->keyData` 是每列的条件（由上层根据 WHERE 与 opclass 的操作符族翻译好），`scan->numberOfKeys` 是键数。函数对每个范围（`blkno` 从 0 开始，每次加 `pages_per_range`，直到堆表的块数）做：
1. 通过 reverse map 取这个范围的摘要元组（`brinGetTupleForHeapBlock`）。若没有元组、或它是 placeholder、或 `ScanKey` 标明了必须匹配而摘要显示 allnull —— 把这个范围的所有页（从 `blkno` 到堆表末尾或范围末尾）加进 `tbm`（`tbm_add_page`）。
2. 否则 deform 摘要，逐列检查。若某列的条件是 `IS NOT NULL` 之类的而摘要显示 `allnull`，这段可以排除。否则调 opclass 的 `consistent`（参数包括这一列的条件、摘要值、以及 recheck 输出）。如果某列返回 false（且不需要 recheck），整个范围跳过 —— 注意对 AND 的多个列条件，任一列能排除即可。
3. 所有列都「可能匹配」 → 把该范围的页逐个 `tbm_add_page` 加入。
最后返回加入的页数。这里 `tbm_add_page` 加入的是「整页」而不是「哪些 TID」—— `TIDBitmap` 会把它记为 lossy 页，供堆扫描时读整页并检查每一行。

## 边界与常见误解


- 以为 BRIN 能返回具体的行：不能，只返回候选页（lossy 页）；行由堆表过滤。
- 以为 BRIN 有逐行索引项：没有；删除也不逐行更新（`brinbulkdelete` 不做什么），因为摘要不是按行组织的。
- 以为插入会为新范围建立摘要：不会。未汇总的范围在扫描时一律当作候选。
- 以为 placeholder（尚未汇总的占位元组）能排除页：不能，它是「未知」。
- 以为摘要区间不包含某值就肯定不匹配：若是 minmax 且摘要是最新且准确的，是的；但对 allnull、placeholder、以及 opclass 无法判断的情形都不会排除。摘要只能做「若不相交则排除」，不能做「若相交则匹配」。
- 以为 BRIN 的 consistent 为真表示该行匹配：不，它表示「这个范围内可能有一行匹配」；而且 opclass 可能返回「需要重检（recheck）」，意味着连范围排除都不能做。
- 以为 BRIN 适合所有数据：物理上不相关的列几乎每段都覆盖全值域，过滤效果接近于零，索引白占空间且每次扫描都要看所有摘要。
- 以为更新摘要只是原地改一个值：可能因尺寸变化而把新元组放到别处并更新 revmap；`brin_doupdate` 失败时调用者需要从头读摘要重试以合并并发写入。
- 以为 `brin_summarize_range` 之后范围就不会再变：后续插入仍会调用 `add_value` 扩大摘要；它只是初始建立。
- 以为 BRIN 支不支持 NULL：支持，摘要里记录 hasnulls/allnulls；`IS NULL` 与 `IS NOT NULL` 的判定都要看这两个标志。

## 关键取舍


- 源码事实：范围未汇总时扫描必须返回该范围全部页；这维持无漏行正确性，代价是新范围或缺失摘要期间可能退化为更宽 heap 扫描。选择乐观排除会漏掉尚未写入摘要的新值。
- 源码事实：扫描输出 bitmap 中的页而非精确 TID；范围摘要只提供可能性判断，避免为每行保存索引项，代价是范围内无关行也要由 heap 扫描与上层条件过滤。
- 源码事实：并发更新失败后重启并重新读取摘要，而不是沿用旧副本重试原更新；这避免覆盖另一个 inserter 已合并的值，代价是竞争时重复读与重算。

- **每块范围一条摘要**：索引极小；代价是只能在页级排除（页内所有行都要读）。
- **插入不建摘要**：写入路径便宜（一个范围只更新一条元组，甚至不更新）；代价是摘要由 VACUUM/汇总函数建，未汇总的范围每次查询都候选。
- **摘要保守判定**：未被排除的页可能完全不含匹配行（false positive，lossy）；换来绝不出错的正确性。
- **opclass 可插拔**：minmax、minmax_multi、inclusion 等按数据分布选择；代价是 consistent 的语义较微妙（重检、allnull、placeholder）。
- **逆映射数组**：O(1) 从堆块找到摘要位置，不必按范围二分找页；代价是 revmap 本身随堆表增长而扩展且每次更新摘要要同步两处。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/brin/brin.c` | `brininsert` | 将插入行值合并到范围摘要，并处理 autosummarize 与并发重试 |
| `src/backend/access/brin/brin.c` | `brinbeginscan` | 为扫描初始化 pages-per-range、reverse map 及摘要描述符 |

- `src/backend/access/brin/brin.c`：`brininsert`、`brinbeginscan`、`bringetbitmap`、`brinbuild`、`summarize_range`、`brinsummarize`、`brinvacuumcleanup`。
- `src/backend/access/brin/brin_tuple.c`：`brin_form_tuple`、`brin_deform_tuple`、`brin_memtuple_initialize`、`brin_copy_tuple`。
- `src/backend/access/brin/brin_revmap.c`：`brinRevmapInitialize`、`brinGetTupleForHeapBlock`、`brinSetHeapBlockItemptr`、`brinRevmapExtend`、`brinRevmapDesummarizeRange`。
- `src/backend/access/brin/brin_minmax.c`、`brin_minmax_multi.c`、`brin_inclusion.c`：各 opclass 的 `add_value`、`consistent`、`union`。
- `src/include/access/brin_internal.h`、`brin_tuple.h`：`BrinDesc`、`BrinValues`、`BrinMemTuple`、`BrinTuple` 的定义。

- `src/backend/access/brin/brin.c`：`brininsert`、`brinbeginscan`、`bringetbitmap`、`brinbuild`、`summarize_range`、`brinsummarize`、`brinvacuumcleanup`。
- `src/backend/access/brin/brin_tuple.c`：`brin_form_tuple`、`brin_deform_tuple`、`brin_memtuple_initialize`、`brin_copy_tuple`。
- `src/backend/access/brin/brin_revmap.c`：`brinRevmapInitialize`、`brinGetTupleForHeapBlock`、`brinSetHeapBlockItemptr`、`brinRevmapExtend`、`brinRevmapDesummarizeRange`。
- `src/backend/access/brin/brin_minmax.c`、`brin_minmax_multi.c`、`brin_inclusion.c`：各 opclass 的 `add_value`、`consistent`、`union`。
- `src/include/access/brin_internal.h`、`brin_tuple.h`：`BrinDesc`、`BrinValues`、`BrinMemTuple`、`BrinTuple` 的定义。

## 参考


- [PostgreSQL 文档：BRIN 索引](https://www.postgresql.org/docs/current/brin.html) —— 说明 BRIN 范围摘要、扫描与 summarize/vacuum 行为。
- [PostgreSQL 官方源码：BRIN 主流程](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin.c) —— 支撑插入更新、reverse map 扫描和 bitmap 输出流程。

- [PostgreSQL 官方文档：BRIN 索引](https://www.postgresql.org/docs/current/brin.html)
- [PostgreSQL 官方文档：BRIN 内置操作符类](https://www.postgresql.org/docs/current/brin-builtin-opclasses.html)
- [PostgreSQL 源码：brin.c](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin.c)
- [PostgreSQL 源码：brin_revmap.c](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin_revmap.c)
- [PostgreSQL 源码：brin_minmax.c](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin_minmax.c)

## 与主核 / AI 的关系


暂无直接对应。BRIN 适合作为主核范围摘要索引的参照；需要自己的摘要失效、未汇总回退和并发合并契约。

BRIN 是「牺牲精度换空间与写入成本」的设计范例：先定义摘要的粒度（一块页范围），再让所有操作围绕粒度展开 —— 插入只并入、扫描只排除整段、维护只对整段重算。分析一个索引设计是否合适时，可以先问它的粒度是什么、哪些操作会破坏摘要的新鲜度、以及候选被放大了多少倍；这几个问题同样适用于向量索引（HNSW/IVF 的聚类摘要）与日志结构索引的块级过滤。

