---
project: postgres
feature: table-access-method-heap
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/table/tableam.c
    symbols: [table_beginscan_catalog, table_slot_callbacks]
  - path: src/backend/access/heap/heapam_handler.c
    symbols: [GetHeapamTableAmRoutine]
  - path: src/backend/access/heap/heapam.c
    symbols: [heap_beginscan, heap_getnext, heap_insert]
---

# Heap TableAM 访问

<figure class="wiki-viz" data-viz="postgres-c01-table-access-method-heap" data-kind="flow-chart" data-title="堆表访问方法与 TableAM 接线"></figure>

## 一句话职责


Heap TableAM 把通用表访问请求分派到 heap 实现，并把 heap 的扫描、slot 与插入能力接入执行器可调用的表访问契约。

表访问方法这一层把「表能做什么」定义为一张函数指针表 `TableAmRoutine`；常见实现是堆表。上层一律通过 `table_*` 包装器调用，包装器从 `rel->rd_tableam` 取出对应的回调执行。

## 先讲个场景



数据库里「一张表」的存储形式并不只有一种。最常见的是按行存放的堆表，但系统里还有别的东西也需要被当作表来扫描或写入：比如以其他方式组织页面的访问方法、扩展提供的自定义表。执行器、优化器、统计收集、`COPY`、`VACUUM` 这些上层代码，都需要做「打开表、按快照扫描、取下一行、插入一行、看表有多大、裁剪表、采样」这些动作。如果每个上层模块都直接调用堆表的函数，那么每多一种表存储，就要在成百上千个调用点判断「这张表是哪种」。
所以有了表访问方法（Table Access Method，通常简称 TableAM）这一层接口：一张表能做的事情被写成一张函数指针表 `TableAmRoutine`；关系描述符在打开时根据目录里记录的访问方法编号，把这张表「接」到 `rd_tableam` 上。上层统一调用 `table_beginscan`、`table_scan_getnextslot`、`table_tuple_insert` 这样的包装器，包装器只做一件事 —— 查 `rd_tableam` 里对应的槽并调用它。堆表就是其中一种实现，它的回调大多指向 `heapam.c` 与 `heapam_handler.c` 里的函数。
这一页讲的是这一层接线与契约：回调表长什么样、关系怎么拿到它、公共的扫描描述符与堆表自己的扫描描述符如何嵌套、开始一次扫描与取一行的调用如何经由包装器落到堆表实现上、扫描结束时哪些资源必须归还。具体的元组可见性判断、更新与删除、页内裁剪、可见性图、WAL 都不在这一页；索引访问方法是另一套接口（`IndexAmRoutine`），也不在这里。

## 数据结构长什么样



### `TableAmRoutine`：一张很大的回调表

第 0 个字段是 `NodeTag type`，值必须是 `T_TableAmRoutine` —— 这让它可以被当作一个通用节点来传与校验。之后的回调按族分组：**slot 族**只有 `slot_callbacks(Relation)`，返回该表应当使用的 `TupleTableSlotOps`（告诉执行器这行应该存成什么形状的 slot）。**扫描族**有 `scan_begin`（给关系、快照、扫描键、并行描述符与标志，返回一个 `TableScanDesc`）、`scan_end`、`scan_rescan`、`scan_getnextslot`，以及可选的 TID 范围和 `scan_getnextslot_tidrange`（注释要求两者要么都提供，要么都不提供）。**并行扫描族**是 `parallelscan_estimate`、`parallelscan_initialize`、`parallelscan_reinitialize`，负责估算共享内存大小与初始化共享扫描状态。**索引扫描族**是 `index_scan_begin`、`index_scan_reset`、`index_scan_end`（回调自己把私有扫描状态存进 `xs_table_opaque`，并设置好取下一行的函数指针，不再单独有一个 `xs_getnext_slot` 槽位）。**写入族**有 `tuple_insert`、`tuple_insert_speculative`、`tuple_complete_speculative`、`multi_insert`、`tuple_delete`、`tuple_update`、`tuple_lock`。**按 TID 读**有 `fetch_tid`、`tuple_fetch_row_version`、`tuple_get_latest_tid`、`tuple_tid_valid`、`tuple_satisfies_snapshot`、`index_delete_tuples`。**关系维护族**有 `relation_set_new_filelocator`、`relation_nontransactional_truncate`、`relation_copy_data`、`relation_copy_for_cluster`、`relation_vacuum`、`scan_analyze_next_block`、`scan_analyze_next_tuple`、`index_build_range_scan`、`index_validate_scan`。**尺寸与 TOAST 族**有 `relation_size`、`relation_needs_toast_table`、`relation_toast_am`、`relation_fetch_toast_slice`、`relation_estimate_size`。**位图与采样族**有 `scan_bitmap_next_tuple`、`scan_sample_next_block`、`scan_sample_next_tuple`。

### `TableScanDescData`：所有表 AM 公共的扫描参数

字段有 `Relation rs_rd`、`Snapshot rs_snapshot`、`int rs_nkeys`、`ScanKeyData *rs_key`、`uint32 rs_flags`、`ParallelTableScanDesc rs_parallel`、`TableScanInstrumentation *rs_instrument`。中间还有一个联合体，放「只有某类扫描才用的数据」：bitmap 扫描的 `TBMIterator`，或 TID 范围扫描的 `{rs_mintid, rs_maxtid}` 两个 `ItemPointerData`。`rs_flags` 是 `ScanOptions` 枚举的位掩码：类型位（`SO_TYPE_SEQSCAN`、`SO_TYPE_BITMAPSCAN`、`SO_TYPE_SAMPLESCAN` 等，注释说目前只能指定一种）与行为位（`SO_ALLOW_STRAT`、`SO_ALLOW_SYNC`、`SO_ALLOW_PAGEMODE`、`SO_TEMP_SNAPSHOT`、`SO_SCAN_INSTRUMENT` 等）。上层通过包装器传的就是这些标志。

### `ParallelTableScanDescData`：并行扫描的共享头

公共部分是 `RelFileLocator phs_locator`、`bool phs_syncscan`、`bool phs_snapshot_any`、`Size phs_snapshot_off`（快照数据从结构体后多远处开始）。面向块存储的扩展 `ParallelBlockTableScanDescData` 在它后面追加 `phs_nblocks`（扫描开始时的块数）、原子量 `phs_startblock`（起始块）、`phs_numblock`（最多扫多少块，`InvalidBlockNumber` 表示不限）、`phis_nallocated`（已经分配给 worker 的块数）。每个 worker 私有的是 `ParallelBlockTableScanWorkerData`，里面记录自己已经领到了多少。

### `HeapScanDescData`：堆表的扫描描述符

第一个字段是 `TableScanDescData rs_base`，这是它能被当作通用 `TableScanDesc` 使用的原因。其后是堆表自己的状态：`rs_nblocks`（扫描开始时的块数）、`rs_startblock`、`rs_numblocks`、`rs_inited`（是否已经初始化）、`rs_coffset` 与 `rs_cblock`（非分页模式下的当前偏移与当前块）、`rs_cbuf`（当前缓冲；注释提醒：只要它不是无效值，扫描就持有那个缓冲的 pin）、`rs_strategy`（访问策略，即环形缓冲）、`rs_ctup`（当前行）、`rs_read_stream`（顺序扫描与 TID 范围扫描用的读流，按方向和策略重置）、`rs_dir` 与 `rs_prefetch_block`、`rs_parallelworkerdata`、`rs_vmbuffer`（当前块在可见性图里的缓冲）。最后是分页模式与位图扫描用的 `rs_cindex`、`rs_ntuples` 和 `rs_vistuples[MaxHeapTuplesPerPage]`。位图扫描的描述符 `BitmapHeapScanDescData` 只是在这个结构前面预留一个 `HeapScanDescData rs_heap_base`，没有额外字段 —— 所以两者可以互相强转。

### 为什么公共描述符必须是第一个字段

上层包装器（比如 `table_scan_getnextslot`）手里只有关系描述符 `rd_tableam` 和它 `scan_begin` 返回的不透明指针 `TableScanDesc`。它要把后者原样传给下一条回调，而每个具体实现（堆表、位图扫描、采样）都需要访问这些公共字段 —— 快照、扫描键、标志、并行描述符。把公共结构放在最前面并让所有具体描述符把它作为第一个成员，就能用同一个地址表示两者，不需要额外的包装层或字段偏移查询。这是一种手工的「继承」：基类在前，派生字段在后，指针强转就是向上或向下转型。

## 机制是什么



`TableAmRoutine` 是关系访问方法的函数表，覆盖 slot 回调、扫描生命周期、单元组读取与修改等能力。relcache 为关系设置 `rd_tableam`；普通上层代码通过 `table_*` 包装器使用这些回调，而不是把每一种表访问方法都写进执行器。Heap 的静态函数表 `heapam_methods` 将这些接口指向 heapam 实现；`GetHeapamTableAmRoutine` 返回这个常驻对象。

该页只讲 TableAM 接线与契约层：heap 是如何提供一组回调、通用包装如何把调用送到它。不展开具体元组可见性、更新/删除、页内剪枝、VM 或 WAL 细节；这些属于各自机制。索引访问方法也不在这里，索引扫描在此仅作为表 AM 提供取回 heap 元组回调的调用背景。

表访问方法要区分三个东西：**接口**（`tableam.h` 里的 `TableAmRoutine` 与所有 `table_*` 包装器）、**实现**（堆表在 `heapam.c` 与 `heapam_handler.c`，其他表存储各自实现）、**接线**（关系打开时由访问方法处理器把实现挂到 `rd_tableam` 上）。本页主要讲第三件事与第二件事里扫描那一部分，因为读代码时最容易迷失的就是从 `table_beginscan` 跳到 `heap_beginscan` 之间发生了什么。

表访问方法在系统里的位置可以这样理解：它是**执行器与存储之间的契约面**。执行器（以及优化器估算、维护命令）只需要知道「有一个表，可以按快照扫，可以按 TID 取，可以插入」，而不需要知道页怎么排、元组头多长、可见性位在哪里。这些都属于实现内部。也正因为契约面要覆盖这么多动作，它被拆成许多函数指针而不是一个「对象」；每个指针的语义、对资源生命周期的要求都写在 `tableam.h` 的注释里，读这套代码时注释本身就是规范的一部分。

从实现角度看，堆表把「扫描」这条主线做成了两层：通用的开始与结束在 `tableam.c`/`heapam.c` 的外层完成，真正的「在页之间移动、在页内找下一条可见行」在内部函数（`heapgettup` 与 `heapgettup_pagemode`）里。外层的回调只负责准备状态与包装结果，因此不同表 AM 实现扫描回调时，只需要处理自己描述符里的字段。

## 怎么实现的



1. relcache 在初始化关系访问方法时，通过 handler OID 调用 handler 函数取得 `TableAmRoutine`；`GetTableAmRoutine` 检查返回值类型并断言必需回调不为空。heap 的 handler 路径最终取得 `heapam_methods`。
2. `heapam_methods` 静态登记回调：扫描族指向 `heap_beginscan`、`heap_endscan`、`heap_getnextslot` 等；插入回调 `heapam_tuple_insert` 从 slot 取出 heap tuple 后调用 `heap_insert`，并把写入后的 TID 复制回 slot。函数表生命周期为服务器进程生命周期，关系只持有其指针。
3. 上层扫描通过 `table_beginscan` 一类包装器提供 snapshot、scan key 和 flags；公共入口校验调用方不得传内部扫描类型位，再派发到 `rel->rd_tableam->scan_begin`。目录扫描专用 `table_beginscan_catalog` 选择 catalog snapshot、注册其生命周期，并启用相应扫描选项。
4. `heap_beginscan` 分配 heap 专用 `HeapScanDescData`，保存 relation、snapshot、keys、flags 和可选并行描述符；它增加 relation 引用，初始化扫描状态。若 snapshot 不是 MVCC snapshot，就关闭 page-at-a-time 模式；非法 historic snapshot 对非目录关系会报错。
5. `initscan` 固定本次扫描的块数，并按标志/关系大小建立或释放 bulk-read strategy、设置同步扫描起点和 read stream。并行扫描以共享并行描述符给出的块数/状态为准。heap 旧式 `heap_getnext` 仍可直接使用，但先检查关系确实是 heap AM；通用路径 `heap_getnextslot` 则将当前 tuple 放入调用方 slot。
6. 结束或 rescan 时释放缓冲 pin、read stream、strategy、临时 snapshot 与扫描描述符；扫描对象持有的 relation 引用在结束时归还。扫描页内容访问时由内部取元组路径取得/释放 buffer lock，返回的数据依赖 pin 的生命周期。

一个容易忽略的点是「公共包装器在哪里检查、检查什么」。以扫描为例，`table_beginscan_common` 会校验调用方没有传入仅供内部使用的扫描类型位（位图扫描、并行扫描这类由特定执行器路径发起的类型），通过后才派发出。这属于防御性检查：类型位决定堆表内部的资源分配方式，误传会让分配的结构尺寸与后续强转不匹配。

另一个点是 `initscan` 在开始与重扫时都会被调用：它负责「根据当前标志与关系状态决定扫哪些块、从哪开始、用什么访问策略」。把块数与起点定在扫描开始时（而非每取一页都重算）保证了这次扫描看到的页范围是稳定的，即使期间关系被并发扩展。

再谈「包装器」这一层普遍做的事。`table_*` 系列包装器大多只有几行：取 `relation->rd_tableam`，把参数原样传进对应的回调。它们的价值在于两处。一是把「访问方法」这个间接层固定在唯一的位置：执行器里不会出现任何具体的 AM 名字。二是做少量统一的检查或转译，比如 `table_beginscan_common` 对扫描类型位的校验、`table_slot_callbacks` 对没有 `rd_tableam` 的关系（外部表、视图、分区表）的兜底处理 —— 外部表历史上期望拿堆元组 slot，视图与分区表给虚拟 slot。这些例外恰好说明了「大多数关系有 `rd_tableam`，但不是全部」这一事实。

另外，堆表自己的回调里有一批直接复用了「按块组织存储」的通用工具：`heapam_methods` 里的 `parallelscan_estimate`、`parallelscan_initialize`、`parallelscan_reinitialize`、`relation_size` 都填的是 `table_block_*` 系列函数。这些函数并不依赖堆表的具体结构，只假设「表是按块编号组织的」，所以可以被任何按块组织的表 AM 直接复用。

## 一次操作里数据怎么变



### 从目录到函数表：关系打开时

一条关系在 `pg_class` 里记录了它的访问方法（一个 OID，也就是访问方法在目录里的行）。relcache 构造该关系的描述符时，用这个 OID 找到访问方法并调用它的 handler 函数。堆表的 handler 是 `heap_tableam_handler`，只有一句话：返回 `&heapam_methods`。拿到返回值后要先按 `NodeTag` 确认它是 `T_TableAmRoutine`，再确认「必需的回调都不为空」，都通过才把它存进 `rd_tableam`。`heapam_methods` 是 `heapam_handler.c` 里的静态常量结构，里面每个槽位都用指定初始化器写成 `heap_beginscan`、`heap_getnextslot`、`heapam_tuple_insert` 这样的函数名。`GetHeapamTableAmRoutine()` 直接返回它的地址，供内部代码不走目录也能取到。它的生命周期与进程相同，所以关系只持有指针，不需要负责释放。

### 开始一次目录扫描

以 `table_beginscan_catalog(relation, nkeys, key)` 为例。它先算出标志：`SO_TYPE_SEQSCAN | SO_ALLOW_STRAT | SO_ALLOW_SYNC | SO_ALLOW_PAGEMODE | SO_TEMP_SNAPSHOT`；然后 `RegisterSnapshot(GetCatalogSnapshot(relid))` 把目录快照登记为「扫描结束时需要注销」，因为带了这个临时快照标志。最后交给 `table_beginscan_common`。公共函数检查调用者没有传那些只能由内部使用的扫描类型位（例如位图扫描、并行扫描专用的类型），再调用 `relation->rd_tableam->scan_begin(relation, snapshot, nkeys, key, NULL, flags)`。对堆表，这就是 `heap_beginscan`。

`heap_beginscan` 做的事情按顺序是：`RelationIncrementReferenceCount(relation)`，让这个关系描述符在扫描期间不会被释放；按 `SO_TYPE_BITMAPSCAN` 决定分配 `BitmapHeapScanDescData` 还是 `HeapScanDescData`；把 `rs_rd`、`rs_snapshot`、`rs_nkeys`、`rs_flags`、`rs_parallel` 填进基结构，按 `SO_SCAN_INSTRUMENT` 分配或置空计数结构；`rs_strategy` 置空（后面 `initscan` 再设），`rs_cbuf` 置为无效；若快照不为空却不是 MVCC 快照，就从标志里去掉 `SO_ALLOW_PAGEMODE`；若是 historic 快照而不允许逻辑解码访问这个关系，报错「不能在逻辑解码期间查询非目录表」；若这次是顺序扫描或采样扫描，对一个可串行化事务而言堆扫描没有更细的锁粒度，所以整个关系加一个谓词锁（注释同时指出，保证快照非空）。接着把当前行的 `t_tableOid` 记下，并行扫描时分配 worker 自己的块分配记录，有扫描键则复制一份 `ScanKeyData`（放在这里而不是 `initscan` 里，因为重扫也会调 `initscan`，那样会重复分配），`rs_read_stream` 置空，调 `initscan(scan, key, false)` 定下块数、起点、访问策略等，最后 `rs_vmbuffer` 置为无效并返回。

### 取下一行

执行器调 `table_scan_getnextslot(scan, direction, slot)`，包装器转发到 `rd_tableam->scan_getnextslot`，堆表是 `heap_getnextslot`。它先看 `rs_flags` 有没有 `SO_ALLOW_PAGEMODE`：有就走 `heapgettup_pagemode(scan, direction, rs_nkeys, rs_key)`，没有就走 `heapgettup`。前者按页为单位推进：取到一页后先用快照对这页上的所有行做一遍可见性检查，把可见行的偏移塞进 `rs_vistuples[]`、个数进 `rs_ntuples`，之后每次调用只是在这一小段数组里往后走一格；后者则是每次调用推进到下一个候选行再当场判断可见性。两条路最终都把「当前行」放在 `rs_ctup` 里（并让 `rs_cbuf` 指向包含它的缓冲、持有 pin）。函数检查 `rs_ctup.t_data == NULL`：是则 `ExecClearTuple(slot)` 并返回 false 表示扫完了；否则 `pgstat_count_heap_getnext` 记一次取行，再用 `ExecStoreBufferHeapTuple(&scan->rs_ctup, slot, scan->rs_cbuf)` 把行装进调用者的 slot —— 这一步同时让 slot 持有那个缓冲的 pin，行数据在下一次取行或扫描结束之前保持有效。

旧的内部入口 `heap_getnext(sscan, direction)` 返回裸的 `HeapTuple`、不经过 slot，它的开头先检查 `rs_rd->rd_tableam == GetHeapamTableAmRoutine()`，防止把别的表 AM 的扫描描述符当堆表来用。

### 重扫与结束

`heap_rescan` 保留描述符本身，用新的扫描键再调一次 `initscan`，并可以借 `set_params` 改变访问策略、同步扫描、分页模式三个开关。`initscan` 决定 `rs_nblocks`（并行扫描用共享描述符里的值，否则取关系当前的块数）、按起始块或同步扫描的位置设 `rs_startblock`、按策略标志建立或释放 `rs_strategy`、把 `rs_cbuf` 与 `rs_ctup` 复位。`heap_endscan` 归还所有资源：当前缓冲的 pin 与锁、`rs_read_stream`、访问策略、`rs_vmbuffer`、扫描键数组、行指针数组、并行 worker 数据，并 `RelationDecrementReferenceCount` 抵消开始时的递增；临时快照由上层包装器注销。每一步都与开始时的某一个动作对应，漏掉一项就会表现为缓冲泄漏、内存泄漏或引用计数不归零的警告。

## 边界与常见误解



- 以为所有表都走堆表函数：不是。上层代码应当调用 `table_*` 包装器，由 `rd_tableam` 决定真正执行的是谁；只有明确知道自己操作的是堆表的地方才直接调 heap 接口。
- 以为 `heap_getnext` 可以随便用在任何表的扫描描述符上：不行。它会检查关系的表访问方法是否为堆表，否则 ERROR。
- 以为分页模式对所有快照都安全：不是。`heap_beginscan` 在快照不是 MVCC 快照时会主动去掉 `SO_ALLOW_PAGEMODE` 位，因为整页的可见性判断依赖于 MVCC 快照的语义。
- 以为 historic 快照对任意表都能用：只能用于逻辑解码可访问的目录表，否则报错。
- 以为开始扫描只是填填字段：它还会增加关系引用计数、在可串行化事务里为顺序扫描与采样扫描加整个关系的谓词锁。
- 以为 `HeapScanDescData` 与 `TableScanDescData` 是两种类型：前者把后者嵌在头部，包装器传的是基地址，堆表实现拿到之后强转回来；位图扫描描述符更进一步，与堆表扫描描述符完全同布局。
- 以为扫描键在每次重扫时都会重新分配：不会，分配在 `heap_beginscan` 里做一次，`heap_rescan` 只是重新拷入内容。
- 以为 `heap_getnextslot` 返回后数据一直有效：不是。有效性与 `rs_cbuf` 的 pin 绑定，下一次取行或扫描结束就可能在缓存的驱逐中被回收，所以调用方要么当场拷走，要么用 slot 持有 pin。
- 以为 TID 范围扫描的回调可以只实现一个：不可以，`scan_set_tidrange` 与 `scan_getnextslot_tidrange` 要么都提供，要么都不提供。
- 以为并行扫描的块分配是各 worker 自己数的：不是，它由共享描述符上的原子量分配，各 worker 通过 `ParallelBlockTableScanWorkerData` 记自己的进度。

## 关键取舍


- 源码事实：TableAM 采用常驻函数表与统一包装器；`GetTableAmRoutine` 在调试断言中要求核心回调齐备。架构推论：相较在执行器中按 AM 类型写分支，这让新 AM 能在共同契约下接入，但必须实现大量一致的生命周期与错误语义；把回调都做成可选会把缺失能力推迟为运行期分支和失败。
- 源码事实：heap 同时保留 `heap_getnext` 这种 heap 专用直接接口，并提供 `scan_getnextslot` 供通用 TableAM 使用；旧式入口主动检查 `rd_tableam`。架构推论：兼容直接调用者可以渐进迁移，但增加了双入口维护成本；不保留直接接口会要求所有历史调用点同步改造，而无检查的旧入口则可能把非 heap 扫描描述符错当成 heap 状态。
- 源码事实：`heap_beginscan` 会在非 MVCC snapshot 下禁用 page-at-a-time；该入口还有针对非目录 historic snapshot 的错误分支。架构推论：页批处理依赖 MVCC 语义，而不是所有 snapshot 均可套用的纯性能开关；若强行沿用，单页可见性假设可能不成立。

- **函数指针表而不是执行器里的分支**：新表存储只需实现接口，执行器无需改动；代价是接口很大，实现者要理解几十个回调的语义与错误处理约定。
- **必需回调在接线时校验**：缺失能力尽早暴露；代价是没办法提供「部分实现」的表存储。
- **公共描述符嵌在实现描述符的头部**：包装器传一个不透明指针即可，无需虚表或装箱；代价是实现者必须遵守布局约定（注释里明说位图扫描描述符没有自己的字段就是为了能这样强转）。
- **保留堆表专用的直接接口**（如 `heap_getnext`）：兼容已有调用点；代价是两条入口并存，直接接口还得自己检查关系的表 AM。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/table/tableam.c` | `table_beginscan_catalog` | 为 catalog 建立已注册的 catalog snapshot，再以公共 TableAM 扫描入口传入固定扫描选项。 |
| `src/backend/access/table/tableam.c` | `table_slot_callbacks` | 按 relation 的 `rd_tableam` 选择 slot ops；对外表和 view/分区表提供兼容的回退 slot 类型。 |
| `src/backend/access/heap/heapam_handler.c` | `GetHeapamTableAmRoutine` | 返回静态 heap 回调表，使 relcache 可将 heap 能力挂到关系上。 |
| `src/backend/access/heap/heapam.c` | `heap_beginscan` | 分配并初始化 heap 专用扫描描述符，绑定 relation、snapshot 与扫描参数。 |
| `src/backend/access/heap/heapam.c` | `heap_getnext` | 执行 heap 专用的下一元组读取，并防止调用者把非 heap AM 描述符传入。 |
| `src/backend/access/heap/heapam.c` | `heap_insert` | 执行 heap 插入回调最终落到的物理 tuple 插入流程；本页只以它说明分派终点。 |

- `src/include/access/relscan.h`：`TableScanDescData`、`ParallelTableScanDescData`、`ParallelBlockTableScanDescData`。
- `src/include/access/heapam.h`：`HeapScanDescData` 与堆表扫描相关声明。
- `src/backend/access/heap/heapam_handler.c`：`heapam_methods` 与 `heap_tableam_handler`。
- `src/backend/access/heap/heapam.c`：`initscan`、`heap_beginscan`、`heap_rescan`、`heap_endscan`、`heap_getnextslot`。

## 与主核 / AI 的关系


当前主核以多模态对象和独立存储模块组织能力，没有 PostgreSQL 式 `TableAmRoutine` 可插拔堆表协议的直接对应物。对照时可借鉴“稳定契约与存储实现分离”的边界，但不能据此推断主核存在 heap tuple 或相同回调生命周期。

这里展示的是「能力表 + 运行期绑定」的结构：一组函数指针构成契约，每个实现提供一份静态实例，对象（这里是关系）在构造时绑定到某个实例，调用方只面对契约。这和驱动模型、文件系统操作表是同一类东西；区别在于这里的契约非常宽（几十个回调），因为它描述的不是一个窄接口，而是「一种存储」的全部能力。

## 参考


- [PostgreSQL 文档：表访问方法](https://www.postgresql.org/docs/current/tableam.html) —— 介绍表访问方法的扩展入口与 SQL 可见行为。
- [PostgreSQL 官方源码：TableAmRoutine 契约](https://github.com/postgres/postgres/blob/master/src/include/access/tableam.h) —— 支撑函数表回调与扫描契约的说明。

- [PostgreSQL 官方文档：Table Access Method 接口（源码注释与概述）](https://www.postgresql.org/docs/current/tableam.html)
- [PostgreSQL 源码：tableam.h](https://github.com/postgres/postgres/blob/master/src/include/access/tableam.h)
- [PostgreSQL 源码：heapam_handler.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heapam_handler.c)
- [PostgreSQL 官方文档：默认表访问方法](https://www.postgresql.org/docs/current/runtime-config-resource.html)

