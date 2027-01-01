---
project: postgres
feature: index-am-framework
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/index/indexam.c
    symbols: [index_open, index_beginscan]
  - path: src/backend/access/index/genam.c
    symbols: [RelationGetIndexScan, BuildIndexValueDescription]
---

# 通用 IndexAM 扫描框架

<figure class="wiki-viz" data-viz="postgres-d01-index-am-framework" data-kind="flow-chart" data-title="通用 IndexAM 扫描框架：索引访问方法的统一接口层"></figure>

## 一句话职责


通用索引访问层把关系打开、快照与扫描状态接到具体索引 AM 的回调上，并统一管理扫描资源的生命周期。

索引访问方法层（`indexam.c`、`genam.c`）为所有索引类型提供统一入口：`index_open` 打开并验证索引关系，`index_beginscan` 配合 AM 的 `ambeginscan` 建立 `IndexScanDesc` 并接上堆表侧扫描状态，`index_rescan` 重扫，`index_endscan` 按两边先、描述符后的次序释放。

## 先讲个场景


索引不是只有 B 树一种。PostgreSQL 里还有哈希索引、全文检索用的 GIN、多维的 GiST 与 SP-GiST、范围摘要的 BRIN 等等。它们的页内结构、查找方式、能否按顺序返回都各不相同。但在执行器、优化器、系统目录扫描、唯一性约束检查这些上层的眼里，它们都是一种东西：给定一个索引关系、一组扫描键和一个快照，能一个接一个地交出满足条件的堆表位置（TID），或者一次交出一个位图。要往索引里加一项时，也是同一套调用。
隔开两边的就是索引访问方法（Index Access Method，简称索引 AM）这一层接口。每个索引 AM 向系统提供一张函数指针表 `IndexAmRoutine`，关系描述符里有 `rd_indam` 指向它。通用层 `indexam.c` 与 `genam.c` 做的是两边都需要、且与算法无关的事：打开和关闭索引关系、分配扫描描述符、把快照与扫描键放进去、把堆表侧的扫描状态接上、调用 AM 的对应回调、最后按正确次序释放资源。具体怎么比较键、怎么在页里定位、怎么返回下一个 TID，是 AM 自己的代码。
这一页讲的是这个框架在「扫描」这条链上的部分：索引关系的打开与锁、扫描描述符里都有哪些字段、开始扫描时逐层做的事、重扫与结束时的清理以及清理次序、位图扫描入口的差异。它不实现任何一种索引算法，也不负责规划器是否选它。

## 数据结构长什么样


### 索引访问方法的回调用什么组织

`IndexAmRoutine` 是每个索引 AM 提供的函数指针表，通常以 `ambeginscan`、`amrescan`、`amendscan`、`amgettuple`、`amgetbitmap`、`aminsert`、`ambuild`、`amvacuumcleanup`、`amcanreturn`（能否为 index-only 扫描返回值）、`ampredlocks`（是否自己做谓词锁）等命名。`RelationGetIndexScan` 的调用者（AM 的 `ambeginscan` 实现）拿到的是一个描述了通用字段的空结构，AM 在其中填自己的 `opaque`。名字里带 `am` 的成员就是框架会调的入口。框架在调用前会用宏（如 `CHECK_REL_PROCEDURE`、`CHECK_SCAN_PROCEDURE`）确认必要的回调存在。

### `IndexScanDescData` 的字段分组

第一组是**扫描参数**：`heapRelation`（堆表关系；位图扫描时为 NULL）、`indexRelation`、`xs_snapshot`（可见性快照）、`numberOfKeys` 与 `keyData`（扫描键的个数与数组，每个键是一个 `ScanKeyData`：操作符策略号、比较函数、附加参数、要比较的值等）、`numberOfOrderBys` 与 `orderByData`（排序键，用于 `ORDER BY` 里使用索引的距离）、`xs_want_itup`（调用者要 AM 在返回 TID 的同时把索引项的数据也填好）、`xs_temp_snap`（扫描结束时是否要注销快照）。

第二组是**给 AM 的信号**：`kill_prior_tuple`（上一个返回的 TID 已经死了，请在下一次调用时把那个索引项标记为可删）、`ignore_killed_tuples`（不要返回已标记为死的项）、`xactStartedInRecovery`（本事务是否在恢复中开始 —— 它影响能否做 kill 或看到 killed）。`opaque` 是 AM 私有的指针。

第三组是**返回的数据**：`xs_itup` 与 `xs_itupdesc`，或 `xs_hitup` 与 `xs_hitupdesc`（index-only 扫描时 AM 返回的值，可以是索引元组形式或堆元组形式）；`xs_heaptid`（结果 TID）、`xs_heap_continue`（还有更多与这个 TID 相关的行需要继续取，例如普通索引扫描遇到 HOT 链）、`xs_recheck`（返回之前必须重新验证扫描键）、`xs_recheckorderby` 与 `xs_orderbyvals`/`xs_orderbynulls`（排序键的值及其下界）。

第四组是**堆表侧**（堆表访问方法自己的状态）：`xs_table_opaque` 与 `xs_getnext_slot` 回调；以及早前讲过的 `xs_blkswitch_count` 相关的访问页限额字段。第五组是**可选的伴随数据**：`instrument`（性能计数）、`parallel_scan`、`xs_name_cstring_attnums` 与 `xs_name_cstring_buf`（index-only 时把以 cstring 存储的 name 键补足为 `NAMEDATALEN` 长度的缓冲）。

### `IndexScanInstrumentation` 与并行描述符

`instrument` 是一个由上层提供的可选结构，AM 在 `amgettuple` 与 `amgetbitmap` 里累加一些计数（读的页数、返回的项数等），供 `EXPLAIN (ANALYZE)` 之类展示。`parallel_scan` 是一个指向共享内存的并行索引扫描描述符（`ParallelIndexScanDesc`），由 `index_beginscan_parallel` 传入，用于并行创建索引或并行扫描中多个参与者的同步。这两个都是「如果给了就填」的角色，不会改变扫描的逻辑。

### 扫描键里装的是什么

一次索引扫描要表达的条件（例如「col = 5」「col > 10 且 col < 20」）被翻译成一组 `ScanKeyData`：每个键有操作符的策略号（表示「等于」「大于等于」「小于」等，这由该列的操作符类定义）、比较函数（由操作符类给出，它知道怎么比较两个该类型的值，还可能返回「是否还要回表重查」）、要比较的值（一个 Datum 加它的空值标志），以及标志位。`keyData` 是一个定长数组，个数就是 `numberOfKeys`。排序键 `orderByData` 与 `ORDER BY` 里用索引的距离有关（比如按向量距离或几何距离排序），它们在数组里的顺序与 `numberOfOrderBys` 一致。《`amgettuple` 的约定是：它只会返回「按这些键可能是匹配的」项，`xs_recheck` 提醒上层还需要重新检查全部条件 —— 因为索引的比较函数可能只能给出一个宽泛的范围（比如损失性比较）。

### 描述符里各字段由谁负责填写

为了避免读代码时弄混，可以把归属分成几类：`indexRelation`、`heapRelation`、`numberOfKeys`、两个键数组由通用层与 AM 的构造辅助（`RelationGetIndexScan`）在开始时填好；`xs_snapshot`、`instrument`、`parallel_scan`、`xs_temp_snap` 由 `index_beginscan_internal` 填；`xs_want_itup` 与堆表侧状态由内部函数与 `table_index_scan_begin` 填；`xs_itup`/`xs_heaptid` 等结果字段由 AM 在每次 `amgettuple` 里填；`kill_prior_tuple` 由调用方（堆表）置位；`opaque` 由 AM 自己分配。这种「各填各的字段」的分工没有类型系统检查，完全靠代码约定。

## 机制是什么



IndexAM 框架提供 AM 无关的入口和 `IndexScanDesc` 描述符；关系的 `rd_indam` 保存索引访问方法回调，框架按需调用 `ambeginscan`、`amrescan`、`amgettuple` 或 `amgetbitmap` 等接口。具体 AM 决定如何比较键、定位索引页以及返回 TID，通用层不实现 B-tree、GIN 等索引算法。

普通索引扫描要有调用者持有的 heap 与 index 关系锁，并带有合法快照。框架保存快照、扫描键数量、索引关系引用及可选 heap/table-AM 状态，结束时释放其引用和扫描内存。它不负责规划器是否选择某个索引，也不代替 heap/table AM 做可见性判定与取行；`BuildIndexValueDescription` 是错误信息辅助函数，会先检查行级安全与列读取权限，不能作为通用数据导出接口。

这套框架的关键是把「一次索引扫描」拆成两端＋一个共享描述符：索引 AM 负责「下一个 TID 是什么」，堆表访问方法负责「这个 TID 对应哪一行、可见吗」，而描述符同时装着两端的私有指针和公共参数（快照、键、结果 TID、index-only 的返回值）。通用层不碰任何索引页，但它规定了两端如何被启动、重扫、收尾，以及哪些字段由谁设置（比如 `xs_getnext_slot` 由堆表设置、`opaque` 由 AM 设置）。

这套框架的关键是把「一次索引扫描」拆成两端＋一个共享描述符：索引 AM 负责「下一个 TID 是什么」，堆表访问方法负责「这个 TID 对应哪一行、可见吗」，而描述符同时装着两端的私有指针和公共参数（快照、键、结果 TID、index-only 的返回值）。通用层不碰任何索引页，但它规定了两端如何被启动、重扫、收尾，以及哪些字段由谁设置（比如 `xs_getnext_slot` 由堆表设置、`opaque` 由 AM 设置）。

还要注意框架并不规定 AM 只能实现一种扫描：同一个 AM 可以同时提供 `amgettuple`（逐项）与 `amgetbitmap`（位图）两个能力。选哪一个由上层决定：普通索引扫描走 `amgettuple`；代价估算倾向位图时把可用索引的条件交给 `amgetbitmap`，让 AM 一次给出一个位图，再由位图堆扫描按块读取。两条路径用的是同一个描述符类型（只是位图入口不初始化堆表侧），但返回结果的方式完全不同。

## 怎么实现的



1. `index_open` 通过 `relation_open` 打开 OID 对应关系，再验证其 relkind 为普通或分区索引；不存在或对象类型错误会报错。锁由传入的 lockmode 决定，`index_close` 可按要求释放锁，否则锁可延续至事务结束。
2. `index_beginscan` 要求有效 snapshot，并拒绝不适用于目标 heap 的 historic snapshot；进入内部初始化时检查正在 reindex 的关系，必要时对不支持 predicate lock 的 AM 加关系级谓词锁。
3. 内部入口增加 relcache reference count，再经 `rd_indam->ambeginscan` 取得 AM 的描述符。`RelationGetIndexScan` 分配并初始化通用 `IndexScanDescData`，其中包含 `indexRelation`、键计数、`keyData` / `orderByData` 和 AM 私有 `opaque` 等状态。
4. 框架将 snapshot、instrumentation 和 parallel scan 描述符写入 scan；有 heap relation 时设置 heap 及 index-only 请求，并调用 `table_index_scan_begin` 建立 table-AM 侧状态。bitmap 入口不传 heap relation，也不初始化该侧状态。
5. `index_rescan` 检查键数与开始扫描时一致，重置 table-AM scan state，再调用 AM 的 `amrescan`；扫描读取和键匹配细节留给 AM。
6. `index_endscan` 先结束 table-AM 状态，再调用 AM 的 `amendscan`，递减 relcache 引用，按临时快照标记注销 snapshot，最后由 `IndexScanEnd` 释放通用键数组与描述符。错误/中断由 PostgreSQL 错误清理框架回收资源。

有几点值得单独记住。其一，`index_beginscan` 的这一路参数里 `index_only_scan` 并不直接让 AM 做不同的事，而是被写到 `scan->xs_want_itup` 上，AM 的 `amgettuple` 据此决定是否填 `xs_itup`/`xs_hitup`；决定要不要回表的是堆表那边的 `heapam_index_getnext_slot`，它读的正是这个字段的组合。其二，`RelationGetIndexScan` 是多数 AM 在 `ambeginscan` 里调的辅助函数：它分配通用描述符（清零）、按个数分配键数组，并把 `indexRelation` 填好；AM 再加上自己的 `opaque`。其三，`SCAN_CHECKS` 一类宏在调试态会检查扫描描述符是否仍然有效、AM 回调是否齐备 —— 它们不改变正常路径的行为，只在开发时抓错。

另一个是谓词锁的分界：如果 AM 自己实现了谓词锁（`ampredlocks` 为真，如 B 树），框架就不替它加整关系的谓词锁；否则整个索引被看成不可细分的冲突单位。而 index-only 扫描时堆表跳过读堆页的那一页，仍要显式加页级谓词锁（见 c15）。

有几点值得单独记住。其一，`index_beginscan` 的参数里 `index_only_scan` 并不直接让 AM 做不同的事，而是被写到 `scan->xs_want_itup` 上，AM 的 `amgettuple` 据此决定是否填 `xs_itup`/`xs_hitup`；决定要不要回表的是堆表那边的 `heapam_index_getnext_slot`。其二，`RelationGetIndexScan` 是多数 AM 在 `ambeginscan` 里调的辅助函数：它分配通用描述符（清零）、按个数分配键数组，并把 `indexRelation` 填好；AM 再加上自己的 `opaque`。其三，`SCAN_CHECKS` 一类宏在调试态检查扫描描述符是否仍然有效、AM 回调是否齐备 —— 它们不改变正常路径的行为，只在开发时抓错。

另一个是谓词锁的分界：如果 AM 自己实现了谓词锁（`ampredlocks` 为真，如 B 树），框架就不替它加整关系的谓词锁；否则整个索引被看成不可细分的冲突单位。而 index-only 扫描时堆表跳过读堆页的那一页，仍要显式加页级谓词锁（见 c15）。

关于 index-only 的 `xs_name_cstring_attnums`：某些操作符类为了压缩存储把 `name` 类型的键以 cstring 形式存进索引（不带固定长度的填充）。当 index-only 扫描直接把这些值交给上层时，它们必须被还原为 `NAMEDATALEN` 长、以零填充的 name。这个数组记录了哪些索引列属于此情形，`xs_name_cstring_buf` 是给它们用的缓冲；这段逻辑放在通用层是因为它涉及的是「列的类型与操作符类的输入类型不一致」这种跨 AM 的情况，而不是某个 AM 的私有知识。

## 一次操作里数据怎么变


### 打开索引关系

`index_open(relationId, lockmode)`：先 `relation_open(relationId, lockmode)` 拿到关系的 relcache 项，再 `validate_relation_as_index` 检查它的 `relkind` 是普通索引或分区索引，不是就报错。`try_index_open` 则是对象不存在时返回 NULL 而不报错，同样验证类型。`index_close(relation, lockmode)`：先 `RelationClose(relation)` 关掉本进程对这个 relcache 项的引用；若给定 `lockmode` 不是 `NoLock`，再 `UnlockRelationId` 释放那把锁。这个设计允许多种用法：打开时拿锁，关闭时一并放掉；或者打开时拿锁、关闭时不放（传 `NoLock`），让锁一直持有到事务结束由事务系统统一释放。锁与 relcache 引用是分别管理的。

### 开始一次扫描

`index_beginscan(heapRelation, indexRelation, index_only_scan, snapshot, instrument, nkeys, norderbys, flags)` 先断言快照有效（不是 `InvalidSnapshot`），并检查历史快照（`IsHistoricMVCCSnapshot`）不能用于逻辑解码不可访问的非目录表，否则报错。然后转给 `index_beginscan_internal`。

内部函数做的是：调用关系检查与回调存在检查；如果这个 AM 的 `ampredlocks` 为假（它自己不做谓词锁），就对该索引加一个关系级的谓词锁（串行化事务的冲突检测用）；`RelationIncrementReferenceCount(indexRelation)` 给索引的 relcache 项加引用计数，扫描期间描述符持有索引关系的指针，必须保证它不被释放；调用 `rd_indam->ambeginscan(indexRelation, nkeys, norderbys)`，由 AM 分配并返回一个 `IndexScanDesc`（多数 AM 的实现里是 `RelationGetIndexScan(indexRelation, nkeys, norderbys)`，它会 `palloc0` 通用描述符、按个数分配两个键数组，并把 `indexRelation` 填好）。

拿到描述符之后，框架填公共字段：`parallel_scan`、`xs_temp_snap`、`xs_snapshot`、`instrument`。然后若有 `heapRelation`（也就是这不是位图扫描）：置 `scan->heapRelation`、`scan->xs_want_itup = index_only_scan`、`scan->xs_heap_continue = false`；若正在做 index-only 扫描，还遍历索引的键列找出那些「以 cstring 类型存储在索引里、而操作符类输入类型本来是 name」的列，分配一个 `xs_name_cstring_attnums` 列表和一个 `xs_name_cstring_buf` 缓冲（每列一个 `NAMEDATALEN` 长度的槽），供之后填槽时把 cstring 补成 name；最后调用 `table_index_scan_begin(scan, flags)` 让堆表访问方法建立它那一侧的状态（堆表会设 `xs_table_opaque` 与 `xs_getnext_slot` 回调），并用断言确认两者都被设上了。若没有 `heapRelation`（位图扫描），就不做这一组初始化。

`index_beginscan_bitmap(indexRelation, snapshot, instrument, nkeys)` 是位图扫描的入口：断言快照是类 MVCC 的；调用同一个内部函数，但 `heapRelation` 传 NULL、`norderbys` 为 0、flags 为 `SO_NONE`。所以它只初始化索引侧。

### 重扫与结束

`index_rescan(scan, keys, nkeys, orderbys, norderbys)`：先做通用检查（`SCAN_CHECKS`）与 `amrescan` 回调存在检查。断言 `nkeys == scan->numberOfKeys` 且 `norderbys == scan->numberOfOrderBys` —— 键的数量固定，不能改变，只能换内容。若 `xs_table_opaque` 非空就 `table_index_scan_reset(scan)`（堆表那边把换页计数清零、保留缓冲的 pin）；把 `kill_prior_tuple` 与 `xs_heap_continue` 都清掉（「for safety」）；最后调用 `rd_indam->amrescan(scan, keys, nkeys, orderbys, norderbys)`。若只重扫不换键，两个键数组可传 NULL。

`index_endscan(scan)`：做检查，先 `table_index_scan_end(scan)` 让堆表侧释放它的缓冲 pin 与状态，再调用 AM 的 `amendscan`（释放 `opaque` 里的东西与 AM 自己持有的缓冲）；`RelationDecrementReferenceCount` 抵消开始时的引用；若 `xs_temp_snap` 为真，注销快照；最后 `IndexScanEnd(scan)` 释放键数组与描述符本身。清理的次序有意义：两端都先归还它们各自持有的资源（缓冲 pin 等），最后才是描述符与键数组。若中途出错，错误清理机制会通过资源拥有者与内存上下文回收这些。

## 边界与常见误解


- 以为这一层实现了索引查找：不，查找、页访问、键比较都在各 AM 的回调里（`amgettuple` 等）。
- 以为 `IndexScanDescData` 只属于索引 AM：不是，它还装着堆表侧的状态与回调（`xs_table_opaque`、`xs_getnext_slot`），两端共享一个描述符。
- 以为位图扫描与普通索引扫描用同样的初始化：位图入口不传堆关系，也不初始化堆表侧状态；结果是一个位图而不是一行行的 TID。
- 以为键的数量可以在重扫时改变：不能，`index_rescan` 断言个数一致。
- 以为 `index_close` 一定释放锁：传了 `NoLock` 就不释放，锁可以由事务结束时统一放。
- 以为开始扫描时不拿任何资源：它会增加 relcache 引用计数、可能加谓词锁（AM 不支持时）、并让两端分配状态。
- 以为 `xs_temp_snap` 表示快照是临时的：它的含义是「扫描结束时应当注销这个快照」，由开始扫描的调用者设置。
- 以为 `kill_prior_tuple` 是 AM 自己设的：不是，是堆表（或调用者）告诉索引 AM「上次返回的那个 TID 可以杀」，由 AM 在下次调用时处理。
- 以为 `xs_heap_continue` 对 index-only 也可能为真：index-only 扫描不会停在半条 HOT 链上（不会发生），该字段只在普通索引扫描使用非 MVCC 快照时可能有意义。
- 以为 historic 快照可用于任意表：只能用于逻辑解码可访问的目录表，否则报错。
- 以为 `BuildIndexValueDescription` 可以当数据导出接口：不能，它在 RLS 开启或当前用户无权查看某些索引列时返回 NULL，只用于错误消息。

## 关键取舍


- **源码事实：**框架把键缓冲区、snapshot、heap/table-AM 状态和 AM 私有 `opaque` 分层存放，并通过 `rd_indam` 回调分派；**架构推论：**这避免每个 AM 重复实现公共生命周期代码，但将扫描算法差异留在 AM 内。若通用层自行实现页遍历，就必须理解各 AM 不同的页格式和搜索语义，反而会耦合索引实现。
- **源码事实：**索引关系引用贯穿扫描，结束扫描时才递减；relation lock 则由调用者的锁模式及事务生命周期管理。**架构推论：**分别管理 relcache entry 与锁可让描述符使用期间元数据保持有效，同时允许调用方按上层锁协议决定锁何时释放；若把锁和引用强制绑定，便无法表达锁跨越 `index_close` 延续至事务末的路径。
- **源码事实：**`BuildIndexValueDescription` 在 RLS 开启或无权查看所有索引键列时返回 NULL；**架构推论：**错误诊断选择省略键值而非返回部分信息，避免错误消息泄漏敏感列值，代价是授权不足时诊断内容不完整。

- **接口以函数指针表暴露**：多 AM 可以在同一套上层下工作；代价是每个 AM 要实现完整的生命周期与错误语义。
- **一个描述符同时装两端状态**：两端协作不需要额外对象；代价是字段很多，所有权与初始化时机要靠约定（注释）说明。
- **锁与 relcache 引用分别管理**：锁可按调用方需要延后释放；代价是资源生命周期不完全绑定，需要调用者理解两者的区别。
- **键的个数在重扫时固定**：AM 内部可以假设 `numberOfKeys` 不变；代价是调用者不能缩小键集。
- **错误消息里对键值做权限检查**：不泄漏数据；代价是有些诊断信息在受限情形下缺失。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/index/indexam.c` | `index_open` | 打开关系并验证其为索引关系。 |
| `src/backend/access/index/indexam.c` | `index_beginscan` | 校验 snapshot 后启动公共扫描初始化与 AM 回调。 |
| `src/backend/access/index/genam.c` | `RelationGetIndexScan` | 分配并初始化通用扫描描述符及键工作区。 |
| `src/backend/access/index/genam.c` | `BuildIndexValueDescription` | 生成受 RLS 和列 ACL 约束的索引键诊断字符串。 |

- `src/backend/access/index/indexam.c`：`index_open`、`index_close`、`index_beginscan`、`index_beginscan_internal`、`index_rescan`、`index_endscan` 等。
- `src/backend/access/index/genam.c`：`RelationGetIndexScan`、`IndexScanEnd`、`BuildIndexValueDescription`。
- `src/include/access/genam.h`：`IndexAmRoutine` 与索引接口函数的声明。
- `src/include/access/relscan.h`：`IndexScanDescData` 的完整字段。

- `src/backend/access/index/indexam.c`：`index_open`、`index_close`、`index_beginscan`、`index_beginscan_internal`、`index_rescan`、`index_endscan`、`index_beginscan_parallel`、`index_getbitmap`。
- `src/backend/access/index/genam.c`：`RelationGetIndexScan`、`IndexScanEnd`、`BuildIndexValueDescription`。
- `src/include/access/genam.h`：`IndexAmRoutine` 与索引接口声明。
- `src/include/access/relscan.h`：`IndexScanDescData` 完整定义。

## 参考


- [PostgreSQL 文档：索引扫描类型](https://www.postgresql.org/docs/current/index-scanning.html) —— 说明索引扫描、bitmap 扫描及 heap 访问之间的边界。
- [PostgreSQL 官方源码：IndexAM 公共入口](https://github.com/postgres/postgres/blob/master/src/backend/access/index/indexam.c) —— 对照 AM 回调分派和扫描资源生命周期。

- [PostgreSQL 官方文档：索引访问方法接口（源码注释）](https://www.postgresql.org/docs/current/indexam.html)
- [PostgreSQL 源码：indexam.c](https://github.com/postgres/postgres/blob/master/src/backend/access/index/indexam.c)
- [PostgreSQL 源码：genam.c](https://github.com/postgres/postgres/blob/master/src/backend/access/index/genam.c)
- [PostgreSQL 源码：genam.h](https://github.com/postgres/postgres/blob/master/src/include/access/genam.h)

## 与主核 / AI 的关系


暂无直接对应。可借鉴其“稳定公共扫描描述符 + 可插拔 AM 回调”的边界，不应把具体索引算法混入公共生命周期管理。

这与堆表的 TableAM 是同一套思路的第二个例子：把一类对象的全部能力定义成函数指针表，上层只调用统一的包装入口。把它和 TableAM 对比可以看到这种设计的通用后果 —— 公共参数搬进一个共享描述符，私有状态用不透明指针，生命周期由框架按固定次序驱动，而各实现只负责自己那一侧的算法与数据。

