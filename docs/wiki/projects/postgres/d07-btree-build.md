---
project: postgres
feature: btree-build
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/nbtree/nbtsort.c
    symbols: [btbuild, _bt_parallel_build_main]
---

# B-tree 构建

<figure class="wiki-viz" data-viz="postgres-d07-btree-build" data-kind="flow-chart" data-title="B 树批量构建：先排序，再自底向上生成各层页"></figure>

## 一句话职责


B-tree 构建把 heap 中的索引键收集、排序并批量形成有序叶页，再逐层建立内部搜索结构。

`btbuild` 是 B 树的批量构建入口：它用 tuplesort（唯一索引时用两个，死元组分流）对全部索引元组排序，再由 `_bt_leafbuild` 按顺序写出叶页、用 `_bt_buildadd` 逐层向上生成内部页直到根，最后 `_bt_uppershutdown` 收尾并更新元数据页；`_bt_parallel_build_main` 与 `_bt_begin_parallel` 把堆扫描与排序分给并行 worker。

## 先讲个场景


当要建一个新索引时（`CREATE INDEX`、`REINDEX`，或建表之后一次性装载大量数据），我们手里已经有整张表的所有行，需要的只是把它们变成有序的 B 树。如果逐条走普通的插入路径（上一节讲的 `btinsert`），每一条都要从根开始找它在哪一页、可能触发一次分裂、随机地读和写页。当要插入的是一百万行时，这样的随机访问代价太高了。
更合适的做法是批量构建（bulk build）：先把所有索引值收集起来，交给排序器排好序，然后按排序好的顺序把它们一页一页地填满 —— 这样每一页都是顺序写出的，而且因为已经有序，新的一项天然落在当前页的末尾，不需要在页里找位置。当一页填满时，这一页的「首个键」就成为上一层的一个分隔项（downlink），上层也按同样的方式顺序地填满。如此一层层直到根。整棵树就这样从叶子向上建起来，没有一次分裂，也没有一次随机查找。
这条路径有几个与普通插入很不一样的地方：唯一性检查要靠有序性（相同的键一定相邻）来做；有些行在堆里已经是死的，它们不参与唯一性检查，因此被单独放进第二个排序池；并行构建时，堆表的扫描与排序可以由多个工作进程分担，但写页仍由 leader 完成。这一页讲批量构建的这套流程：状态结构、两个 spool、排序与分池、叶页的写入与去重、唯一性检查、向上建层、以及并行构建的分工。

## 数据结构长什么样


### `BTBuildState`

`isunique`（是不是唯一索引）；`nulls_not_distinct`（唯一索引的 NULLS NOT DISTINCT 选项：NULL 与 NULL 被认为相等）；`havedead`（是否有死元组进了第二个池）；`heap` 与 `index` 两个关系；`spool`（主 tuplesort）与 `spool2`（仅唯一索引需要，装死元组）；`indtuples`（索引元组计数，`double`）；`btleader`（仅并行构建时，由 leader 持有）。注释说明只有 leader 拥有 `BTBuildState`；每个 worker 有自己的 `spool` 与 `spool2`，但没有这个结构。两个 spool 的用意是：唯一索引的检查不能把死行当作冲突，所以收集时就把死元组分流出来，它们仍要写进索引，只是不参与唯一性判断。`BTSpool` 本身是 tuplesort 状态加索引关系、tupdesc、唯一性标记等的封装。

### `BTPageState` 与 `BTWriteState`

`BTPageState` 是「某一层正在填写的页」的状态：`btps_buf`（一个 `BulkWriteBuffer`，在内存里拼装页的字节）、`btps_blkno`（这页将放到哪个块号）、`btps_lowkey`（这一页的下界 pivot，会作为上一层的分隔项）、`btps_lastoff` 与 `btps_lastextra`（上一项在页里的偏移以及它为 posting list 额外占的空间，用于去重时合并）、`btps_level`（层级，0 是叶）、`btps_full`（剩余空间少于这个数就当作「满了」，开始新页）、`btps_next`（指向上一层的页状态，即父层）。`BTWriteState` 是整次写入的总状态：索引关系、批量写入器、页数计数、WAL 相关字段等。构建期间页是按块号顺序写的（从 1 开始），使用的是 `smgr` 的批量写接口（`BulkWriteState` / `BulkWriteBuffer`），因此不需要经过共享缓冲池。

### 并行构建的共享结构

并行为构建准备了一个共享内存段（用 `shm_toc` 组织的目录）：里面有共享的 `BTBuildState` 副本（含唯一性标记等）、tuplesort 的共享配置（各 worker 的排序空间按配置分配）、扫描进度与参与计数、以及供 worker 读取的索引/堆关系信息。worker 的入口是 `_bt_parallel_build_main(seg, toc)`；leader 与 worker 之间通过共享的进度与屏障式计数同步。

### `BTLeader`：并行构建时 leader 的句柄

`BTLeader` 里的东西是 leader 用来驱动 worker 的：一个 `dsm_segment *`（动态共享内存段，所有参与者映射同一块内存）、一个 `shm_toc *`（共享段里的目录，按标识找到各部分）、`nparticipants`（参加者数量）与 `nworkers_launched`、`btprops`（tuplesort 的共享配置，包含参与数）、`parallelist` 等。worker 拿到的就是自己的 `dsm_segment *` 与 `shm_toc *`，凭它们找到共享的 `BTBuildState`、tuplesort 配置与同步变量。共享段里还有若干进程间同步用的计数器（例如已经完成扫描的 worker 数、需要等待的屏障）。

### 排序项在 tuplesort 里的样子

tuplesort 对一批元组排序，需要知道怎么比较它们。构建为 B 树实例化排序时提供的比较函数就是索引的排序比较（按索引列与排序方向比较两个索引元组，等价字符 `_bt_compare` 在扫描与插入时用的那套），以及 tuple 的大小、写出/读回的序列化方法（供外部排序）。排序项是 `IndexTuple`，其中已经带上了堆行的 TID —— 在版本 4 的 heapkeyspace 索引里，TID 也参与比较（同键时按 TID 排），这是「相同键的项在树里顺序确定」的前提，也是唯一性检查能靠相邻项判定、去重能把相同键合并成 posting list 的前提。

### 页在内存中的拼装

`BulkWriteBuffer` 是一块代表页的内存。`_bt_buildadd` 每加入一项就用页面函数（`PageAddItem` 的变体或直接写）更新这块内存里的页头、行指针与数据；一页定下来后把它交给 `BulkWriteState`，写下去并继续用下一条给出的块号。`btps_full` 是在此之前算好的「剩余空间阈值」（由 `BTGetTargetPageFreeSpace` 与项目尺寸决定），它把「还剩几十字节也放不下一个项目」这类情形提前屏蔽。

## 机制是什么



`btbuild` 是 AM 的构建入口，扫描 heap 计算索引表达式/属性值，形成待排序的索引 tuple；排序结果随后顺序写入叶页，并由上层构建过程补齐父级层次。唯一索引还需处理重复键校验，NULLS NOT DISTINCT 配置会改变重复判定语义。

这条 bulk build 路径不同于逐项 `btinsert`：它不通过常规插入路径为每个 tuple 单独搜索树和逐次分裂。并行构建把 heap 扫描与排序分配给 leader/workers，再由 leader 负责汇总排序结果及完成索引页输出；是否并行由索引能力与构建环境条件决定，不能把并行 callback 存在等同于每次构建都并行。

批量构建与逐个插入的区别在于「是否知道全部数据」。插入只知道自己这一项，所以要从根找位置、必要时分裂；构建知道全部数据，排序一次就知道每一项的最终位置 —— 于是可以顺序写页，而且页的结构（兄弟链接、high key）可以在写完一页时就确定，不需要事后修改。这等于把「随机访问 + 分裂」的代价换成了「一次全量排序」的代价。代价的另一面是：排序需要内存或临时文件，而且构建期间整个索引不能被别人使用（并发构建除外，它用了另一套更复杂的路径）。

批量构建与逐个插入的区别在于「是否知道全部数据」。插入只知道自己这一项，所以要从根找位置、必要时分裂；构建知道全部数据，排序一次就知道每一项的最终位置 —— 于是可以顺序写页，而且页的结构（兄弟链接、high key）可以在写完一页时就确定，不需要事后修改。这等于把「随机访问 + 分裂」的代价换成了「一次全量排序」的代价。代价的另一面是：排序需要内存或临时文件，而且构建期间整个索引不能被别人使用（并发构建除外，它用了另一套更复杂的路径）。

从复用的角度看，构建没有另写一套元组编码与页格式：它调用的是与插入相同的 `index_form_tuple`，页的布局、opaque 字段、high key 的约定也完全一样。不同的是「谁来决定页里放什么、什么时候结束一页」—— 插入是逐项找位置，构建是顺序追加并在页满时切走。这样建出来的索引与一条条插入建出来的索引，在物理上无法区分，后续的扫描、分裂、vacuum 也不需要为它准备特例。

## 怎么实现的


1. `btbuild` 初始化 `BTBuildState`，记录唯一性策略、heap/index 关系、排序 spool、tuple 计数和并行 leader 状态，并确认目标索引尚无已写入页。
2. 根据 `IndexInfo` 和并行可用性选择普通或并行构建路径；heap 扫描回调计算索引属性/表达式，创建带 heap TID 的 IndexTuple 并送入 tuplesort spool。唯一索引可能使用第二个 spool 暂存重复检查所需数据。
3. 普通构建将 spool 排序；内存不足时 tuplesort 按其外部排序策略落盘。并行路径由 `_bt_parallel_build_main` 在 worker 中打开共享关系资源，读取共享状态和 tuplesort 配置，参与 heap 扫描与排序。
4. leader 等待 worker 完成并合并并行排序产物，然后按键顺序消费 tuple。排序避免逐项随机定位树页，使构建过程可批量填充连续叶页。
5. 输出叶层时按页容量与 B-tree 填充规则选择页面边界，生成必要的 high key、sibling links 和页统计；重复键可形成 posting list 表示，唯一性约束在有序流中检查。
6. 完成叶层后构建父层 downlink，直至根页与 metapage 根信息确定；写入相关页面的 WAL，并更新 `IndexBuildResult` 中 heap tuple 与有效索引 tuple 统计。worker 失败或构建异常由并行/事务错误路径中止，不留下可用索引状态。

再补充两个细节。一是「为什么构建时用批量写而不是共享缓冲」。构建期间这个索引没有别人访问（新索引还没有被记录到目录的可用状态，或者是并发构建中尚不可见），所以页可以直接按块号顺序写到文件，不必走共享缓冲池的查找、锁与驱逐。批量写接口（`smgr` 的 `BulkWriteState`）允许把页在内存里拼好后交给它，它负责按顺序写出并做必要的 WAL（若需要）。二是「向上一层加项」的过程是递归的：`_bt_buildadd` 写满一页时，把其首项加入父层的当前页；若父层也因此满，同样递归。所以树的每一层都不需要预先分配页数，而是随着下层页的数量自然生成。

还有一点是并发构建（`CREATE INDEX CONCURRENTLY`）与普通的区别：并发构建期间索引可能被其他事务看到（处于「未就绪」状态，但它们可能插入新项），所以它必须用更复杂的机制（两个阶段扫描、把构建期间的新索引项也纳入）—— 那是另一套流程，本页只讲构成本身。

## 一次操作里数据怎么变


### 入口：btbuild

`btbuild(heap, index, indexInfo)`：确认索引还没有被写入过页（它是一个空文件加上元数据页）；初始化 `BTBuildState`：记下 `isunique`（`indexInfo->ii_Unique`）、`nulls_not_distinct`，从 `indexInfo` 取关系与唯一性设置，把 spool 与 spool2 置空，计数清零。然后根据条件选择路径：是否可并行（`indexInfo->ii_ParallelWorkers > 0`、heap 允许并行构建、有足够的启动条件）、还要考虑这是普通构建还是并发（`CONCURRENTLY`）构建。然后（可能先启动并行）调 `_bt_spools_heapscan` 扫描堆表收集元组。完成后对 spool（与 spool2）排序，调 `_bt_leafbuild` 开始写页阶段，最后收尾。

### 扫描与收集

`_bt_spools_heapscan(heap, index, buildstate, ...)`：创建主 `BTSpool`（tuplesort 的堆排序器，以索引的 tupdesc 与排序比较函数初始化），如果唯一索引再创建 `spool2`。通过 heap 的 `index_build_range_scan` 回调扫表：每次被要求给出索引列的值时，`btbuild` 提供的回调（`btbuildCallback` 之类）把堆行的列值（可能是表达式的结果，索引定义里有 `indexInfo->ii_Expressions`）算出来，调 `index_form_tuple` 拼成索引元组，把堆行的 TID 设为 `t_tid`。若唯一索引：该行若是死元组（`indexInfo->ii_Concurrent` 等条件下，由堆表判断其是否 live）则送进 `spool2`，否则送进 `spool`。每一个送进 tuplesort 的元组都被计数。并行时这些工作分散在 worker 中，各自填自己的 spool。

### 排序与叶层写入

`_bt_leafbuild(spool, spool2)`：先 `tuplesort_performsort` 排两个池（内存不足则自动落盘外排）。然后用一个 `BTWriteState` 与一个叶层的 `BTPageState`（`btps_level = 0`，新页）开始消费排序流。每取一个元组就调用 `_bt_buildadd(wstate, state, itup)`：

- 如果当前页剩余空间够放这个元组（考虑它可能作为 posting list 的一部分），就把它追加进页里（`_bt_sortaddtup`）。
- 不够时：如果这是最右的叶页，按填充因子规则留出余量（页面不会填得死死的）；然后结束这一页：用下一页的第一个元组（预读 peek，`tuplesort_peek` 之类）作为这一页的 high key（最右页例外），把这一页交给批量写入，并创建下一页。
- 页结束时，把这一页的**首项**（lowkey）作为一个 downlink 递归地加到上一层的当前页（`state->btps_next`）；如果上一层页也满了，就同样结束它并继续递归向上 —— 这就是树从下往上长起来的过程。
- 去重：若相邻项的键相等且长度条件允许，可以把它们合并成一个 posting tuple（`_bt_sort_dedup_*` 系列在构建时也用同一套判断；构建时不需要额外的页锁）。若从 spool2 里来的是死元组，无论是否与前面的项相等，都正常插入（它们不参与唯一性检查）。
- 唯一性：唯一索引时，活元组流中两个相邻的元组若键相等（比较函数返回 0，并考虑 NULLS NOT DISTINCT 与否），就报重复键错误（错误消息里包含重复的键值，可能通过 `BuildIndexValueDescription` 构造）。由于流是排好序的，同键的项必然相邻，所以只需比较相邻者即可。

写完 `spool` 的活元组后，若存在 `spool2`（唯一索引），继续把其中的死元组写进叶页（绕过去重与唯一检查的相应部分，正常插入）。

### 向上与收尾

每一层的页状态通过 `btps_next` 串起来（叶 → 内部 → … → 根）。写完最后一个叶页后，叶层状态结束，它的 lowkey 会进入上一层；上一层也可能因满而结束、继续向它的上一层……最后剩下的是最高的那一页，它就是根（`_bt_uppershutdown` 在内层处理着这最后的收尾）。写根的页之后，把元数据页（第 0 块）的 `btm_root`、`btm_level`、`btm_fastroot`、`btm_fastlevel` 等更新为新树的信息，并更新 `btm_allequalimage` 等标志。然后结束批量写入、释放 spool。结果通过 `IndexBuildResult` 返回：堆的估计行数、真正进入索引的元组数（heap 元组数与索引元组数分别计），供 `pg_class` 的统计与后续估算。

### 并行构建

`_bt_begin_parallel(buildstate, isconcurrent, request)`：计算共享内存大小并申请，建立 `shm_toc`，把共享的构建状态（副本）、tuplesort 的配置、扫描进度、同步变量填进去；通过 `LaunchParallelWorkers` 启动 worker；设置 `buildstate->btleader` 为 leader 自己的状态。worker 入口 `_bt_parallel_build_main` 打开关系、找到共享的做状态与 spool 配置，执行同样的堆扫描与排序；它们完成后由 leader 在 `_bt_parallel_heapscan` 中等待，并把每个 worker 的 spool 作为额外的输入合并（`tuplesort_accum` 或按 tuplesort 的共享合并方式）。随后的写页阶段仍然只有 leader 做。若条件不满足（表太小、没分配到 worker 等），就回退到串行路径 —— 并行回调的存在并不代表每次构建都会并行。

## 边界与常见误解


- 以为批量构建还要为每个元组从根找位置：不用。先排序，再把有序流顺序填进叶页。
- 以为批量构建可以跳过唯一性检查：不可以。排序后同键相邻，必须在写页前/写入时检查，并按是否 NULLS NOT DISTINCT 判断相等。
- 以为唯一索引构建只用一个排序池：要两个。死元组单独放第二个池，它们要写进索引但不参与唯一性检查。
- 以为死元组不进索引：会进。它们也需要留在索引里供 VACUUM 清理，只是不会与唯一性冲突。
- 以为建索引是逐项插入的另一种实现：它复用元组的构造与页的格式，但不走 `_bt_doinsert` 的搜索与分裂路径。
- 以为树的层是递归建好的：是「写页时顺势向上」：一页写完，其首项作为 downlink 加到上一层；上一层满也照此办理。
- 以为并行构建时各 worker 各自写页：不，只有 leader 写页；worker 扫描堆并排序，结果合并给 leader。
- 以为有并行回调就一定并行：不一定；表大小、配置（`max_parallel_maintenance_workers` 等）与能否分派到 worker 都影响。
- 以为页的填充方式与普通插入完全相同：构建时每个非最右页可以填得较满（除保留的余量），最右页按填充因子留空，这与逐项插入不同。
- 以为唯一冲突会把索引留在半成品状态：出错时整个构建失败并清理，不会留下可用的不完整索引。
- 以为 `indtuples` 就是堆表行数：它是进入索引的元组数（可能因去重、死行不同而与堆行数不同）。

## 关键取舍


- **源码事实：**bulk build 先排序再写页，排序由 tuplesort 承担；其内存不足可使用外部排序。**架构推论：**以排序工作空间和可能的临时 I/O，换取顺序页输出与较少随机树搜索；逐项插入免去全量排序，但每条记录都需定位并可能触发 split，通常会放大随机访问。
- **源码事实：**`_bt_parallel_build_main` 让 worker 执行共享构建任务，leader 协调并消费排序数据；并行能力由 AM callback 与构建条件共同决定。**架构推论：**并行化 heap 扫描/排序可缩短大索引构建时间，但需共享状态、worker 启动/同步与合并开销；小表上这些固定成本可能超过收益。
- **源码事实：**排序构建仍必须执行唯一性检查，并按 NULLS NOT DISTINCT 与索引定义区分重复键行为。**架构推论：**排序只改变输入顺序与页填充效率，不削弱约束语义；若为了快速 bulk load 跳过检查，将允许与普通插入语义不一致的索引内容。

- **先排序再顺序写**：避免随机定位与分裂；代价是一次全量排序（可能外排到磁盘）。
- **两个排序池（唯一索引）**：区分死元组与活元组；代价是多一份排序与合并的工作。
- **用批量写入器而不是共享缓冲**：顺序写、不经过缓冲池的锁与驱逐；代价是这套路径不能与正常并发访问共存。
- **构建时即定页边界与 high key**：页一次写出，不必回改；代价是页的填充策略要与插入路径的假设协调（如填充因子）。
- **并行只分扫描与排序**：写页仍单线程（leader），避免写页的同步；代价是写页成为并行的上限。
- **去重在构建时进行**：省空间；代价是逻辑更复杂（合并、posting list）。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/nbtree/nbtsort.c` | `btbuild` | 配置扫描、spool、排序及最终层级构建。 |
| `src/backend/access/nbtree/nbtsort.c` | `_bt_parallel_build_main` | 初始化并执行 worker 侧共享并行构建任务。 |

- `src/backend/access/nbtree/nbtsort.c`：`btbuild`、`_bt_spools_heapscan`、`_bt_leafbuild`、`_bt_buildadd`、`_bt_uppershutdown`、`_bt_begin_parallel`、`_bt_parallel_heapscan`、`_bt_parallel_build_main`。
- `src/backend/utils/sort/tuplesort.c`：排序器的实现（构建的排序是它的使用者）。
- `src/backend/storage/smgr/bulk_write.c`：批量写接口。
- `src/include/access/nbtree.h`：`BTMetaPageData` 等结构。

## 参考


- [PostgreSQL 文档：并行索引构建](https://www.postgresql.org/docs/current/parallel-plans.html) —— 说明并行规划与索引创建的并行处理语境。
- [PostgreSQL 官方源码：B-tree 排序构建](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsort.c) —— 对照 spool、排序和并行 worker 构建过程。

- [PostgreSQL 源码：nbtsort.c](https://github.com/postgres/postgres/blob/master/src/backend/access/nbtree/nbtsort.c)
- [PostgreSQL 官方文档：CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html)
- [PostgreSQL 官方文档：并行创建索引](https://www.postgresql.org/docs/current/parallel-index-build.html)
- [PostgreSQL 源码：tuplesort.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/tuplesort.c)

## 与主核 / AI 的关系


暂无直接对应。可借鉴“先排序、后顺序落页”的 bulk-load 方案；主核是否并行构建需由其线程/事务、临时排序和 WAL 协议分别验证。

批量构建是「当数据全部已知时，用一个全局有序化代替逐项定位」的例子。它对任何构建索引结构或类似有序结构的场景都适用：如果有办法一次性得到排序好的输入（或者能在构建期分摊排序成本），就不必在插入路径上付出随机访问的代价。它也提醒了代价在哪里：排序需要的空间/时间、以及不能在构建期间接受并发访问（除非专门设计复杂的并发构建流程）。

