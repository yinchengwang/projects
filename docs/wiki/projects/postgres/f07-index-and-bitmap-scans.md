---
project: postgres
feature: index-and-bitmap-scans
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeIndexscan.c
    symbols: [ExecIndexScan, ExecIndexBuildScanKeys, ExecIndexEvalRuntimeKeys]
  - path: src/backend/executor/nodeIndexonlyscan.c
    symbols: [IndexOnlyNext]
  - path: src/backend/executor/nodeBitmapHeapscan.c
    symbols: [BitmapHeapNext, BitmapHeapRecheck]
---

# 索引与位图扫描执行

<figure class="wiki-viz" data-viz="postgres-f07-index-and-bitmap-scans" data-kind="flow-chart" data-title="索引与位图扫描执行：ScanKey、运行时键与可见性图"></figure>

## 一句话职责


执行器把规划器给出的索引条件转成扫描键，驱动索引 AM 逐项或批量取 TID，并按需回表与重检。

执行器侧的三种索引扫描：`ExecInitIndexScan`/`ExecIndexBuildScanKeys` 把 `indexqual` 编译成 `ScanKey`（常量键、运行时键、数组键、行比较键、NULL 键）；`IndexNext` 用 `index_getnext_tid` 取 TID 并回表做可见性判定，`IndexNextWithReorder` 用优先队列重排有序键结果；`IndexOnlyNext` 惰性 `index_beginscan(index_only)` 取索引元组并用可见性图（`VM_ALL_VISIBLE`）决定是否免回表、否则回退 `heapam_index_only_heap_fetch`；`BitmapHeapNext` 经 `MultiExecProcNode` 取得 `TIDBitmap` 后按页取行并用 `bitmapqualorig` 重检。

## 先讲个场景


扫描数据除了全表顺序读（`SeqScan`），还有更「聪明」的方式：**用索引找到要读的行**。执行器里对应三种节点：
- **普通索引扫描**（`IndexScan`）：把查询条件交给索引，由索引（B-tree、GIN、GiST…）按它的方式找出「满足条件的 TID」，然后执行器按 TID **回表**（去堆里取出那一行）并判断可见性。每读一行都要回表一次。
- **仅索引扫描**（`IndexOnlyScan`）：如果索引里已经带了查询需要的所有列，理论上不必回表 —— 直接从索引返回的元组读出结果。但有一个前提：索引项对应的堆页必须对当前事务「完全可见」（否则不能确定索引里那一行还「活着」）；这靠**可见性图**（visibility map）判断，不全可见时仍要回退到回表。
- **位图堆扫描**（`BitmapHeapScan`）：先用一个或多个 `BitmapIndexScan` 生成一个 `TIDBitmap`（哪页哪些行可能是候选；多个索引时用 `BitmapAnd`/`BitmapOr` 交并），再让堆扫描节点**按页顺序**遍历位图、读页、检查。这样「找出候选」与「回表」分成了两个节点，且回表时页是顺序访问的（对大量随机 TID 更友好）。
这几种节点的共同点是：索引算法（怎么比较、怎么遍历、怎么返回匹配项）是**索引 AM**（B-tree 等）的事；**执行器节点只是适配层** —— 它把规划器交给它的 `indexqual`（索引条件）编译成 `ScanKey`（给 AM 的扫描接口），把 `indexorderby` 编译成排序键，初始化 `IndexScanDesc`（或位图相关结构），然后每次 `ExecProcNode` 时「向 AM 要下一个 TID（或元组）」，再做回表/重检。执行器不理解 B-tree 的页结构，也不实现 GIN 的 posting list 合并 —— 那是 AM 的职责。
还有一个容易被忽略的细节：`indexqual` 里可能有**非常量**的比较（比如 `t.a = 外层.列`，参数化路径），这些键的值要到运行时才求出来（每次重扫求一次）。`IndexScan` 因此有一个「运行时键」（runtime keys）机制：`ExecIndexBuildScanKeys` 把条件分成常量键 / 运行时键 / 数组键 / 行比较键等几类，重扫前把运行时键算出来填回 `ScanKey`。
这一页讲执行器侧的这三种索引扫描节点：`ExecIndexBuildScanKeys` 如何编译键、运行时键的求值与重扫、`IndexNext`/`IndexNextWithReorder` 的取数、`IndexOnlyNext` 的可见性图判断与回退、`BitmapHeapNext` 与 `BitmapIndexScan`/`BitmapAnd`/`BitmapOr` 的位图节点族与并行。

## 数据结构长什么样


### `IndexScanState` 与 `ScanKey`

`IndexScanState`（`nodeIndexscan.h`）继承 `ScanState`，其专有字段：`iss_NumScanKeys` / `iss_ScanKeys`（`ScanKeyData` 数组：交给索引 AM 的键）、`iss_NumRuntimeKeys` / `iss_RuntimeKeys`（`IndexRuntimeKeyInfo` 数组：运行时求值的键）、`iss_RuntimeKeysReady`、`iss_NumArrayKeys` / `iss_ArrayKeys`（`IndexArrayKeyInfo` 数组：`= ANY(数组)` 这类由执行器逐元素驱动的键）、`iss_NumOrderByKeys` / `iss_OrderByKeys`（排序键）、`iss_ScanDesc`（`IndexScanDesc`：索引扫描描述符，含 `indexRelation`、`xs_snapshot`、`numberOfKeys`、`keyData`、`orderByData`、`xs_want_itup`、`xs_recheck` 等）、`iss_ReorderQueue`（`pairingheap *`：有序键重排用的优先队列）等。`ScanKeyData` 是给索引 AM 的「一个条件」：`sk_attno`（索引列号）、`sk_strategy`（操作符策略号，如 `BTGreaterStrategyNumber`）、`sk_subtype`、`sk_collation`、`sk_func`（`FmgrInfo`：比较函数）、`sk_argument`（常量值或占位）、`sk_flags`（`SK_ISNULL`、`SK_SEARCHNULL`、`SK_SEARCHARRAY` 等）。

### `IndexOnlyScanState`

与 `IndexScanState` 类似（它也有 scan keys、runtime keys、array keys、scan desc），并且使用 `index_beginscan(..., index_only = true, ...)` 让索引返回「索引元组」而不仅仅是 TID；它的 `ExecProcNode` 是 `IndexOnlyNext`。

### `BitmapHeapScanState` 与位图节点族

`BitmapHeapScanState`（继承 `ScanState`）专有字段：`bm_ScanDesc`（`TableScanDesc`）、`bm_TIDBitmap`（`TIDBitmap *`）、`bm_iterator`（位图迭代器）、`bm_RecheckQual`（`bitmapqualorig` 编译成的 `ExprState *`，用于重检）、`bm_can_support_fast_exec`、`bm_SharedTBM`（并行共享位图）、lossy/exact 页计数等。`BitmapIndexScanState`：`iss_ScanDesc`、`iss_ScanKeys` 等（与 IndexScan 的键相同，但结果是一个 `TIDBitmap`）。`BitmapAndState`/`BitmapOrState`：子计划状态（`BitmapIndexScan`、`BitmapAnd`、`BitmapOr`）与其各自的位图结果。位图节点都不实现 `ExecProcNode`，而是 `MultiExecProcNode` 返回一个 `TIDBitmap`（或把它写到给定缓冲里）。

### `IndexScanDesc`：执行器与索引 AM 的接口对象

`IndexScanDesc`（`relscan.h`）是索引 AM 扫描的句柄：`indexRelation`（被扫的索引）、`heapRelation`（基表关系，有些 AM 需要）、`xs_snapshot`（快照 —— 由执行器给出，AM 用它判断元组的可见性/是否已删）、`numberOfKeys`/`keyData`（`ScanKey` 数组）、`numberOfOrderBys`/`orderByData`（排序键）、`xs_want_itup`（true 时 AM 返回索引元组：仅索引扫描需要）、`xs_recheck`（出参：这次返回的项是否需要重检）、`xs_recheckorderby`（出参：排序距离是否是需要重检的近似值）、`xs_current`/`xs_heaptid`（当前 TID）等。执行器建它用 `index_beginscan`（然后在初次取数前用 `index_rescan` 把键传进去），取数用 `index_getnext_tid`/`index_getnext_slot`，结束时 `index_endscan`。AM 的实现（如 `btgettuple`）按 `ScanKey` 遍历索引并返回匹配项 —— 执行器看不到它们的内部结构。

### 运行时键信息与数组键信息

`IndexRuntimeKeyInfo`：`rk_scan_key`（指向 `iss_ScanKeys` 里要填的那个 `ScanKey`）、`rk_scan_key_orig`（对应的原始表达式，用于重检/调试）、`rk_exprstate`（编译好的求值表达式）、`rk_nullable`（该表达式是否可能为 NULL）、`rk_type` 等。`IndexArrayKeyInfo`（当索引不支持 `amsearcharray` 时处理 `= ANY(数组)`）：`arrayExpr`（数组表达式）、`arrayKeys`（每个元素对应的 `ScanKey` 数组）、`next_elem`（下一个要处理的元素）、`num_elems`（总元素数）、`elem_values`/`elem_nulls`/`num_elems` 等 —— 执行器逐元素设置键、重扫索引（`ExecIndexAdvanceArrayKeys` 把下一个元素写进键、必要时重扫）。

### 位图侧的 `TIDBitmap`

`TIDBitmap`（`nodes/tidbitmap.h`）是位图扫描的核心数据结构：它记录「哪些页是候选」「每页上哪些偏移是候选」。在「精确」模式下，每个块有一组 `PageTableEntry`（该页上候选元组的偏移集合）；当位图过大时它会进入「lossy」模式：对某些页只记「这一页有候选」（不记具体 TID）。`tbm_add_tuples` 加精确 TID，`tbm_add_page` 加 lossy 页，`tbm_union`/`tbm_intersect` 做合并/相交，`tbm_begin_iterate`/`tbm_iterate` 按页输出条目（每个条目给出块号、是否 lossy、以及该页的候选偏移数组）。位图节点的代码（`nodeBitmapIndexscan.c`、`nodeBitmapAnd.c`、`nodeBitmapOr.c`）操作的就是它：叶子用 `index_getbitmap` 让索引 AM 把匹配的 TID 加进去，内部节点用 `tbm_intersect`/`tbm_union` 合并孩子。

## 机制是什么



`IndexScan`、`IndexOnlyScan`、`BitmapHeapScan` 三个节点共用同一套执行器侧约定：规划器把 `indexqual` 与可能的 `indexorderby` 交给节点，节点在初始化时把它们编译成 `ScanKey` 数组与运行时键信息，之后每次取数只做轻量推进。索引算法本身（B-tree 比较、GIN posting list 等）由 AM 承担，本层不重复实现。

三者差别在取数方式：普通索引扫描逐 TID 回表并做 MVCC 可见性判断；index-only 扫描先查可见性图，页面全可见时直接用索引返回的元组而跳过 heap 访问；bitmap 扫描由下层 `BitmapIndexScan` 一次性生成 `TIDBitmap`，再由 heap 扫描节点按页取 tuple，并用 lossy 标志决定是否重检。节点本身不决定用哪个索引，那是规划器与 path 选择的职责。

执行器的索引扫描节点是「索引 AM 的适配器」：规划和 AM 已经约定好「怎么把一个查询条件表达成 ScanKey、按什么接口取结果」，节点只负责把计划里的表达式编译成那些结构、并驱动 AM 的调用。这体现了访问方法（索引 AM）与执行器之间的分工：**「怎么找」是 AM，「找到之后怎么处理」是执行器**（回表、可见性检查、重检、投影、与其它节点的组合）。

执行器的索引扫描节点是「索引 AM 的适配器」：规划和 AM 已经约定好「怎么把一个查询条件表达成 ScanKey、按什么接口取结果」，节点只负责把计划里的表达式编译成那些结构、并驱动 AM 的调用。这体现了访问方法（索引 AM）与执行器之间的分工：**「怎么找」是 AM，「找到之后怎么处理」是执行器**（回表、可见性检查、重检、投影、与其它节点的组合）。

此外，索引扫描与位图扫描在执行器里有明显的「分工」：普通索引扫描是「一行一行地要」（`index_getnext_tid` 返回 TID → 回表 → 可见性）；位图扫描是「先要一张位图，再一次遍历」（`MultiExecProcNode` 返回 `TIDBitmap` → `tbm_iterate` 按页 → 堆扫描）。前者适合「少量、精确」的候选；后者适合「大量、可按页组织」的候选，还能把多个索引的候选做交/并。

## 怎么实现的



1. `ExecIndexBuildScanKeys` 把 `indexqual` 归入五类：常量比较直接填 `ScanKey`；非常量比较建立 `IndexRuntimeKeyInfo`，值留待运行时求值；`RowCompareExpr` 建立头部键加子键数组；`ScalarArrayOpExpr` 在 AM 支持 `amsearcharray` 时置 `SK_SEARCHARRAY`，否则建立 `IndexArrayKeyInfo` 逐元素驱动；`NullTest` 直接填好键。
2. 常量键在初始化阶段即固定，运行时键则延后。`ExecIndexEvalRuntimeKeys` 在每次 rescan 前切到 `ecxt_per_tuple_memory`，对每个键表达式求值并写回对应 `ScanKey`；`ExecReScanIndexScan` 先 `ResetExprContext` 再重算全部运行时键，因此外层每换一行都不积累内存。
3. `ExecIndexScan` 若存在运行时键且尚未就绪，先用一次 `ExecReScan` 完成首轮求值，然后走 `ExecScan`；有 `iss_NumOrderByKeys` 时改用 `IndexNextWithReorder`，否则用 `IndexNext`。前者依赖 `pairingheap` 重排队列，用于 `amcanorderbyop` 索引返回距离时的排序校正。
4. `IndexOnlyNext` 在首次调用时惰性 `index_beginscan(..., index_only=true, ...)`，并在 `xs_want_itup` 断言下要求 AM 返回索引元组；运行时键就绪后 `index_rescan` 才把键交给 AM。取到元组后若 `xs_recheck` 为真，用 `recheckqual` 对 `ecxt_scantuple` 重检，失败则计数丢弃；若存在 lossy 的 ORDER BY 距离则直接报不支持。
5. index-only 路径的实际“免回表”由 table AM 决定，**不在本页 refs 的三个执行器文件里**：`src/backend/access/heap/heapam_indexscan.c` 的 `heapam_index_getnext_slot` 先对 TID 所在页查 `VM_ALL_VISIBLE`，全可见时只做 `PredicateLockPage` 再填充索引元组；页面不全可见则回退 `heapam_index_only_heap_fetch`（同文件）。本节引用这两个符号只作旁证，refs 保持清单原样（补 refs 属清单维护职责）。通用 index-only 扫描并无普遍的 `xs_visited_pages_limit` 截断；该字段由 `selfuncs.c` 中 `get_actual_variable_endpoint` 特定 caller 设为 `VISITED_PAGES_LIMIT`（100），仅控制该统计估值扫描的回退成本。
6. `BitmapHeapNext` 首次调用走 `BitmapTableScanSetup`：`MultiExecProcNode` 取下层 bitmap，并行时由首个 worker 建 `TIDBitmap` 并用原子状态与条件变量唤醒其他 worker，然后 `tbm_begin_iterate` 建立迭代器、`table_beginscan_bm` 建立 heap 扫描描述符。
7. 取数循环调 `table_scan_bitmap_next_tuple`，同时得到 `recheck` 与 lossy/exact 页统计；`recheck` 为真时用 `bitmapqualorig` 逐 tuple 重检，失败则清空槽并继续。`BitmapHeapRecheck` 是 EvalPlanQual 路径上的同构重检入口，两者都只做条件复核，不重新构建 bitmap。

这几个节点的实现有很强的共同模式：初始化时「编译条件 → 建扫描描述符（惰性）」，执行时「驱动 AM 的 next 接口 → 处理返回的 TID/元组 → 交给 ExecScan 做 qual/投影」。差别在中间那一环：普通索引扫描用堆做「按 TID 取行」（并且要判可见性）；index-only 用索引元组 + 可见性图判断；位图扫描用 `TIDBitmap`（由位图节点族先一次性构造）驱动堆访问。

另一个重要实现点是「运行时键」：为了支持参数化路径（索引条件里引用了外层的列），`ExecIndexBuildScanKeys` 把非常量条件挑出来，在 `ExecReScan` 时重新求值（`ExecIndexEvalRuntimeKeys`）并 `index_rescan`；求值的内存放在 per-tuple 上下文里，每次重扫 `ResetExprContext` 清掉。

这几个节点的实现有很强的共同模式：初始化时「编译条件 → 建扫描描述符（惰性）」，执行时「驱动 AM 的 next 接口 → 处理返回的 TID/元组 → 交给 ExecScan 做 qual/投影」。差别在中间那一环：普通索引扫描用堆做「按 TID 取行」（并且要判可见性）；index-only 用索引元组 + 可见性图判断；位图扫描用 `TIDBitmap`（由位图节点族先一次性构造）驱动堆访问。

另一个重要实现点是「运行时键」：为了支持参数化路径（索引条件里引用了外层的列），`ExecIndexBuildScanKeys` 把非常量条件挑出来，在 `ExecReScan` 时重新求值（`ExecIndexEvalRuntimeKeys`）并 `index_rescan`；求值的内存放在 per-tuple 上下文里，每次重扫 `ResetExprContext` 清掉。

实现上还有个常被忽略的细节：`ExecInitIndexScan` 只是「编译键」与「设置状态」，真正的 `index_beginscan` 是惰性在第一次 `IndexNext` 时做的（`iss_ScanDesc == NULL` 时）。这样如果该节点从未被真正执行（例如上层的 LIMIT 在别处截断），就不必付出建扫描描述符/调用 AM 的开销。类似地，运行时键、数组键的值「按需求值」：只有第一次取数之前或重扫时才算，避免白算。

## 一次操作里数据怎么变


### 初始化：`ExecInitIndexScan` 与 `ExecIndexBuildScanKeys`

`ExecInitIndexScan(node, estate, eflags)`：分配 `IndexScanState`、填公共字段（`plan`、`state`、`eflags`）、`ExecAssignExprContext`、`ExecOpenScanRelation`（打开索引与其基表关系）等。接着：
- 对 `indexqual`（索引条件列表）：`ExecIndexBuildScanKeys` 把每一条变成 `ScanKey` 或一个「运行时/数组/行比较」键信息。分类依据是表达式的形状：
  - `OpExpr`（`Var op Const`）→ 常量 `ScanKey`（填 `sk_func` 为操作符的索引比较函数，`sk_argument = Const` 的值）；`OpExpr`（`Var op 非常量`，如另一个关系的列或参数）→ `IndexRuntimeKeyInfo`（存表达式 `ExprState`，值留待运行时）；`OpExpr` 在「测试表达式」里也可以（如 `col < col2`）；
  - `RowCompareExpr` → 「头键 + 子键数组」（行比较一次要多个列）；
  - `ScalarArrayOpExpr`：若索引 AM 的 `amsearcharray` 为真 → 用一个 `SK_SEARCHARRAY` 的 `ScanKey` 把整个数组交给 AM（由 AM 内部逐元素扫）；否则 → 建 `IndexArrayKeyInfo`，执行器按数组元素逐个 rescan；
  - `NullTest`（`IS NULL`/`IS NOT NULL`）→ `ScanKey` 带 `SK_SEARCHNULL`/`SK_ISNULL`；
  - `NullTest` 与其它归一化为 `SK_...` 标志。
  结果得到 `iss_NumScanKeys`/`iss_ScanKeys`，以及运行时键与数组键（若有）。
- 对 `indexorderby`（排序键）：`ExecIndexBuildScanKeys(..., isorderby = true, ...)` 生成 `iss_OrderByKeys`（给「按索引距离排序」的查询）。
- 设置 `iss_ScanDesc = NULL`（惰性 `index_beginscan`）；`iss_RuntimeKeysReady = false`。

### 初次取数：`IndexNext`

`IndexNext(IndexScanState *node)`：
1. 若 `node->iss_NumRuntimeKeys != 0 && !node->iss_RuntimeKeysReady` → 调用 `ExecIndexReScan`（或 `ExecIndexEvalRuntimeKeys` 然后 rescan）。
2. 若 `iss_NumOrderByKeys > 0` → 走 `IndexNextWithReorder`；否则：
3. 若 `iss_ScanDesc == NULL` → `index_beginscan(node->ss_currentRelation, indexRelation, snapshot, numScanKeys, scanKeys, numOrderByKeys, orderByKeys)`（一次性建立扫描描述符）。
4. 循环：`tid = index_getnext_tid(scanDesc, direction)`（索引 AM 按 scan keys 在索引里扫描，返回下一个满足条件的 TID；无则返回 NULL）。
5. 对拿到的 TID：`table_tuple_fetch_row_version(heapRelation, tid, snapshot, slot)`（或 `index_fetch_heap` 等）：回表取这一行并做可见性判断（不可见 → 回到 4 取下一个 TID）。
6. 取到可见行 → 返回它的 slot。若索引没有更多 TID → 返回 NULL（结束）。

### 运行时键的求值

`ExecIndexEvalRuntimeKeys(IndexScanState *node)`：对每个 `IndexRuntimeKeyInfo`：`MemoryContextSwitchTo(econtext->ecxt_per_tuple_memory)`（让求值产生的临时值放 per-tuple 上下文），`value = ExecEvalExpr(rk->rk_exprstate, econtext, &isNull)`，把 `value`/`isNull` 写进 `rk->rk_scan_key->sk_argument`（及 `sk_flags` 的 `SK_ISNULL`）。`ExecReScanIndexScan`：`ResetExprContext(node->ps.ps_ExprContext)`、`ExecIndexEvalRuntimeKeys(node)`（重算全部运行时键）、`index_rescan(scanDesc, newScanKeys, ...)`（把新键交给 AM 并让扫描从头开始）。这样每换一行（参数变化）都能以新值重扫索引，且每行的求值内存不累积。

### `IndexNextWithReorder` 与有序键（距离排序）

对支持「按操作符排序」（`amcanorderbyop`）的索引，索引返回的项按「距离」近似有序。`IndexNextWithReorder` 维护一个 `pairingheap`（`iss_ReorderQueue`）：每次从索引多取一些候选项，把还没确定顺序的放在堆里；根据当前已能确定的「最小距离上界」，把距离已不可能更小的项弹出给上层；对弹出的项还可能做「重检」确认（如距离有 lossy 时）。这样最终输出严格按 ORDER BY 的顺序。该路径在 `iss_NumOrderByKeys > 0` 时使用。

### `IndexOnlyNext`

`IndexOnlyNext` 与 `IndexNext` 类似，但：调用 `index_beginscan(..., index_only = true, ...)`（使 AM 返回索引元组）；取数用 `index_getnext_slot`（或等价的 index-only 取元组接口）；若扫描描述符的 `xs_recheck` 为真，则用 `iss_RecheckQual`（编译好的 `recheckqual`）对结果重检。若存在 lossy 的 ORDER BY 距离，直接报错（index-only 不支持有损排序）。真正的「不回表」发生在 **table AM**（堆的 `heapam_index_getnext_slot`）：它检查 TID 所在页的可见性图 `VM_ALL_VISIBLE`；全可见 → 不做 heap fetch；否则 → `heapam_index_only_heap_fetch`（回表）。所以「index-only 扫描」是执行器 + 索引 AM + table AM 三者协作的结果。

### `BitmapHeapNext` 与位图节点族

`BitmapHeapNext(BitmapHeapScanState *node)`：第一次（`node->bm_iterator == NULL`）走 `BitmapTableScanSetup`：
- `MultiExecProcNode` 调下层的位图节点（`BitmapIndexScan`/`BitmapAnd`/`BitmapOr`）得到 `TIDBitmap *`；并行时，由第一个 worker 构造位图并写进共享内存（`bm_SharedTBM`），用原子状态/条件变量唤醒其他 worker，每个 worker 共享该位图；
- `tbm_begin_iterate` 建立迭代器（按页遍历：`tbm_iterate`）；
- `table_beginscan_bm` 建立堆扫描描述符（用 `TIDBitmap` 驱动堆访问）。
之后循环：`table_scan_bitmap_next_tuple(scan, slot, &recheck)`：从位图迭代器指向的页上取下一行（堆 AM 实现），返回元组、是否 `recheck`、以及该页 lossy 或 exact 的统计。若 `recheck` → 用 `bitmapqualorig` 编译的 `bm_RecheckQual` 对 `econtext->ecxt_scantuple` 做 `ExecQual`，不通过则 `ExecClearTuple` 后继续。返回 slot。`BitmapHeapRecheck` 是 EPQ 路径上的同构重检入口（同样只用 `bitmapqualorig` 复核，不重建位图）。`BitmapIndexScan` 在初始化时与 `IndexScan` 一样 `ExecIndexBuildScanKeys` 编译键，但执行方式是通过 `MultiExecProcNode` 返回一个 `TIDBitmap`（`tbm_create` 后 `index_getbitmap` 之类）。

## 边界与常见误解


- 以为执行器节点自己实现索引算法：不 —— B-tree 比较、GIN posting、GiST 等都在索引 AM 里；节点只是把 `indexqual` 编译成 `ScanKey` 并调 `index_getnext_tid`/`index_getbitmap` 等接口。
- 以为 `ScanKey` 的值都在初始化时固定：不 —— 非常量的条件（参数化、相关变量）是「运行时键」，在每次重扫前求值（`ExecIndexEvalRuntimeKeys`）；常量键才在初始化时填好。
- 以为 `index-only` 扫描一定不回表：不 —— 只有当该 TID 所在的堆页在可见性图中「全可见」（`VM_ALL_VISIBLE`）时才跳过 heap fetch；否则回退 `heapam_index_only_heap_fetch`（表 AM 的实现）。
- 以为 `index-only` 的 `xs_recheck` 可以忽略：不 —— 若为真还要用 recheck 条件重检（索引条件可能不够精确）；否则可能返回不该返回的行。
- 以为 `index-orderby`（距离排序）返回的顺序一定严格按距离：不 —— 执行器用 `IndexNextWithReorder` 的优先队列重排，保证最终输出顺序；有 lossy 距离时 index-only 扫描直接不支持。
- 以为位图扫描是「执行器自己把多个索引的结果合并」：合并由位图节点（`BitmapAnd`/`BitmapOr`）完成（`MultiExecProcNode`）；`BitmapHeapScan` 只是消费结果为 `TIDBitmap`。
- 以为位图里的 TID 都是精确的：不 —— lossy 页只表示「这一页上可能有一行匹配」；`BitmapHeapScan` 对 `recheck` 为真的元组要用 `bitmapqualorig` 重检，并统计 lossy 页。
- 以为并行位图扫描每个 worker 各建一个位图：不 —— 它们共享同一个 `TIDBitmap`（放在共享内存、第一个 worker 建好后唤醒其余）。
- 以为 `BitmapIndexScan` 也实现 `ExecProcNode`：不 —— 位图节点族只提供 `MultiExecProcNode`（返回整体结构），没有逐行接口。
- 以为「位图扫描比索引扫描快」是普遍的：不 —— 位图扫描适合「大量候选、按页顺序读」；对少量行，普通的索引扫描（精确回表）更直接。

## 关键取舍


- **源码事实：**index-only 扫描是否真正免回表由 `VM_ALL_VISIBLE` 决定，页面不全可见时回退 heap fetch。`xs_visited_pages_limit` 是 `selfuncs.c` 的 `get_actual_variable_endpoint` 为统计估值扫描设置的特定限制，不是普通扫描上限。**架构推论：**以可见性图为前提换取大幅减少 heap 访问，代价是页面未 all-visible 时退化成普通回表；若不做回退，就只能要求 VACUUM 先把所有页置为 all-visible，否则会读不到未标记页上的可见元组。
- **源码事实：**bitmap 扫描把 lossy 信息随 tuple 一起返回，`BitmapHeapNext` 仅在 `recheck` 为真时逐 tuple 复核，`BitmapHeapRecheck` 复用同一 `bitmapqualorig`。**架构推论：**以少量重复判定换取 bitmap 可用整页压缩表示、显著缩小内存；若要求 bitmap 始终精确到 TID，页级 lossy 压缩就无法使用，大表扫描的 bitmap 内存会按 TID 数增长。
- **源码事实：**运行时键在每次 rescan 时于 `ecxt_per_tuple_memory` 内重新求值，常量键则在初始 build 阶段固定。**架构推论：**把非常量键的执行成本放到外层每行的扫描入口，避免每次取元组都求值；若逐元组求值，嵌套循环内层扫描的表达式开销会成倍放大。

- **执行器只做适配、算法在 AM**：新增一种索引只需要 AM 实现接口；代价是执行器与 AM 之间的接口（ScanKey、IndexScanDesc、xs_recheck 等）必须稳定而清晰。
- **运行时键（参数化）**：允许 `t2.a = t1.a` 这样的条件按外层值走索引（对嵌套循环至关重要）；代价是每次重扫要重算键并 rescan，且需要 per-tuple 内存管理。
- **index-only 用可见性图**：大量减少堆访问；代价是页面不全可见时必须回退回表（否则会漏/错行），即优化是有条件的。
- **位图把「找候选」与「回表」分开**：允许一次用多个索引（交/并）、回表顺序按页；代价是位图可能 lossy，需要在堆扫描时用原始条件重检。
- **有序键扫描的重排**：支持「按距离排序」类索引且保证输出顺序；代价是要维护优先队列与「已可以输出」的判定（实现较复杂）。
- **并行位图共享一个 TIDBitmap**：让多个 worker 一起处理一个大位图；代价是共享内存管理、worker 间同步与首个 worker 的初始化负担。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeIndexscan.c` | `ExecIndexScan` | 首轮运行时键准备后经 `ExecScan` 驱动普通索引扫描取数。 |
| `src/backend/executor/nodeIndexscan.c` | `ExecIndexBuildScanKeys` | 把索引条件分类编译为 ScanKey、运行时键与数组键结构。 |
| `src/backend/executor/nodeIndexscan.c` | `ExecIndexEvalRuntimeKeys` | 在 per-tuple 内存中求值非常量键并写回 ScanKey。 |
| `src/backend/executor/nodeIndexonlyscan.c` | `IndexOnlyNext` | 惰性建立 index-only 扫描、重检 lossy 条件并返回索引元组。 |
| `src/backend/executor/nodeBitmapHeapscan.c` | `BitmapHeapNext` | 建立并迭代 TIDBitmap，按 lossy 标志逐 tuple 重检后返回。 |
| `src/backend/executor/nodeBitmapHeapscan.c` | `BitmapHeapRecheck` | EvalPlanQual 路径上以原始 bitmap 条件复核元组。 |

- `src/backend/executor/nodeIndexscan.c`：`ExecInitIndexScan`、`ExecIndexBuildScanKeys`、`ExecIndexEvalRuntimeKeys`、`ExecIndexScan`、`IndexNext`、`IndexNextWithReorder`、`ExecReScanIndexScan`。
- `src/backend/executor/nodeIndexonlyscan.c`：`ExecInitIndexOnlyScan`、`IndexOnlyNext`。
- `src/backend/executor/nodeBitmapHeapscan.c`：`ExecInitBitmapHeapScan`、`BitmapTableScanSetup`、`BitmapHeapNext`、`BitmapHeapRecheck`。
- `src/backend/executor/nodeBitmapIndexscan.c`、`nodeBitmapAnd.c`、`nodeBitmapOr.c`：位图节点族（`MultiExecProcNode` 实现）。
- `src/backend/access/heap/heapam_indexscan.c`：`heapam_index_getnext_slot`、`heapam_index_only_heap_fetch`（可见性图与回退）。
- `src/backend/access/index/indexam.c`：`index_beginscan`、`index_getnext_tid`、`index_getnext_slot`、`index_rescan`、`index_getbitmap`。

- `src/backend/executor/nodeIndexscan.c`：`ExecInitIndexScan`、`ExecIndexBuildScanKeys`、`ExecIndexEvalRuntimeKeys`、`ExecIndexScan`、`IndexNext`、`IndexNextWithReorder`、`ExecReScanIndexScan`。
- `src/backend/executor/nodeIndexonlyscan.c`：`ExecInitIndexOnlyScan`、`IndexOnlyNext`。
- `src/backend/executor/nodeBitmapHeapscan.c`：`ExecInitBitmapHeapScan`、`BitmapTableScanSetup`、`BitmapHeapNext`、`BitmapHeapRecheck`。
- `src/backend/executor/nodeBitmapIndexscan.c`、`nodeBitmapAnd.c`、`nodeBitmapOr.c`：位图节点族（`MultiExecProcNode` 实现）。
- `src/backend/access/heap/heapam_indexscan.c`：`heapam_index_getnext_slot`、`heapam_index_only_heap_fetch`（可见性图与回退）。
- `src/backend/access/index/indexam.c`：`index_beginscan`、`index_getnext_tid`、`index_getnext_slot`、`index_rescan`、`index_getbitmap`。

## 参考


- [PostgreSQL 文档：索引扫描类型](https://www.postgresql.org/docs/current/index-scanning.html) —— 说明索引扫描、index-only 与 bitmap 扫描的执行差异。
- [PostgreSQL 文档：位图扫描与 lossy 重检](https://www.postgresql.org/docs/current/using-explain.html) —— 解释 Bitmap Heap Scan 的 recheck 与 lossy 统计含义。
- [PostgreSQL 官方源码：bitmap heap 扫描节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeBitmapHeapscan.c) —— 对照 bitmap 迭代、并行共享状态与重检循环。

- [PostgreSQL 源码：nodeIndexscan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeIndexscan.c)
- [PostgreSQL 源码：nodeIndexonlyscan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeIndexonlyscan.c)
- [PostgreSQL 源码：nodeBitmapHeapscan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeBitmapHeapscan.c)
- [PostgreSQL 文档：索引类型](https://www.postgresql.org/docs/current/indexes-types.html)
- [PostgreSQL 文档：仅索引扫描与可见性图](https://www.postgresql.org/docs/current/indexes-index-only.html)

## 与主核 / AI 的关系


暂无直接对应。主核若实现 bitmap 扫描，可借鉴「页级 lossy 压缩 + 逐 tuple 重检」与「可见性图先行、未命中回退」两条边界；索引算法本身不在本层。

索引扫描节点是「检索接口适配器」的典型：执行器不关心索引的数据结构与算法，只按约定把条件（ScanKey）交给 AM、收回 TID 或元组。这里的几个模式值得迁移：**运行期参数化的键**（按上层的值重新求值并重扫，是嵌套循环/参数化查询的核心）；**有条件的优化**（index-only 只有在可见性图允许时才免回表）；**近似结果的精确化**（位图的 lossy 页要重检）；以及「把候选生成与结果获取分成两个节点、用共享位图合并多个来源」的做法 —— 这对多路检索（向量+全文+过滤）的候选合并与去重有直接类比。

