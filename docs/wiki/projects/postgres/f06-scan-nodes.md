---
project: postgres
feature: scan-nodes
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeSeqscan.c
    symbols: [ExecInitSeqScan, SeqNext]
  - path: src/backend/executor/nodeTidscan.c
    symbols: [ExecInitTidScan, TidNext]
  - path: src/backend/executor/nodeSamplescan.c
    symbols: [ExecInitSampleScan, tablesample_getnext]
---

# 表与定位扫描节点

<figure class="wiki-viz" data-viz="postgres-f06-scan-nodes" data-kind="flow-chart" data-title="表与定位扫描节点：SeqScan、TidScan 与 SampleScan"></figure>

## 一句话职责


这三类扫描节点把「从哪里取下一行」按访问模型分派出去：顺序扫描按物理顺序推进，按 TID 扫描按查询给出的行标识精确取行，抽样扫描按采样方法给出的节奏取行。

三种基础扫描节点（`SeqScan`、`TidScan`、`SampleScan`）共用 `ScanState` 骨架与 `ExecScan`/`ExecScanExtended` 的「取行 → qual 过滤 → 投影」循环，只在访问模型上不同：`SeqNext` 惰性 `table_beginscan` 后用 `table_scan_getnextslot` 顺序取行；`TidNext` 把 ctid 条件（或 `CURRENT OF` 的当前行）求值成 TID 列表后逐个 `table_tuple_fetch_row_version` 取行；`tablesample_getnext` 按 `TsmRoutine` 的回调驱动挑块与挑元组。`ExecScanFetch` 还处理 EPQ 替代行与 `recheck` 回调；`SeqRecheck` 恒真，`TidRecheck` 检查 ctid 仍匹配。

## 先讲个场景


执行器里最简单的一类节点是**扫描节点**：它们从某个关系里取出「下一行」，交给上层的 `qual`（过滤条件）与 `projection`（投影）处理。最熟悉的三种是：
- **顺序扫描**（`SeqScan`）：从头到尾按页读关系里的每一行。没有任何「定位信息」—— 它的访问模型就是「按顺序取」。
- **按 TID 扫描**（`TidScan`）：查询里给出了行的物理位置（`ctid = (0,1)`、`ctid = ANY(数组)`），或者 `WHERE CURRENT OF` 游标（游标当前所在的那一行）。节点先把这些条件求值成一组 TID，再逐个按 TID 把行取出来。
- **抽样扫描**（`SampleScan`）：`FROM t TABLESAMPLE SYSTEM(10)` 这种。采样方法（`system` 或 `bernoulli`）决定「先挑哪些块、再挑块内哪些元组」；节点只负责驱动这个循环。
这三者的差别只在「怎么定位下一行」。它们**共用同一副骨架**：一个 `ScanState`（公共的扫描状态），加上两个回调（`ExecScanFetch`：取下一行；`ExecScanReScan`：重扫时重置），外层由 `ExecScan` 统一完成「取行 → 检查 qual → 投影」的循环。甚至「有 qual / 有投影」的四种组合还会选四个不同的执行函数变体（如 `ExecSeqScanWithQualProject`），省去没有必要的判断。
要分清职责：扫描**节点**负责发起「下一行」的请求、应用 `qual` 与投影；而「这一行对当前事务是否可见」「元组在页里的字节布局」「页怎么从磁盘读进缓冲池」是 table AM（堆表访问方法）与缓冲池的职责。扫描节点把后者通过 `table_beginscan` / `table_scan_getnextslot` 这样的接口交给 AM。索引扫描（IndexScan）与位图扫描（BitmapHeapScan）是另一类更复杂的扫描节点（另页）。
这一页讲：三种扫描节点的共同骨架与 `ExecScan` 的工作方式、`SeqScan` 的初始化与惰性建扫描、`TidScan` 如何把 ctid 条件变成 TID 列表、`SampleScan` 的采样驱动，以及扫描节点里的 EPQ（EvalPlanQual）重检入口。

## 数据结构长什么样



### `ScanState`：扫描节点的公共头

`ScanState` 是 `SeqScanState`、`TidScanState`、`SampleScanState` 等结构体的第一个成员（C 语言里「手动继承」：把公共头放在最前面，指针可直接互转）。它包含：`ps`（`PlanState` 公共部分：`plan`、`state`、`ExecProcNode`、`qual`、`ps_ExprContext`、`ps_ProjInfo`、`ps_ResultTupleSlot`、`chgParam` 等）、`ss_currentRelation`（被扫描的关系）、`ss_currentScanDesc`（当前的 `TableScanDesc`，扫描描述符，惰性创建）、`ss_ScanTupleSlot`（扫描得到的元组的槽位）、`ss_ScanTupleSlotOps`（槽位的 ops，由 table AM 提供）、`ss_ScanTupleType`、`ss_HeapTupCount`、`ss_Self` 等。公共的 `ExecScan` 会用到 `ps.qual`（`ExprState *`）与 `ps_ProjInfo`（投影信息）以及 `ss_ScanTupleSlot`（它把访问函数的结果放这里）。

### `SeqScanState`

在公共 `ScanState` 之后，它有自己的字段：`ss_currentScanDesc`（已在公共头里；对顺序扫描它就是 table 的扫描描述符）、`ss_obsoleteBool`、`ss_fixedTupleDesc`（用 `TTS_FLAG_FIXED` 标记的 tuple descriptor）、`seqstate` 相关字段（`ss_heapScan` 等是较旧的命名；现在多用 table AM 的接口）。另外还有与扫描方向/并行相关的标志。

### `TidScanState`

`TidScanState` 在 `ScanState` 之后有：`tss_tidquals`（`List *`：被识别为 ctid 条件的 RestrictInfo/表达式的列表）、`tss_isCurrentOf`（`bool`：是否由 `CURRENT OF` 提供行）、`tss_curTid`（当前 TID）、`tss_curRange`（当前 TID 范围，若涉及）、`tss_TidList`（预求值得到的 TID 数组，`ItemPointerData *`）、`tss_NumTids`、`tss_TidPtr`（遍历下标）、`tss_Recheck` 等。初始化时它把计划里的条件分两类：能识别成 ctid 的（放进 `tss_tidquals`）与其它（留在普通 qual 里让 `ExecQual` 处理）。

### `SampleScanState`

`SampleScanState` 有：`ts_tsm`（指向 `TsmRoutine`：采样方法的处理例程）、`ts_tsmstate`（采样方法的私有状态，由 `tsm->InitSampleScan` 分配）、`ts_param`（采样参数，如 `percent`）、`ts_seed`（随机种子）、`ts_ordinality`（`WITH ORDINALITY` 的标志）、`ts_ScanSlot` 等。`TsmRoutine` 是一张函数表：`InitSampleScan`、`EndSampleScan`、`NextSampleBlock`（选下一个块）、`NextSampleTuple`（选块内下一个元组）、`Cost` 等 —— 采样方法通过它提供「挑块/挑元组」的具体算法，节点只调用这些回调。

### 三个节点初始化时共有的几步

无论是 `ExecInitSeqScan`、`ExecInitTidScan` 还是 `ExecInitSampleScan`，初始化都会依次做同一批事：给节点状态 `ScanState` 填 `plan`、`state`、`eflags`；调用 `ExecAssignExprContext` 创建节点的表达式上下文（用于 `ExecQual`/`ExecProject`）；用 `ExecOpenScanRelation` 按 `rtable` 下标打开被扫描的关系；用 `ExecInitScanTupleSlot` 创建扫描结果槽位（对于顺序扫描，槽位 ops 来自 `table_slot_callbacks(relation)`，即该表 AM 决定的槽位类型；对堆表是 `TTSOpsBufferHeapTuple`）；用 `ExecInitResultSlot`/`ExecInitResultTypeTL` 创建结果槽位与结果类型；调 `ExecAssignScanProjectionInfo` 判断是否需要投影（当扫描槽位的输出列已经等于计划要求的输出列时可以不做投影，直接返回扫描槽位）；最后用 `ExecInitQual` 把 `plan->qual` 编译成 `ExprState`。做完后，都会调用 `ExecSetExecProcNode` 把 `ExecProcNode` 设成该节点的访问函数（或它按「有无 qual/投影」选的变体），并把 `ExecProcNodeReal` 也设好。这些步骤的公共部分封装在 `ExecInitScanState` 一类辅助函数里（由 `ExecInitScanTupleSlot`、`ExecAssignScanProjectionInfo` 等完成），各节点只处理自己特有的部分：TID 的条件拆分、采样方法的查表与初始化。

### 扫描状态里「不属于任何单个节点」的字段

`ScanState` 的公共字段分成两类。一类是直接给 `ExecScan` 循环用的：`ps.qual`（由 `ExecInitQual` 编译的过滤条件）、`ps.ps_ProjInfo`（投影信息）、`ps.ps_ExprContext`（每行求值用的上下文）、`ps.ps_ResultTupleSlot`（投影结果的槽位）、`ss_ScanTupleSlot`（访问函数把「刚刚取到的一行」放进这个槽位）。另一类是底层访问用的：`ss_currentRelation`（被扫描关系）、`ss_currentScanDesc`（一个 `TableScanDesc` 的指针，具体结构取决于 table AM）、`ss_ScanTupleSlotOps` 与 `ss_ScanTupleType`（槽位的操作表和类型，由 `table_slot_callbacks` 给出）。此外还有若干与「并行扫描」和有关扫描指标的字段：`instrument`（计时/计数）、`ss_InstrumentOptions`、`ss_flags` 等。

理解这些字段的一条线索是区分「谁给谁」：访问函数（`SeqNext` 等）把取到的行放进 `ss_ScanTupleSlot`；`ExecScan` 把它当作 `econtext->ecxt_scantuple` 去求 `qual`；如果 `ps_ProjInfo` 存在，就由 `ExecProject` 把结果写到 `ps_ResultTupleSlot` 并返回那个槽位，否则直接把 `ss_ScanTupleSlot` 返回给上层。因此「扫描槽位」是访问函数的输出、「结果槽位」是节点的输出 —— 是否两者合一（不投影）由初始化时的 `ExecAssignScanProjectionInfo` 决定。

## 机制是什么



执行器的扫描节点共享同一副骨架：`ScanState` 状态、一个「取下一行」的访问函数、一个「重检」函数，外层由 `ExecScan`/`ExecScanExtended` 统一施加 qual 过滤与投影。三个节点的差别只在于访问模型：

- **顺序扫描**没有任何定位信息，从关系的一端按页顺序取行，定位交给 table AM 的扫描描述符。
- **按 TID 扫描**的定位信息由查询给出：`ctid = 某值`、`ctid = ANY(数组)`、或 `WHERE CURRENT OF`（游标当前行）。节点先把这些表达式求值成一组 TID，再逐个按 TID 取行。
- **抽样扫描**的定位信息由采样方法给出：方法决定先挑哪些块、再挑块内哪些元组，节点只负责驱动这个循环。

需要区分开的是 TID **区间**扫描（`ctid >= ...` 这类比较）：规划器为它生成的是另一种节点类型（`src/backend/executor/nodeTidrangescan.c`），走的是「先定块范围再顺序扫」的模型，不在本页展开；本页讲的是按 TID 精确取行的那一类。

本页只讲**节点侧**的取行流程。它**不负责**：一行是否对本事务可见的判定规则本身（快照与 heap AM 的可见性检查）、索引如何定位到行（索引 AM 与索引扫描节点另页）、采样方法内部如何算样本（system/bernoulli 的抽样算法属于 TABLESAMPLE 那页）、以及 qual 求值与投影的具体实现。

扫描节点的机制可以概括为「**公共循环 + 可插拔的取行器**」：`ExecScan` 提供统一的循环（清空每行上下文、取一行、跑 qual、做投影），而每个节点只实现「给我下一行」（`ExecScanFetch` 回调到自己的访问函数）与「重扫时重置」（`ExecScanReScan`）。这样「顺序」「按 TID」「采样」三种完全不同的定位方式，共享了同样的过滤与投影流程；上层看到的只是同一个 `ExecProcNode` 接口。

扫描节点的机制可以概括为「**公共循环 + 可插拔的取行器**」：`ExecScan` 提供统一的循环（清空每行上下文、取一行、跑 qual、做投影），而每个节点只实现「给我下一行」（`ExecScanFetch` 回调到自己的访问函数）与「重扫时重置」（`ExecScanReScan`）。这样「顺序」「按 TID」「采样」三种完全不同的定位方式，共享了同样的过滤与投影流程；上层看到的只是同一个 `ExecProcNode` 接口。

还有一点值得强调：扫描节点的「环节复用」是双向的 —— 一方面三种节点共享 `ExecScan` 的循环与 `ScanState` 头；另一方面，**索引扫描**与**位图堆扫描**也使用同一个 `ExecScan`/`ExecScanFetch` 结构（它们只是在「取行」这一步变成了从索引 AM 里取 TID/从位图里读页）。所以「扫描」在设计上是一个统一的接口：所有「按某种方式得到下一行」的节点都走同一套过滤与投影循环。

## 怎么实现的



1. **共同骨架**。`ExecScan` 从节点状态里取 `es_epq_active`、`qual`、`ps_ProjInfo`，转交 `ExecScanExtended`（`src/include/executor/execScan.h`）：先 `ResetExprContext`，然后循环调 `ExecScanFetch` 取行；slot 为空即扫描结束；若有 qual 则 `ExecQual` 过滤，不过则重置表达式上下文再取一行；有投影则 `ExecProject` 后返回结果 slot。`ExecScanFetch` 另外处理 EvalPlanQual 重检：EPQ 激活时它不访问数据，而是返回重检用的替代行，并调用节点各自的 recheck 回调判断该行是否仍满足访问方法条件。
2. **顺序扫描的初始化**。`ExecInitSeqScan` 建 `SeqScanState`，`ExecAssignExprContext` 挂表达式上下文，`ExecOpenScanRelation` 打开关系，`ExecInitScanTupleSlot` 用 `table_slot_callbacks(relation)` 取得该关系对应的 slot ops 并置 `TTS_FLAG_OBEYS_NOT_NULL_CONSTRAINTS`，`ExecInitResultTypeTL` 与 `ExecAssignScanProjectionInfo` 决定输出类型与是否需要投影，`ExecInitQual` 编译过滤条件。最后按 qual 与投影是否存在，从 `ExecSeqScan`、`ExecSeqScanWithQual`、`ExecSeqScanWithProject`、`ExecSeqScanWithQualProject` 四个变体里挑一个挂到 `ExecProcNode` 上。
3. **顺序扫描取行**。`SeqNext` 在 `ss_currentScanDesc` 为空时才惰性建扫描：只读关系走 `SO_HINT_REL_READ_ONLY`，开了 I/O instrumentation 就加 `SO_SCAN_INSTRUMENT`，然后 `table_beginscan`。此后每次调用 `table_scan_getnextslot(scandesc, direction, slot)`，取到就返回 slot，取不到返回 NULL。方向取自 `estate->es_direction`。`SeqRecheck` 恒返回 true：顺序扫描不向 AM 传任何 scan key，没有需要重检的访问方法条件。
4. **TID 扫描的初始化**。`ExecInitTidScan` 建状态后调 `TidExprListCreate`，把 `node->tidquals` 里的表达式分三类处理：`OpExpr` 形态（`ctid = expr`）编译成 `ExprState`；`ScalarArrayOpExpr` 形态（`ctid = ANY(...)`）同样编译但标记 `isarray`；`CurrentOfExpr`（`WHERE CURRENT OF`）没法编译，原样存进 `TidExpr` 并置 `tss_isCurrentOf`。识别 CTID 变量靠 `IsCTIDVar`——只比对 `varattno == SelfItemPointerAttributeNumber`，源码注释说明扫描 qual 里的 Var 必然属于本表，别的表的 CTID 到这里已变成 Param。
5. **TID 列表的求值**。`TidListEval` 在首次取行时才跑（注释：开扫描不是免费的，比如 heap 要统计表大小，节点也可能根本不执行）。它同样惰性 `table_beginscan_tid`，然后逐个表达式求值：单值表达式取一个 TID，数组表达式用 `deconstruct_array_builtin` 拆开；求值为 NULL 的直接跳过；`table_tuple_tid_valid` 判为无效的 TID 也静默丢弃——注释解释这是安全的，因为扫描期间持有 AccessShareLock，不会有人把要访问的块截断掉。全部求完后用 `qsort` 排序并用 `qunique` 去重：去重是为实现跨列表的 OR 语义，排序顺带让访问顺序贴近物理顺序。
6. **TID 扫描取行**。`TidNext` 用 `tss_TidPtr` 在列表上前后移动，方向同样来自 `estate->es_direction`；`WHERE CURRENT OF` 时先用 `table_tuple_get_latest_tid` 修正 TID（注释：游标取到的行此后可能已被更新，应当取按本快照算来最新的版本），再 `table_tuple_fetch_row_version` 按快照取行；取不到就推进指针继续，循环内 `CHECK_FOR_INTERRUPTS()`。列表耗尽时返回 `ExecClearTuple(slot)` 表示结束。`TidRecheck` 在非 CURRENT OF 情况下用 `bsearch` 在 TID 列表里查该行的 `tts_tid` 是否被提及。
7. **抽样扫描的初始化**。`ExecInitSampleScan` 把 `TableSampleClause` 拆开：`tsc->args` 用 `ExecInitExprList` 编译成参数表达式，`tsc->repeatable` 用 `ExecInitExpr` 编译；没有 REPEATABLE 时取一个随机种子 `pg_prng_uint32(&pg_global_prng_state)` 并固定下来（注释：种子不应在重扫之间变化）。随后 `GetTsmRoutine(tsc->tsmhandler)` 取得采样方法，`tsm->InitSampleScan` 若非空则调用。此刻**不开扫描**——`begun` 置 false，因为参数可能还求不出值。
8. **抽样扫描的取行循环**。`SampleNext` 首次调用触发 `tablesample_init`：逐个求值参数（NULL 参数报 `ERRCODE_INVALID_TABLESAMPLE_ARGUMENT`），求 REPEATABLE 的值并用 `hashfloat8` 转成种子（注释：这样 `REPEATABLE(0)` 给出与机器无关的结果，便于回归测试）；然后设默认 `use_bulkread = true`、`use_pagemode = true`，调 `tsm->BeginSampleScan`；`allow_sync` 取 `tsm->NextSampleBlock == NULL`——方法没有块级回调时才允许同步扫描；最后 `table_beginscan_sampling` 建扫描（已存在则用 `table_rescan_set_params` 更新参数）。`tablesample_getnext` 是取行主循环：先 `ExecClearTuple`，`done` 为真直接返回 NULL；没有当前块就 `table_scan_sample_next_block` 选块，返回 false 表示关系取完、置 `done`；块内用 `table_scan_sample_next_tuple` 逐个取，返回 false 表示本页取完、回到选块。取到可见行就返回 slot 并累加 `donetuples`。
9. **节点与 AM 的分工**。抽样扫描中挑块与挑块内元组由 table AM 代为调用 TSM 回调完成：`src/backend/access/heap/heapam_handler.c` 的 `heapam_scan_sample_next_block` 在 `tsm->NextSampleBlock` 非空时用它选块，否则退化为顺序推进块号并按 `SO_ALLOW_SYNC` 报告扫描位置；`heapam_scan_sample_next_tuple` 逐个问 `tsm->NextSampleTuple` 要块内偏移号，再判可见性并把元组存进 slot。
10. **重扫**。`ExecReScanSeqScan` 调 `table_rescan` 并复位扫描状态；`ExecReScanTidScan` 释放 TID 列表、把指针复位到 -1，下一轮会重新求值；`ExecReScanSampleScan` 只复位 `begun`/`done`/`haveblock`/`donetuples`，让 `tablesample_init` 重跑——种子不变，因此重扫得到的是同一批样本。

实现上，`ExecScan` 在头文件里（`execScan.h`）做成宏/内联与普通函数组合：它把 `ExecScanFetch` 作为参数或通过 `node->ps.ExecProcNode` 间接调；「有 qual / 有投影」的四个变体则由各节点的 `ExecInitXxx` 在选择 `ExecProcNode` 时选出来（如 `ExecSeqScanWithQual` 就是「带 qual 的顺序扫描执行函数」）。`ExecScanReScan` 在 `ExecReScan` 时被调用（由 `ExecReScanSeqScan` 等调），用于重置节点的访问状态。

另一个重要实现点是 **EPQ**：在「READ COMMITTED 下并发更新冲突」的场景，`EvalPlanQual` 会为被更新的行构造一个「替代执行」的环境，`es_epq_active` 被设为真、EPQ 的元组替换普通扫描结果。`ExecScanFetch` 在此分支返回 EPQ slot 并调节点的 `recheck` 回调（如 `IndexRecheck` 检查索引条件），检查通过后由 `ExecScan` 继续跑 `qual` 与投影 —— 这样即使在「读到一半行被并发改了」的情况下，执行器仍按「最新版本」判断该行。

实现上，`ExecScan` 在头文件里（`execScan.h`）做成宏/内联与普通函数组合：它把 `ExecScanFetch` 作为参数或通过 `node->ps.ExecProcNode` 间接调；「有 qual / 有投影」的四个变体则由各节点的 `ExecInitXxx` 在选择 `ExecProcNode` 时选出来（如 `ExecSeqScanWithQual` 就是「带 qual 的顺序扫描执行函数」）。`ExecScanReScan` 在 `ExecReScan` 时被调用（由 `ExecReScanSeqScan` 等调），用于重置节点的访问状态。

另一个重要实现点是 **EPQ**：在「READ COMMITTED 下并发更新冲突」的场景，`EvalPlanQual` 会为被更新的行构造一个「替代执行」的环境，`es_epq_active` 被设为真、EPQ 的元组替换普通扫描结果。`ExecScanFetch` 在此分支返回 EPQ slot 并调节点的 `recheck` 回调（如 `IndexRecheck` 检查索引条件），检查通过后由 `ExecScan` 继续跑 `qual` 与投影 —— 这样即使在「读到一半行被并发改了」的情况下，执行器仍按「最新版本」判断该行。

实现上，`ExecScan` 是 `execScan.h` 里的内联函数（用宏定义）与 `ExecScanExtended`（一个普通函数）的组合：它把循环体交给这些就能完成，节点只需给出取行函数。`SeqNext` 用 table AM 的 `table_scan_getnextslot` 一次取一行 —— 这里的「一行」由 AM 定义（对堆表是下一个可见元组）。`TidNext` 调用 `table_tuple_fetch_row_version`（对堆表是 `heap_fetch` 在指定 TID 的页/行上取元组版本）。`tablesample_getnext` 则用 `TsmRoutine` 的两级回调（块、元组）。这三种「取行」的接口各不相同，但都在 `ExecScanFetch` 这一层对上 `ExecScan` 的循环。

## 一次操作里数据怎么变


### 公共循环：`ExecScan`

`ExecScan(ScanState *node, ExecProcNode = ExecScanFetch 之类的签名)`：它先确定几个局部：`econtext = node->ps.ps_ExprContext`、`qual = node->ps.qual`、`projInfo = node->ps.ps_ProjInfo`。然后（在 `ExecScanExtended`）：
1. `ResetExprContext(econtext)` —— 清掉上一行留在 per-tuple 内存里的东西。
2. 循环：
   - `slot = ExecScanFetch(node, ...)` 取下一行。它内部：
     - 若 `node->ps.state->es_epq_active` 且本节点有 EPQ 替代元组（`epqstate`）→ 不调用访问函数，而是从 EPQ 的替代行里取（`ExecScanFetch` 的 EPQ 分支，并调用节点的 `ExecScanRecheck` 判断该行是否仍满足访问条件）；
     - 否则调用节点的访问函数（如 `SeqNext`、`TidNext`、`tablesample_getnext`）得到 slot；
   - 若 `slot` 为空（没有更多行）→ 返回 NULL（或填 `econtext->ecxt_scantuple = slot` 后继续？实际：空即结束）。
   - `econtext->ecxt_scantuple = slot`；若 `qual` 存在：`ExecQual(qual, econtext)` → 若不通过（假或 NULL）：回到循环顶部（`ResetExprContext` 再取下一行）。
   - 若 `projInfo` 存在：`return ExecProject(projInfo)`（投影结果放到 `ps_ResultTupleSlot`）；否则返回 `slot`（扫描槽位本身就是结果）。
节点的 `ExecScanFetch` 是每个节点自己给的函数（例如 `SeqNext` 直接作为 fetch、`SeqRecheck` 作为 recheck）。`ExecScan` 则通过 `ExecScanFetch` 在 `node->ps.ExecProcNode` 中间接调用。

### `SeqNext` 的取行

`SeqNext(SeqScanState *node)`：
- 若 `node->ss_currentScanDesc == NULL`：构造 `scanflags`：若关系是只读的（`RelationUsesLocalBuffers` 不相关；`SO_HINT_REL_READ_ONLY` 用于 relation 是只读时允许 AM 做只读优化）、若 `instrument_options & (INSTRUMENT_ROWS | ...)` 则 `SO_SCAN_INSTRUMENT`；调用 `table_beginscan(node->ss_currentRelation, estate->es_snapshot, 0, NULL, scanflags)` 建立 `TableScanDesc`。
- 然后 `if (!table_scan_getnextslot(node->ss_currentScanDesc, estate->es_direction, slot)) return NULL;` —— 取一行，放进 `slot`（扫描槽位）；没有更多行返回 NULL。
- 返回 `slot`。
其中 `table AM` 的 `table_scan_getnextslot` 对堆表就是 `heap_getnextslot`：它从当前的缓冲页读下一个元组，调用 `HeapTupleSatisfiesVisibility`（按快照）判断可见性，把可见的元组装进 slot（`ExecStoreBufferHeapTuple`：slot 持该页 pin）返回；不可见则继续。注意这也解释了 `scr_…` 的 pin 由谁持有 —— slot 在 `ExecClearTuple` 时放 pin。

### `TidNext` 的取行

`TidNext(TidScanState *node)`：第一次进入时（`node->tss_TidList == NULL` 且不是 current-of）：
- 若 `tss_isCurrentOf`：从外层的 junk 属性里取出 `ctid`（`ExecGetJunkAttribute` 取「当前游标行」的 TID），作为唯一的 TID。
- 否则：对 `tss_tidquals` 求值（`ExecEvalExpr` 或 `ExecEvalExprSwitchContext`）—— 可能得到一个 `ItemPointer`、一个 `ITEMPOINTER` 数组（`ctid = ANY(ARRAY[...])`），或者 OR 形式的多个值；把结果整理成 `tss_TidList`（`ItemPointerData` 数组）与 `tss_NumTids`、`tss_TidPtr = 0`。
之后循环：`tid = &tss_TidList[tss_TidPtr++]`（超出 `NumTids` → 返回 NULL）；`slot = node->ss_ScanTupleSlot`；`table_tuple_fetch_row_version(relation, tid, snapshot, slot)`（用 table AM 的「按 TID 取指定版本」接口把元组装进 slot）；若失败（元组不存在）或不可见（该接口会按快照检查可见性）→ 继续取下一个；否则返回 slot。

### `SampleScan` 的取行

`tablesample_getnext(SampleScanState *node)`：在一个循环里调用采样方法的回调：`tsm->NextSampleBlock(tsmstate, &blockno)` 选下一个块（若无更多 → 返回 NULL）；对选中的块，循环调用 `tsm->NextSampleTuple(tsmstate, blockno, &offset)` 让方法选块内的哪个元组；取到元组（从该块读、装 slot、检查可见性）→ 若满足 `qual`（由 `ExecScan` 外层）就返回；块内元组取完再问下一个块。`system` 方法按块抽（抽中块后把其中元组逐个交出或按它自己的方式），`bernoulli` 按元组概率逐个判断 —— 具体算法在采样方法里；节点只是按回调接口驱动。

### EPQ 重检

`ExecScanFetch` 在 EPQ 激活时走「替代元组」路径：`EvalPlanQual` 给每个目标关系准备了替代行（EPQ slot）；`ExecScanFetch` 返回这个 slot，并且如果节点有 `ExecScanRecheck`（例如 `SeqRecheck`、`TidRecheck`、`IndexRecheck`）就调用它以确认该行仍满足「访问方法侧」的条件（索引条件、ctid 条件等）。`SeqRecheck` 恒为真（顺序扫描没有访问方法侧的条件）；`TidRecheck` 检查该行的 ctid 是否仍与查询给出的 TID 匹配。返回真才交给上层的 `qual` 与投影。

## 边界与常见误解


- 以为扫描节点做可见性判断（MVCC）：不 —— 可见性由 table AM（堆的 `HeapTupleSatisfiesVisibility` 等）与快照判定；扫描节点只是通过 `table_scan_getnextslot` 拿到「对当前快照可见的下一行」。
- 以为扫描节点直接读页/读盘：不 —— 它使用 `TableScanDesc` 与 table AM 的接口；缓冲池、页的读入、Tuple 的字节布局都在下层。
- 以为顺序扫描「有扫描键」：不 —— 顺序扫描不向 AM 传 scan key（`table_beginscan` 的 0 个键），因此 `SeqRecheck` 恒为真（没有访问方法侧的条件要重检）。
- 以为 `SeqScan` 的扫描描述符在初始化时建立：不 —— `ExecInitSeqScan` 里 `ss_currentScanDesc = NULL`，第一次 `SeqNext` 时才 `table_beginscan` 惰性建立。
- 以为 `TidScan` 就是「直接读那个行、一定得到」：不 —— 仍要按快照做可见性检查（`table_tuple_fetch_row_version` 返回的版本须对快照可见）；不可见或已删的行跳过。
- 以为 `TidScan` 的 TID 是「一次一个」求出来的：可能一次求成一组（`ctid = ANY(数组)`）放到 `tss_TidList`；`WHERE CURRENT OF` 只取游标当前行。
- 以为 `ctid` 的范围条件（`>`/`<`）也走 `TidScan`：不 —— 那由 `TidRangeScan` 节点处理（先定块范围再顺序扫）。
- 以为 `SampleScan` 自己实现抽样算法：不 —— 它把抽样委托给 `TsmRoutine`（`system`/`bernoulli` 等采样方法）；节点只负责「问方法下一个块/元组」并驱动取行。
- 以为「扫描四变体」是四种不同的节点：不 —— 它们是同一节点的不同执行函数（`ExecSeqScan` 等），按「有无 qual / 有无投影」选择，以减少每行的判断。
- 以为 EPQ 是「重新扫描整个关系」：不 —— 它只处理被并发更新影响的那一行：用 EPQ 的替代行代替扫描结果，并用 `recheck` 回调判断该行是否仍满足访问条件（索引/ctid 条件），再交给上层 `qual`。

## 关键取舍


- **顺序扫描惰性开扫描。** 源码事实：`SeqNext` 里 `scandesc == NULL` 时才 `table_beginscan`，注释写明开扫描不是免费的（heap 要统计表大小），节点也可能根本不执行。放弃在 `ExecInitSeqScan` 阶段一次性建扫描，换取计划未被执行或走 EPQ 路径时不做无用功；代价是取第一行时多一次判断，扫描描述符的生命周期也从 init 阶段推迟到首次取行。
- **把「要不要过滤/投影」固化进 `ExecProcNode` 变体。** 源码事实：`ExecInitSeqScan` 按 qual 与 `ps_ProjInfo` 是否为空挑四个变体，变体用常量 NULL 调用 `ExecScanExtended`，让编译器把对应分支消掉。放弃「一个 `ExecProcNode` 靠运行时判断 qual/projInfo」的统一写法，换取热路径上没有多余的 NULL 检查；代价是节点代码里出现四份几乎相同的包装。
- **TID 列表排序去重。** 源码事实：`TidListEval` 对多于一个 TID 的情况用 `qsort` + `qunique`，注释说明去重是为 OR 语义、排序顺带让访问更高效。放弃「不去重、按求值顺序逐个访问」，换取重复 TID 只访问一次且访问顺序贴近物理顺序；代价是每次求值列表要付一次排序开销，元素多时是 O(n log n)。
- **抽样扫描把参数求值推迟到首次取行。** 源码事实：`ExecInitSampleScan` 只编译表达式与算种子，`tablesample_init` 在首次取行时才求值参数并建扫描。放弃在 init 阶段建扫描（那时参数可能依赖尚未求值的 Param），换来采样参数可以是运行时值；代价是节点状态多一个 `begun` 标志，且每条重扫路径都必须显式复位它。
- **采样方法没有块级回调时退化为顺序扫块。** 源码事实：`allow_sync = (tsm->NextSampleBlock == NULL)`，而 `heapam_scan_sample_next_block` 在 `tsm->NextSampleBlock` 为空时按 `rs_cblock + 1` 顺序推进并在到达末尾时绕回起点；bernoulli 方法正是这种形态（其 `TsmRoutine` 里 `NextSampleBlock` 为 NULL）。放弃「没有块级回调就报错」，换来任何采样方法都能接入；代价是这类方法无法跳块，I/O 量与全表扫描同量级。

- **公共骨架 ExecScan + 节点自己的取行器**：别的节点（索引扫描、位图扫描）也能复用同一循环；代价是每个节点要实现 `ExecScanFetch`/`ExecScanReScan` 并理解 `ScanState` 的约定。
- **把可见性交给 table AM**：扫描节点不关心 MVCC 细节；代价是「拿到一行」要通过 `TableScanDesc` 接口，且 slot 可能持有 buffer pin（生命周期跟着 slot）。
- **惰性建扫描描述符**：`SeqNext` 第一次才 `table_beginscan`；代价是「第一次取行」多一步初始化，但避免了对从不被执行的扫描做初始化。
- **扫描四变体**：按有无 qual/投影挑专用执行函数以避免每行判断；代价是代码重复（四个变体）与维护面。
- **TidScan 一次求出 TID 列表**：对 `ctid = ANY(数组)` 这类批量条件更高效；代价是构造成本与内存（列表可能很大）。
- **SampleScan 委托 TsmRoutine**：采样算法可扩展（`system`、`bernoulli` 等）；代价是节点与采样方法之间要多一层回调接口。
- **EPQ 用替代行 + recheck**：不必重扫整个关系；代价是每个扫描节点要有 `recheck` 回调，并在 EPQ 激活的特殊路径上正确配合。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeSeqscan.c` | `ExecInitSeqScan` | 建状态、开关系、按关系取 slot ops、编译 qual，并按 qual/投影是否存在挑选 `ExecProcNode` 变体 |
| `src/backend/executor/nodeSeqscan.c` | `SeqNext` | 惰性开扫描并用 `table_scan_getnextslot` 逐行取元组 |
| `src/backend/executor/nodeTidscan.c` | `ExecInitTidScan` | 建状态并把 `tidquals` 分类编译成 TID 表达式列表（含 `CURRENT OF` 特例） |
| `src/backend/executor/nodeTidscan.c` | `TidNext` | 在求值好的 TID 列表上前后推进，按快照逐个取行，取尽后清空 slot |
| `src/backend/executor/nodeSamplescan.c` | `ExecInitSampleScan` | 编译采样参数与 REPEATABLE、固定随机种子、取得 TSM 回调，但推迟开扫描 |
| `src/backend/executor/nodeSamplescan.c` | `tablesample_getnext` | 抽样扫描的取行主循环：选块、块内取元组、关系取完即结束 |

- `src/backend/executor/nodeSeqscan.c`：`ExecInitSeqScan`、`SeqNext`、`SeqReScanSeqScan`、`ExecEndSeqScan`、`SeqRecheck`。
- `src/backend/executor/nodeTidscan.c`：`ExecInitTidScan`、`TidNext`、`TidRecheck`、`ExecTidScanReScan`。
- `src/backend/executor/nodeTidrangescan.c`：`TidRangeScan` 节点（`ctid` 区间条件，另一类扫描）。
- `src/backend/executor/nodeSamplescan.c`：`ExecInitSampleScan`、`tablesample_getnext`。
- `src/include/executor/execScan.h`：`ExecScan`、`ExecScanExtended`、`ExecScanFetch`、`ExecScanReScan` 的内联实现与原型。
- `src/include/executor/nodeSeqscan.h`、`nodeTidscan.h`、`nodeSamplescan.h`：各 `State` 结构定义。
- `src/backend/access/table/tableam.c`、`src/backend/access/heap/heapam.c`：`table_beginscan`、`table_scan_getnextslot`、`table_tuple_fetch_row_version`、`heap_getnextslot`。

- `src/backend/executor/nodeSeqscan.c`：`ExecInitSeqScan`、`SeqNext`、`ExecSeqScanReScan`、`ExecEndSeqScan`、`SeqRecheck`。
- `src/backend/executor/nodeTidscan.c`：`ExecInitTidScan`、`TidNext`、`TidRecheck`、`ExecTidScanReScan`。
- `src/backend/executor/nodeTidrangescan.c`：`TidRangeScan` 节点（`ctid` 区间条件，另一类扫描）。
- `src/backend/executor/nodeSamplescan.c`：`ExecInitSampleScan`、`tablesample_getnext`。
- `src/include/executor/execScan.h`：`ExecScan`、`ExecScanExtended`、`ExecScanFetch`、`ExecScanReScan` 的实现与原型。
- `src/include/executor/nodeSeqscan.h`、`nodeTidscan.h`、`nodeSamplescan.h`：各 `State` 结构定义。
- `src/backend/access/table/tableam.c`、`src/backend/access/heap/heapam.c`：`table_beginscan`、`table_scan_getnextslot`、`table_tuple_fetch_row_version`、`heap_getnextslot`。

## 与主核 / AI 的关系


主核的执行层（`engine/db/src/query/exec.c`）走的是批量扫描路径：一次把一批行读进 `BatchCtx` 再逐条处理，没有 PostgreSQL 这种「节点一次交一行」的拉取协议，也没有按访问模型分派扫描节点。若主核后续需要支持按行标识定位或抽样读取，可借鉴这里的三点：把「定位信息」在取行前一次性解析成列表、把块级与行级抽样拆成两个回调、以及在方法缺少块级回调时给出明确退化路径而不是报错。

扫描节点的「公共循环 + 可插拔取行器」是执行器模块化的一种典型：把「对行做过滤与投影」这种所有扫描都一样的部分提出来，把「怎么找到下一行」留给各节点。它还显示了「把可见性与存储细节交给下层」的好处 —— 扫描节点不必知道 MVCC 与页格式，只需相信 table AM 给出的下一行是「对本快照可见的」。这对任何「多数据源检索」系统同样有借鉴：统一的过滤/排序/投影流程、可插拔的取数器（全表、主键直取、采样、索引），这样上层不必为每种来源写一遍同样的处理。

## 参考


- [PostgreSQL 官方源码：顺序扫描节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSeqscan.c) —— 支撑惰性开扫描与四个 `ExecProcNode` 变体的选择逻辑
- [PostgreSQL 官方源码：TID 扫描节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeTidscan.c) —— 支撑 TID 表达式分类、列表排序去重与按快照取行
- [PostgreSQL 官方源码：抽样扫描节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSamplescan.c) —— 支撑参数延迟求值、种子固定与选块/取行主循环
- [PostgreSQL 官方源码：扫描节点的统一外壳](https://github.com/postgres/postgres/blob/master/src/include/executor/execScan.h) —— 支撑 qual 过滤、投影与 EPQ 重检的公共路径

- [PostgreSQL 源码：nodeSeqscan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSeqscan.c)
- [PostgreSQL 源码：nodeTidscan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeTidscan.c)
- [PostgreSQL 源码：nodeSamplescan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSamplescan.c)
- [PostgreSQL 源码：execScan.h](https://github.com/postgres/postgres/blob/master/src/include/executor/execScan.h)

