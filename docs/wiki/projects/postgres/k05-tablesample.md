---
project: postgres
feature: tablesample
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/tablesample/tablesample.c
    symbols: [GetTsmRoutine]
  - path: src/backend/access/tablesample/system.c
    symbols: [tsm_system_handler, system_nextsampleblock]
  - path: src/backend/access/tablesample/bernoulli.c
    symbols: [tsm_bernoulli_handler, bernoulli_nextsampletuple]
---

# TABLESAMPLE 抽样

<figure class="wiki-viz" data-viz="postgres-k05-tablesample" data-kind="flow-chart" data-title="TABLESAMPLE 抽样"></figure>

## 一句话职责


TABLESAMPLE 通过可插拔的抽样方法决定访问哪些数据页与哪些元组，并把抽样比例换算成规划期的代价估算。

讲 TABLESAMPLE 的实现：TsmRoutine 方法接口与 GetTsmRoutine、system（整页哈希）与 bernoulli（逐元组哈希）两种内建方法、规划估算、SampleScan 节点的执行协议、可见性与可重复性边界。

## 先讲个场景

有时不想查一整张表，只想要一个「大概能代表它」的随机样本 —— 做数据探查、看分布、或者测试。SQL 里的写法是 `SELECT * FROM t TABLESAMPLE BERNOULLI (10)`，意思是「从 `t` 里按伯努利方法抽 10%」。`BERNOULLI` 与 `SYSTEM` 是 PostgreSQL 内置的两种抽样方法，语法上也允许用扩展定义自己的方法。

这个特性的实现很特别：它把「抽样」抽象成一个**方法接口**（`TsmRoutine`），方法只回答两个问题 —— 「下一个要访问的页号是什么」「这一页里下一个要取的行（offset）是什么」。至于那行是不是可见（MVCC 快照）、是不是已经被 HOT 更新到了别处，方法**不管**，交给 `SampleScan` 节点用正常的表访问方法去读、去判断可见性 —— 不可见的就跳过。这样方法不必理解 MVCC，也不会因为「自己挑元组」而与 HOT 链、快照语义冲突。

两种内建方法的差别就发生在「谁来做哈希判定」：`SYSTEM` 对**块号**做哈希，一个块要么整块入选、要么整块不入选；`BERNOULLI` 对 **(块号, 行偏移, seed)** 做哈希，每个元组独立决定。前者 I/O 顺序更好（只读选中的块），但同一块里的行全部同进同出，统计方差大；后者要访问每个块但样本更均匀。

## 数据结构长什么样



### `TsmRoutine`：抽样方法的描述符

`TsmRoutine` 是一个节点（`makeNode(TsmRoutine)`），由每个抽样方法的 handler 函数填充并返回。字段包括：`parameterTypes`（一个 `List`，列方法的参数类型 OID —— `system`/`bernoulli` 各是一个 `float8`）、`repeatable_across_queries`/`repeatable_across_scans`（两个布尔，声明可重复性）、以及一组回调：`SampleScanGetSampleSize`（规划阶段估算 `pages`/`tuples`）、`InitSampleScan`（分配执行状态）、`BeginSampleScan`（校验参数、按 seed 初始化）、`NextSampleBlock`、`NextSampleTuple`、`EndSampleScan`（可选）、`Explain` 相关（若提供，用于 EXPLAIN 里显示参数）。`GetTsmRoutine(handlerOid)` 负责调用 handler 并校验返回的确实是一个 `TsmRoutine` 节点。

### 两个状态结构：`SystemSamplerData` 与 `BernoulliSamplerData`

`InitSampleScan` 里用 `palloc0` 分配方法的私有状态，放在 `ScanState` 的 `samplescan` 字段（或 `SampleScanState.routine` 指向的上下文）里。`SystemSamplerData` 有：`cutoff`（哈希阈值，由百分比换算：`(uint32)(percentage * PG_UINT32_MAX / 100)` 之类）、`seed`、`nextblock`（下一个要检查的块号，初值 0）、`blockno` 等。`BernoulliSamplerData` 有 `cutoff`、`seed`、`lt`（当前页内的「元组位置」计数）等。`SampleScanState` 本身保存方法、参数（`args`）、`repeatable` 带来的 seed、以及 `NextSampleBlock`/`NextSampleTuple` 的函数指针。

### 抽样在计划里如何出现

`TABLESAMPLE` 子句挂在一个表的 `RangeTblEntry` 上（`rte->tablesample`，类型是 `RangeTblSample`：`tsmhandler`（方法 OID）、`args`（参数表达式列表）、`repeatable`（seed 表达式或 NULL））。经过规划器后，如果一个 RTE 的 `tablesample` 非空，生成的扫描计划节点就是 `SampleScan`（而不是 `SeqScan`）—— 它的 `plan` 子树里带着这个 `TableSampleClause`（含 handler OID 与 args）。没有 TABLESAMPLE 的表仍是普通的扫描节点。

### `SampleScan` 节点与 `SampleScanState`

计划节点 `SampleScan` 的 `scan` 部分（`Scan` 结构）描述要扫描的表（`scanrelid` 指向 rtable 里的哪一项），它比 `SeqScan` 多一个 `tablesample` 字段：指向 `TableSampleClause`。`TableSampleClause` 里有 `tsmid`（方法 handler 的 OID）、`tsmseqscan`/`tsmsample`（预留的两个 OID，用于把 SampleScan 节点重写为其它节点时的引用）、`args`（`List` 的 `Expr` 参数）。执行状态 `SampleScanState` 里有：`ss`（`ScanState` 基类：`ss_currentRelation`、`ss_ScanTupleSlot`、`ss_scanrelid` 等）、`tablesample`（指向计划里的 clause）、`args`（求值后的参数）、`routine`（`TsmRoutine *`）、`repeatable`（seed 值，`uint32`）、`offset`（当前块内进度）、`blockno`（当前块号）等，以及执行器为 table AM 准备的回调（`samplescan_begin` 之类）。

### `Scan` 基类与顺序扫描的关系

`SampleScan` 与 `SeqScan` 都是「扫描整表的变体」：它们通过 table AM 的 `table_scan_begin`/`table_scan_getnextslot` 接口读元组 —— 但 `SampleScan` **不用** `table_scan_getnextslot`（它是顺序迭代），而是按「块号 + offset」直接 `table_tuple_fetch_arbitrary` 或等价接口取单个元组（这取决于当前版本的表访问方法接口，旧版本是 `heap_fetch`）。执行器为此在 `SampleScanState` 里保存 table AM 的「按位置取元组」函数指针（如 `ReadStream`/`table_scan_bitmap_next_block` 方式的变体），每次拿到 `(blockno, offset)` 就调它取元组并做可见性判断（`vs` 有效才返回）。这也解释了为什么 `SYSTEM` 与 `BERNOULLI` 能共用同一个 `SampleScan` 节点：它们只是「位置迭代器」不同，取元组的路径完全一样。

### `RangeTblSample`：SQL 层的一个子句

在 `parsenodes.h` 里，`TABLESAMPLE` 子句表示为 `RangeTblSample`（原 `RangeTableSample`）：`relation`（被抽样的表，一个 `RangeVar` 或其它 FROM 项）、`method`（方法名，一个 `List` 的名字 —— 因为 SQL 允许写成 `schema.method` 这样的限定名）、`args`（参数表达式列表）、`repeatable`（seed 表达式，可为 NULL）、以及 `location`。语法分析时它被包在 `RangeSubselect`/`RangeVar` 之上；语义分析时 `transformFromClauseItem` 识别这种节点，把 `method` 解析成 handler 的 OID（通过 `LookupFuncName` 在 `pg_proc` 里找名为 method、返回类型为 `tsm_handler`（`tsm_handler` 是伪类型，在 `pg_type` 里有定义）的函数），并检查参数个数与 `TsmRoutine.parameterTypes` 是否匹配。若方法名找不到或参数个数不对，就在这一步报错。最终这些信息都落在 `RangeTblEntry` 的 `tablesample` 字段（一个 `TableSampleClause`：`tsmid`、`tsmseqscan`、`tsmsample`、`args`）。

## 机制是什么



`TABLESAMPLE method(参数) [REPEATABLE(seed)]` 在语法层绑定一个抽样方法 handler 函数；`GetTsmRoutine` 调用该 handler 得到 `TsmRoutine` 描述符，其中包含参数类型列表、可重复性标志，以及规划与执行阶段的回调：`SampleScanGetSampleSize`、`InitSampleScan`、`BeginSampleScan`、`NextSampleBlock`、`NextSampleTuple`、`EndSampleScan`。

抽样方法只决定"访问哪些页"和"页内取哪些 offset"，并不解释元组的 MVCC 可见性，也不做条件过滤；`SampleScan` 节点对返回的 offset 仍走正常的 table AM 读取与可见性判断，因此不可见或已被 HOT 更新的槽位会被跳过。该方法也不负责随机数发生器本身，可重复性由 seed 与哈希决定。

TABLESAMPLE 的机制是「**给扫描节点插一个抽样方法**」。语义分析把 `TABLESAMPLE method(args) [REPEATABLE(seed)]` 记录到 RTE 的 `tablesample` 字段（`RangeTblSample`：handler OID、参数表达式、seed 表达式）；规划器若看到它有 `tablesample`，就生成 `SampleScan` 计划节点并调方法的 `SampleScanGetSampleSize` 估算。执行时 `SampleScan` 按一个简单的协议调方法：`InitSampleScan`（分配状态）→ `BeginSampleScan`（校验参数、用 seed 算阈值）→ 循环 `NextSampleBlock`（下一个要读的页，`InvalidBlockNumber` 结束）与 `NextSampleTuple`（当前页内的下一个 offset）→ `EndSampleScan`。方法只给「物理位置」，元组的读取与可见性判断仍走正常的表访问方法。所以抽样方法既不需要、也不可能看到 MVCC 快照；它就是一个「按概率挑位置」的迭代器。

TABLESAMPLE 的设计把一件事拆成了三层：**语法与目录**（`TABLESAMPLE method(args)` 被解析成 `RangeTblSample`，方法名变成 handler 的 OID，挂在 RTE 上）、**规划**（`SampleScanGetSampleSize` 把比例换算成估算页数/元组数，用于代价与 `plan_rows`）、**执行**（`TsmRoutine` 的那组回调：`InitSampleScan` 分配状态、`BeginSampleScan` 校验参数并用 seed 算阈值、`NextSampleBlock`/`NextSampleTuple` 迭代出「下一个要读的物理位置」、`EndSampleScan` 清理）。这种分层让抽样方法与执行器之间只有一个很窄的接口：它返回的位置**不保证存在、不保证可见**（可以指向一个已删除的槽位），甚至可能指向页内某个不存在的 offset —— 执行器「试一下，取不到就跳过」。代价是方法本身无法过滤（它不知道快照），好处是它不需要知道 MVCC、不需要访问共享缓冲区，纯计算即可。

## 怎么实现的



1. 解析阶段把方法名解析为 handler OID；`GetTsmRoutine` 以 `OidFunctionCall1` 调用 handler（传 NULL 参数），检查返回值非 NULL 且 `IsA(routine, TsmRoutine)`，否则报 handler 未返回有效结构。handler 用 `makeNode(TsmRoutine)` 初始化，未用字段保持 NULL。
2. 规划阶段执行 `SampleScanGetSampleSize`，把抽样比例参数与基表信息换算成估算页数与元组数。system 与 bernoulli 的换算逻辑相同：`estimate_expression_value` 求参数值，只接受 `[0,100]` 内的非 NaN 常量，非法或非常量时回退到源码中的默认比例 0.1。
3. 页数估算两法不同：system 按 `baserel->pages * samplefract` 估计会访问的页数；bernoulli 返回全部 `baserel->pages`，因为每个页都要被逐元组检查。元组数两者都按 `baserel->tuples * samplefract` 估算，均经 `clamp_row_est` 收紧。
4. `InitSampleScan` 为方法分配状态结构（`SystemSamplerData` / `BernoulliSamplerData`）；`BeginSampleScan` 校验百分比范围并据 seed 计算 cutoff 阈值写入状态，`nextblock` 或 `lt` 位置字段初始化为未开始。
5. system 方法的 `NextSampleBlock` 对块号与 seed 组成 2 个 `uint32` 输入做 `hash_bytes`，哈希小于 `cutoff` 的块被选中；找到后把游标推进到下一块，到关系末尾返回 `InvalidBlockNumber`。其 `NextSampleTuple` 则连续返回该块内所有 offset，直到块末。
6. bernoulli 方法把 `NextSampleBlock` 置 NULL（即访问全部页），由 `NextSampleTuple` 对 `(blockno, tupoffset, seed)` 组成 3 个 `uint32` 输入做哈希判定，逐 offset 决定是否抽样。因为逐元组独立判定，其抽样单元是元组而非整页。

实现要点：**handler 的协议**。每个抽样方法导出一个函数，签名为 `Datum handler(PG_FUNCTION_ARGS)`，`GetTsmRoutine` 用 `OidFunctionCall1(tsmhandler, 0)` 调它并检查返回的是一个 `TsmRoutine` 节点（`IsA(routine, TsmRoutine)`），否则报错。handler 里用 `makeNode(TsmRoutine)` 填字段、`palloc` 分配并返回。**阈值换算**：百分比先限制到 `[0,100]`，再换算成 `uint32` 的 cutoff（`(uint32)(percentage * PG_UINT32_MAX / 100)` 之类）；哈希结果（`hash_bytes` 的 uint32 输出）小于 cutoff 即选中。**哈希输入**：`system` 用两个 `uint32`（块号与 seed）；`bernoulli` 用三个（块号、页内 offset、seed）。`hash_bytes` 是以字节为输入的通用哈希，结果对大输入也有较好分布。**估算回退**：`estimate_expression_value` 求值参数，若得不出常量、或不在 `[0,100]`、或是 NaN，就返回默认 `0.1`（源码里的默认比例）而不是报错。**规划的页数估算**：`system` 返回 `baserel->pages * samplefract`（会读约这么多页），`bernoulli` 返回全部页（每页都要逐元组检查）；行数两者都是 `tuples * samplefract` 经 `clamp_row_est`。**REPEATABLE**：seed 表达式在 `BeginSampleScan` 里求值（必须可真值）；不写则取随机值，于是每次不同。**可重复性标志**：`repeatable_across_queries`/`repeatable_across_scans` 让用户/文档知道同一 seed 能否重现（前提是物理布局不变）。**`SampleScan` 端**：每次 `ExecSampleNext` 的循环状态包括「当前块的 offset 进度」；一个块读完后找下一个块。

实现补充：**`SYSTEM` 的哈希与游标**。`system_nextsampleblock` 用局部变量 `blockno`（初值 0）循环：每次取 `(blockno, seed)` 两个 `uint32` 做 `hash_bytes`，若 `< cutoff` 则把 `blockno`（当前值）返回并把状态里的 `nextblock` 推进到 `blockno + 1`；否则 `blockno++` 继续；到 `baserel` 的页数（或表大小）之外返回 `InvalidBlockNumber`。`system_nextsampletuple` 则是一个计数器 `offset`：每次返回当前 offset 并 `offset++`，直到块内元组数（`MaxHeapTuplesPerPage` 或实际上限）为止。**`BERNOULLI` 的游标**：`bernoulli_nextsampletuple` 用 `lt`（当前扫描到的 offset）与 `blockno` 和 `seed` 组成三个 `uint32` 做 `hash_bytes`，判定每个 offset 是否入选；`blockno` 由外层 `SampleScan` 逐步推进（`NextSampleBlock` 为 NULL 时，外层就 `blockno++` 访问每一页）。**参数校验**：`BeginSampleScan` 用 `DatumGetFloat8` 取百分比，检查 `0 <= pct && pct <= 100`，否则 `ereport(ERROR)`（「sample percentage must be between 0 and 100」）；`REPEATABLE` 的 seed 由外层求值后传入（一个 `uint64` 或 `uint32`）。**cost**：`cost_samplescan` 在 `costseqscan` 的基础上按估算页数/元组数缩放。

## 一次操作里数据怎么变


具体到「一次 `SYSTEM (10)` 的抽样，元组怎么被取出来」：

规划器先算 `SampleScanGetSampleSize`：参数 `10` 是常量，`samplefract = 0.1`；`baserel->pages` 是表的页数（例如 1000 页），`SampleScanGetSampleSize` 给的页数是 `1000 * 0.1 = 100`，行数是 `tuples * 0.1`。这些数字写进 `SampleScan->plan.plan_rows` 与 `plan_width`，供上层算子（如 `Sort`、`Aggregate`）估代价，也用于 EXPLAIN 的「rows=」。

执行时，`ExecInitSampleScan` 调 `InitSampleScan`（分配 `SystemSamplerData`），然后调 `BeginSampleScan`：它校验百分比（10 在 0~100 内），把 `cutoff` 设为 `10% * PG_UINT32_MAX`，`seed` 取 `REPEATABLE (42)` 的值（没有就取 `random()`），`nextblock = 0`。随后 `ExecSampleNext`（`nodeSamplescan.c` 的代码路径）反复调 `NextSampleBlock`：它对 `(blockno, seed)` 做 `hash_bytes`，若结果 `< cutoff` 就选中这个块并返回块号；否则块号加一继续。对选中的一个块，`NextSampleTuple` 依次返回该块内所有可能的 offset（0、1、2…到块内元组数-1），对每个 offset 用小 `table AM` 的 `heap_fetch` 按 `(block, offset)` 取元组：若那个槽位已被删除、被更新到别处、或不可见（快照看不到），就跳过；可见的返回给上层。当前块的所有 offset 试完，再 `NextSampleBlock` 找下一个选中的块；返回 `InvalidBlockNumber` 时结束。`EndSampleScan` 做清理。

于是最终返回的行数可以明显偏离 10% —— 它不仅取决于抽中多少页、页里有多少行，还取决于可见的（未删除、未更新、满足 WHERE 的）有多少。抽样方法在「是否选中这个块」上并不考虑这些。

### 换个参数：`REPEATABLE` 如何影响数据

同一个查询 `SELECT * FROM t TABLESAMPLE SYSTEM (10)` 每次执行抽到的页不同（seed 是随机的）。加上 `REPEATABLE (42)` 后，`BeginSampleScan` 里的 `seed` 固定为 42，于是对每个块号的 `hash_bytes((blockno, 42))` 结果不变 —— 只要表的块布局不变（没有 `VACUUM FULL`、没有页分裂/合并、没有新的写入扩展文件），同样的块会被选中，于是两次查询返回同样的元组（在快照可见性相同的前提下）。若期间有插入/删除，块内容变了，即使选中的块相同，返回的行也会变；若表被重写（`VACUUM FULL`、`CLUSTER`），块号对应的内容完全变了，样本就完全不同。这就是 `repeatable_across_queries` 这个标志的准确含义：**在同一物理布局下**，同一 seed 可重现。`REPEATABLE` 的表达式也允许是运行时值（例如 `REPEATABLE (random()*1000)`），那它就等价于每次不同。

### 查询里 `WHERE` 与抽样的先后

`SELECT * FROM t TABLESAMPLE SYSTEM (10) WHERE x > 5`：执行时先按 `SYSTEM` 抽块、取块内元组（跳过不可见的），再把可见元组交给 `WHERE x > 5` 过滤。所以如果 `x > 5` 只占表里 1% 的行，最终结果大约是「抽到的行里的 1%」—— 很小。反过来，`SELECT * FROM (SELECT * FROM t WHERE x > 5) s TABLESAMPLE SYSTEM (10)` 不合法（子查询上不能直接 TABLESAMPLE，除非用 `TABLESAMPLE` 作用在基表或把子查询包成表），而即使能做，那也会先过滤再抽样 —— 统计意义不同。这也说明抽样不是「过滤前的优化」，而是一个明确的 SQL 语义。

## 边界与常见误解

- **误解：`TABLESAMPLE` 保证返回恰好 10% 的行。** 不，它是概率抽样：`SYSTEM` 整块进/不进，行数波动很大；`BERNOULLI` 逐元组独立，行数也是随机的。
- **误解：抽样方法会跳过不可见元组。** 不。方法只返回页号与 offset；可见性由 `SampleScan` 走正常的 table AM 读取来判断（已删除、已 HOT 更新、快照看不到的都会被跳过）。
- **误解：`TABLESAMPLE` 与 `WHERE` 可以互换顺序。** 不：先抽样、再 `WHERE` 过滤。所以「抽 10% 后再过滤」与「过滤后再抽 10%」的分布不同。
- **误解：同一 `seed` 永远得到同样的行。** 只有表的物理布局没变（块号、页内 offset 不变）时成立；`VACUUM FULL`、页分裂/合并、并行写都会改变它。
- **误解：`TABLESAMPLE` 能替代 `ANALYZE` 的统计收集。** 不。它只是一种取样手段；优化器用的统计来自 `pg_statistic` 等机制，不经过 `TABLESAMPLE`。
- **误解：规划阶段的估算就是实际返回的行数。** 估算只用于代价与 EXPLAIN，而且参数非常量/越界时还会回退到默认 0.1，而不是报错。
- **边界**：本页讲 `TABLESAMPLE` 的方法接口与两种内建方法（选页/选 offset 的哈希与阈值、估算、可重复性）。随机数发生器的实现、扩展自定义方法、以及执行器其余算子不在本页。

## 关键取舍


- **源码事实：**system 方法对块号哈希决定整块是否入选，块内元组全部返回；bernoulli 不改页选择、逐元组哈希。**架构推论：**system 以整页为单位抽样，I/O 顺序性更好且每页只需一次判定，但同块元组相关性会使统计方差偏大；bernoulli 抽样单元更细、统计更均匀，代价是要访问全部页并逐元组哈希。
- **源码事实：**两法的规划估算在参数非常量、越界或 NaN 时统一回退到源码默认比例，而不是报错。**架构推论：**规划阶段不因参数不确定而失败，保留可执行的保守估算；若在规划期直接报错，`REPEATABLE` 之类的表达式参数就无法在运行时才定值。
- **源码事实：**`NextSampleBlock` / `NextSampleTuple` 只返回页号与 offset，注释明确"不保证元组可见甚至存在，由 SampleScan 处理"。**架构推论：**把抽样与可见性彻底解耦，使方法实现不必理解 MVCC；若抽样方法试图自行跳过不可见元组，就要重复实现快照判断并可能与 HOT 链语义冲突。

- **源码事实：`system` 对块号哈希决定整块是否入选，块内元组全部返回；`bernoulli` 不改页选择、逐元组哈希。** 架构推论：`system` 以整页为单位抽样，I/O 顺序性更好且每页只需一次判定，但同块元组相关性会使统计方差偏大；`bernoulli` 抽样单元更细、统计更均匀，代价是要访问全部页并逐元组哈希。
- **源码事实：两法的规划估算在参数非常量、越界或 NaN 时统一回退到源码默认比例，而不是报错。** 架构推论：规划阶段不因参数不确定而失败，保留可执行的估算；若在规划期直接报错，`REPEATABLE` 之类的表达式参数就无法在运行时才定值。
- **源码事实：`NextSampleBlock` / `NextSampleTuple` 只返回页号与 offset，注释明确「不保证元组可见甚至存在，由 SampleScan 处理」。** 架构推论：把抽样与可见性彻底解耦，使方法实现不必理解 MVCC；若抽样方法试图自行跳过不可见元组，就要重复实现快照判断并可能与 HOT 链语义冲突。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/tablesample/tablesample.c` | `GetTsmRoutine` | 调用方法 handler 并校验其返回 TsmRoutine 结构。 |
| `src/backend/access/tablesample/system.c` | `tsm_system_handler` | 装配 system 方法参数类型、可重复性与各阶段回调。 |
| `src/backend/access/tablesample/system.c` | `system_nextsampleblock` | 按块号与 seed 哈希选取整块并推进块游标。 |
| `src/backend/access/tablesample/bernoulli.c` | `tsm_bernoulli_handler` | 装配 bernoulli 回调，并将 NextSampleBlock 留空以访问全部页。 |
| `src/backend/access/tablesample/bernoulli.c` | `bernoulli_nextsampletuple` | 逐 offset 哈希判定是否抽样该元组。 |

- `src/backend/access/tablesample/tablesample.c`：`GetTsmRoutine`、`tzm` 相关公共函数（如 `tablesample_get_sample_size` 之类规划帮助）。
- `src/backend/access/tablesample/system.c`：`tsm_system_handler`、`system_sample_scan_get_sample_size`、`system_init_sample_scan`、`system_begin_sample_scan`、`system_nextsampleblock`、`system_nextsampletuple`、`system_end_sample_scan`。
- `src/backend/access/tablesample/bernoulli.c`：`tsm_bernoulli_handler`、`bernoulli_sample_scan_get_sample_size`、`bernoulli_nextsampletuple`、`bernoulli_begin_sample_scan` 等。
- `src/backend/executor/nodeSamplescan.c`：`ExecInitSampleScan`、`ExecSampleNext`、`ExecEndSampleScan`（SampleScan 的执行协议）。
- `src/backend/optimizer/path/`：`cost_samplescan` 等代价估算；`src/include/access/tsmapi.h`：`TsmRoutine` 定义；`src/include/nodes/parsenodes.h`：`RangeTblSample`。

## 参考

- [PostgreSQL 文档：TABLESAMPLE 子句](https://www.postgresql.org/docs/current/sql-select.html) —— 说明抽样方法与 REPEATABLE 的语法位置。
- [PostgreSQL 文档：SYSTEM_ROWS 抽样方法](https://www.postgresql.org/docs/current/tsm-system-rows.html) —— 说明以固定行数为抽样单元的方法，与本文按比例抽样的 system/bernoulli 形成对照。
- [PostgreSQL 官方源码：TSM 接口定义](https://github.com/postgres/postgres/blob/master/src/include/access/tsmapi.h) —— 对照 TsmRoutine 各回调的契约。

## 与主核 / AI 的关系


暂无直接对应。主核若提供抽样扫描，可借鉴"只决定页与 offset、可见性交回扫描节点"的边界；抽样方法注册与可重复性语义需按主核插件模型定义。

TABLESAMPLE 是一个「用插件式回调定义一个扫描变体」的好例子：`SampleScan` 节点与普通 `SeqScan` 共用表访问方法，只是「选哪些位置」交给了一个外部方法。对自研内核的启发：把「抽样」与「读数据/判可见性」解耦，使抽样方法成为纯粹的「位置迭代器」；同时要如实说明概率抽样的性质（不保证比例、依赖物理布局、seed 可重复性有限）—— 这些边界正是用户最容易误解的地方。对 AI/数据侧，如果要在数据库里做「快速近似统计」，TABLESAMPLE（尤其 SYSTEM）是成本较低的取样方式，但要清楚其行数波动与块级相关性。

