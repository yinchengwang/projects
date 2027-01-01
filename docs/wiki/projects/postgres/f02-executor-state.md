---
project: postgres
feature: executor-state
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/execUtils.c
    symbols: [CreateExecutorState, FreeExecutorState, CreateExprContext, FreeExprContext]
  - path: src/backend/executor/execTuples.c
    symbols: [ExecResetTupleTable]
---

# 执行状态与资源生命周期

<figure class="wiki-viz" data-viz="postgres-f02-executor-state" data-kind="flow-chart" data-title="执行状态与资源生命周期：EState、ExprContext 与槽位"></figure>

## 一句话职责


`EState` 汇总一次 executor invocation 的共享运行状态，`ExprContext` 与 tuple table 为节点提供可重置的表达式工作区和带资源所有权的行槽。

执行期运行状态与资源的容器：`CreateExecutorState` 建 `es_query_cxt` 与 `EState`（快照、range table/关系、参数、tuple table、计数、并行状态等），`CreateExprContext`/`ResetExprContext`/`ReScanExprContext`/`FreeExprContext` 管理每个表达式上下文及其「查询期 + 每行重置」两层内存与 shutdown 回调，`ExecResetTupleTable` 按 slot 的 ops 清空内容（放 pin/释放元组、放 descriptor 引用）并按 `shouldFree` 决定是否释放 slot 对象，`FreeExecutorState` 删除 `es_query_cxt` 回收所有查询内存（并处理残留 ExprContext、JIT、分区目录）。

## 先讲个场景


一次查询执行会临时用到很多东西：执行快照的引用、被打开的关系、结果元组的槽位、每个节点在计算表达式时的临时内存、参数的值、行计数、计时器……这些「一次执行的工作状态」如果全要靠逐个 `free` 来管理，代码会非常容易出错（忘掉一个就泄漏，提前放一个就悬空）。PostgreSQL 执行器的做法是：把这类工作状态统一放进**一个按查询命名的内存上下文**（`es_query_cxt`）里，执行结束时把它整个删掉 —— 内存一次性回收。承载这些状态的总对象是 `EState`（执行状态），它在 `CreateExecutorState` 时随 `es_query_cxt` 一起创建。
不过，并不是所有东西都能靠「删内存上下文」回收：
- 一个元组槽位（`TupleTableSlot`）可能指向共享缓冲区里的一页（`BufferHeapTuple` 的槽位）—— 它持有一个 buffer pin。**页不会因为内存被回收就被放掉**，必须用 `ExecClearTuple`（按槽位的 ops 做 release）来放 pin。
- 快照必须 `RegisterSnapshot` / `UnregisterSnapshot`（有自己的引用计数）。
- 关系引用、文件句柄、SRF 的临时状态（比如 `generate_series` 这类函数）在重扫或清理时需要「运行 shutdown 回调」。
- JIT 编译的代码内存不在普通上下文里，需要单独释放。
因此执行器的资源管理有两条线：**内存**由上下文批量回收；**外部资源**（pin、快照、关系、回调、JIT）必须由显式的清理路径释放。这一页讲这些容器：`EState`、`ExprContext`（及它的两层内存：per-query 与 per-tuple）、`TupleTable` 与 `TupleTableSlot`、它们的分配/重置/释放（`CreateExecutorState`、`CreateExprContext`、`ResetExprContext`、`ReScanExprContext`、`FreeExprContext`、`ExecResetTupleTable`、`FreeExecutorState`）。

## 数据结构长什么样


### `EState`、`ExprContext`、`ExprState` 的关系

`EState` 是根：它指向查询级上下文 `es_query_cxt`、元组表 `es_tupleTable`、表达式上下文链表 `es_exprcontexts`、参数（`es_param_list_info`、`es_param_exec_vals`）、快照、range table 与关系数组、行标记、结果关系、计数与计时、并行状态等。`PlanState`（执行节点）每个都持有一个 `PlanState.state` 指向这个 `EState`。

`ExprContext` 是「表达式求值的上下文」：它有 `ecxt_scantuple`/`ecxt_outertuple`/`ecxt_innertuple`（当前行在扫描、外层、内层中的槽位 —— `Var` 用 `OUTER_VAR` 等 varno 从这里取列）、`ecxt_param_list_info` 与 `ecxt_param_exec_vals`（参数值）、`ecxt_aggvalues`/`ecxt_aggnulls`（聚合函数结果，供 `Agg` 节点）、`ecxt_per_query_memory`（查询期内存）、`ecxt_per_tuple_memory`（每行重置的内存）、`ecxt_estate`（回指 EState）、`ecxt_currtableoid`（CASE 等临时值）等。`ExprState` 是「编译后的表达式」：一组执行步骤（`steps[]`），由 `ExecInitExpr` 把表达式树编译成它，求值时由 `ExecEvalExpr` 执行这些步骤。

### `TupleTable` 与 `TupleTableSlot`

`TupleTable` 是 `List`（元组槽位的列表）—— 实际上就是 `List *es_tupleTable`，每个元素是一个 `TupleTableSlot *`。`TupleTableSlot` 的公共字段：`tts_tupleDescriptor`（TupleDesc）、`tts_values`（`Datum *`）、`tts_isnull`（`bool *`）、`tts_nvalid`（有效列数）、`tts_ops`（`const TupleTableSlotOps *`）、`tts_flags`（`TTS_FLAG_EMPTY`、`TTS_FLAG_SHOULDFREE` 等）、以及各实现特有的字段（`tts_tuple`、`tts_buffer`、`tts_mintuple`、`tts_off` 等）。`TupleTableSlotOps` 是函数表：`init`、`release`、`getsomeattrs`、`isnull`、`getsysattr`、`materialize`、`copy_heap_tuple`、`get_heap_tuple`、`get_minimal_tuple`、`copy_minimal_tuple` 等 —— 它们按具体的槽位类型实现（`TTSOpsBufferHeapTuple`、`TTSOpsHeapTuple`、`TTSOpsMinimalTuple`、`TTSOpsVirtual`）。

### `ExprContext` 上的回调：shutdown callbacks

`ExprContext` 有一个 `ecxt_shutdown_cbs`（一个回调链表），由 `RegisterExprContextCallback(econtext, `ShutdownExprContextCallback fn, Datum arg)` 注册：当表达式上下文被 `ShutdownExprContext`/`ReScanExprContext` 重置时，这些回调会被调用。用途是让那些在表达式求值中创建了「外部资源」的函数（例如 SRF 的工作状态、tuplestore、临时缓冲）能够在重置时检测到并释放或取消。回调有 `EEOP_...` 的时机（`shutdown` 时以 `ShutdownExprContext` 调用），并且可以通过 `CallingContext` 区分「正常提交（commit）」— 正常时跑回调，错误清理时只释放内存。

### `TupleTableSlot` 的「空」状态与 ops

槽位有「空（empty）」的状态：当它是空的宏 `TupIsNull(slot)` 为真（通过 `TTS_FLAG_EMPTY` 或 `tts_nvalid == 0` 判断）。一个有内容的槽位可能还**没有物化**（lazy materialization）：它的 `tts_ops->getsomeattrs` 会把需要的列从底层表示（如堆元组）取到 `tts_values[]` 里。`EEOP_...` 表达式求值读 `Var` 时，会调用槽位的 `tts_ops->getsomeattrs` 来保证这些列已取出。

### 一个具体的槽位实现：`TTSOpsVirtual`

虚拟元组（`VirtualTupleTableSlot`）的 ops 是 `TTSOpsVirtual`：它不存一个真正的 `HeapTuple`，而是使用 `tts_values[]` 与 `tts_isnull[]` 两个数组来描述这一行的各列值 —— 哪一列是传引用的、哪一列只是整数 Datum，都在这些数组里。`materialize` 时它把虚拟列「物化」成一个堆元组或最小元组（如果需要交给需要真实元组的节点使用）；`release` 时若持有物化的元组就释放它。这是执行器最常用的槽位类型（投影、表达式求值的结果槽位一般是虚拟的）。相反，`TTSOpsBufferHeapTuple` 的槽位里有一个 `tts_buffer`（缓冲区号）加 `tts_tuple`（指向缓冲区内堆元组的指针）以及 `tts_off`（行在页内的偏移）；它持有一个真正的 buffer pin —— 这是「需要显式释放」的典型。理解这两种实现，就能理解「为什么释放槽位要按 ops」。

## 机制是什么



`CreateExecutorState` 建立以当前 memory context 为父级的 query context，并在其中分配 `EState`。它保存当前方向/snapshot、range table 与 Relation 缓存、参数、tuple table、ExprContext 列表、plan/subplan state、累计处理计数及 instrumentation 等。`ExecutorStart` 将 snapshot 引用注册到 EState；PlanState 节点指向同一个 EState，但各自拥有需要表达式计算时才创建的 `ExprContext`。

一个 ExprContext 有 query-lifespan context 和 per-tuple context：函数缓存等长期数据可放前者，短期表达式结果放后者，通常每次输出 tuple 前 reset。TupleTableSlot 通过 ops 管理内容：slot 可以持 buffer pin 或拥有 palloc tuple，释放需先清空内容并调用 slot release，再释放 descriptor 引用。该页讲运行状态与这些资源容器的分配/重置/释放，不描述 executor 生命周期入口（f01）或 slot 变体的表示细节（f05）。

这一套设计的核心是「两层资源观的分离」：**内存**交给内存上下文按生命周期批量回收（`es_query_cxt`）与每行重置的子上下文（`ecxt_per_tuple_memory`）；**外部资源**（buffer pin、快照引用、关系锁、回调、JIT 内存）有各自的所有权与显式释放路径（slot 的 ops、快照注销、shutdown 回调、jit_release_context）。这样执行器代码不必为每个 `palloc` 逐个 `pfree`，却仍能保证 pin/锁/回调不会泄漏 —— 前提是「什么属于内存、什么属于外部资源」分得清。

这一套设计的核心是「两层资源观的分离」：**内存**交给内存上下文按生命周期批量回收（`es_query_cxt`）与每行重置的子上下文（`ecxt_per_tuple_memory`）；**外部资源**（buffer pin、快照引用、关系锁、回调、JIT 内存）有各自的所有权与显式释放路径（slot 的 ops、快照注销、shutdown 回调、jit_release_context）。这样执行器代码不必为每个 `palloc` 逐个 `pfree`，却仍能保证 pin/锁/回调不会泄漏 —— 前提是「什么属于内存、什么属于外部资源」分得清。

另一条线索是「所有权」：每个对象都有明确的「谁拥有它、它持有谁」的约定。`ExprContext` 拥有它的 per-tuple 内存（自己创建、自己重置）；`TupleTableSlot` 按 ops 可能「拥有元组副本」或「引用缓冲区里的元组（并持有 pin）」；`EState` 拥有 `es_query_cxt` 与各上下文列表。这些所有权约定决定了清理代码：释放一个槽位内容 = 调 ops 的 release（而不是简单 pfree），释放一个上下文 = 清空它的 per-tuple 内存（而不是删掉它本身）。

## 怎么实现的



1. `CreateExecutorState` 创建 per-query AllocSet context，在其中零初始化 `EState` 字段；状态对象和整棵计划执行期工作数据都由 `es_query_cxt` 管辖。调用者可在任意非待删除 context 中调用 `FreeExecutorState`，但不能在这个 query context 本身中调用。
2. `CreateExprContext` 在 query context 分配 `ExprContext`，另在其下创建 `ecxt_per_tuple_memory`，并把 context 链到 `estate->es_exprcontexts`。`ecxt_scantuple`、`ecxt_innertuple`、`ecxt_outertuple` 为 Var 求值绑定输入 slot；params、aggregate 值、CASE/domain 临时值也经此共享。
3. 节点或执行器按需取得 ExprContext；每次处理新 tuple 调用 reset 路径清理 per-tuple memory，重扫时 `ReScanExprContext` 先运行 shutdown callbacks，再 reset 内存，从而取消仍未完成的 set-returning 函数等状态。
4. `FreeExprContext` 先调用 `ShutdownExprContext`（commit cleanup 会运行 callback，错误清理只释放内存），删除 per-tuple context，从 EState 的 `es_exprcontexts` 列表脱链，再释放 ExprContext 对象。`FreeExecutorState` 循环处理遗留 contexts、释放 JIT context/partition directory，最后整体删除 query context。
5. `ExecResetTupleTable` 对 table 中每个 slot 先 `ExecClearTuple` 再调用 `tts_ops->release`，确保释放 buffer pin 或 owned tuple；随后 ReleaseTupleDesc。`shouldFree` 为真时另外释放 slot 的 Datum/null arrays（非固定 descriptor 情形）、slot 和 list；为假则保留 slot 对象供重用。
6. 错误中止路径可能直接回收 query context，但 `FreeExecutorState` 仍显式关闭 ExprContext，确保注册的非内存 callback 资源也被处理。相对地，tuple table slot 的 buffer pins/descriptor 引用必须由 `ExecResetTupleTable` 或节点 End 路径先清理；query context 自动回收内存并不等价于释放这些外部资源。

实现上的关键结构是 `TupleTableSlot` 的 ops 抽象：不同来源/形态的元组（共享缓冲区中的堆元组、自己拥有的堆元组、最小元组、虚拟元组）用同一套接口（取列、物化、清空、release），这样「释放」动作能在这里被统一处理（`ExecClearTuple` 调 `tts_ops->release`），放 pin 的时机与位置也集中在这里。

另一个实现细节是「懒惰物化」：slot 可以只记录「它是一个堆元组」而暂时不把各列取到 `tts_values`；当表达式求值需要某列时，`getsomeattrs` 才把它取出来。这减少了无谓的解包开销，同时也意味着「清空」要按 ops 处理（可能要先物化？不，直接清）。

实现上的关键结构是 `TupleTableSlot` 的 ops 抽象：不同来源/形态的元组（共享缓冲区中的堆元组、自己拥有的堆元组、最小元组、虚拟元组）用同一套接口（取列、物化、清空、release），这样「释放」动作能在这里被统一处理（`ExecClearTuple` 调 `tts_ops->release`），放 pin 的时机与位置也集中在这里。

另一个实现细节是「懒惰物化」：slot 可以只记录「它是一个堆元组」而暂时不把各列取到 `tts_values`；当表达式求值需要某列时，`getsomeattrs` 才把它取出来。这减少了无谓的解包开销，同时也意味着「清空」要按 ops 处理（可能要先物化？不，直接清）。

实现中还有「谁创建、谁释放」的惯例。例如 `CreateExprContext` 由节点调（或由执行器给它一个共用的），对应的 `FreeExprContext` 多在 `ExecEndNode` 里调 —— 但 `FreeExecutorState` 也会兜底处理「还挂在 es_exprcontexts 上的上下文」。这种「双重保障」是因为不同的节点（如 Sort、HashJoin）可能提前释放自己的上下文，也可能忘掉；`es_exprcontexts` 链表保证了没被显式释放的会在最后被处理。

## 一次操作里数据怎么变


### `CreateExecutorState` 与 `CreateExprContext`

`CreateExecutorState()`：以 `CurrentMemoryContext` 为父（要求它不是一个会被重置/删除的临时上下文）建 `AllocSetContextCreate(CurrentMemoryContext, "ExecutorState", ALLOCSET_DEFAULT_SIZES)` —— 即 `es_query_cxt`。在它里面用 `palloc0` 分配 `EState`，初始化 `es_query_cxt`、`es_processed = 0`、`es_total_processed = 0`、`es_output_cid = GetCurrentCommandId(false)`、`es_top_eflags` 等；调用 `ExecCreateTupleTable(estate)` 建立 `es_tupleTable`（创建一个 `TupleTableData` 并作为 List）。返回 EState。

`CreateExprContext(estate)`（及内部的 `CreateExprContextInternal`）：在 `estate->es_query_cxt` 里分配一个 `ExprContext`（palloc0），分配 `ecxt_per_tuple_memory = AllocSetContextCreate(es_query_cxt, "ExprContext", ALLOCSET_DEFAULT_SIZES)`，设 `ecxt_per_query_memory = es_query_cxt`、`ecxt_estate = estate`；把新上下文加入 `estate->es_exprcontexts` 链表；返回它。节点在需要时调用 `ExecAssignExprContext(estate, planstate)` 创建并配给自己的 `ps.ps_ExprContext`。

### 每行重置：`ResetExprContext`

`ExecutorRun` 的循环每处理一行（`ExecutePlan` 取到 slot 之后、或 `ExecProcNode` 之前）会调 `ResetPerTupleExprContext(estate)`：若 `estate->es_per_tuple_exprcontext` 存在（执行器通常有一个「共用的 per-tuple 上下文」），就 `MemoryContextReset(ecxt_per_tuple_memory)`。各个节点也可以在自己的 `ExecProcNode` 结束时调 `ResetExprContext(econtext)`：`econtext->ecxt_per_tuple_memory` 被重置，之前在这一行里分配的所有 `Datum`（pass-by-reference 的文本/数组等临时结果）都被释放，而 `ecxt_per_query_memory` 里长期数据（例如函数已缓存的状态）不受影响。这避免了「每行都分配临时内存、导致内存随行数增长」。

### 重扫：`ReScanExprContext`

重扫一个节点（例如嵌套循环的外层每换一行，就要重扫内层）时调 `ReScanExprContext(econtext)`：先执行 `econtext` 上注册的 shutdown callbacks（取消尚未完成的 SRF 等），再 `MemoryContextReset(ecxt_per_tuple_memory)`。这样重扫不会留下「上一次扫描中尚未取完的 SRF 状态」，也不会残留临时对象。对表达式上下文的完全清理是 `FreeExprContext(econtext, isCommit)`：先 `ShutdownExprContext(econtext, isCommit)`（若 `isCommit` 为真则运行回调，否则不 —— 错误路径下只释放内存），然后删除 per-tuple context、将 `econtext` 从 `estate->es_exprcontexts` 摘掉，再 `pfree(econtext)`。

### 释放槽位：`ExecResetTupleTable`

`ExecResetTupleTable(List *tupleTable, bool shouldFree)`：对每个 slot：
1. `ExecClearTuple(slot)` —— 调 `slot->tts_ops->release(slot)`（提示它清空内容；按具体 ops 释放资源：`BufferHeapTuple` 的 slot 会 `ReleaseBuffer(slot->tts_buffer)` 放 pin；`HeapTuple` 的 slot 若 `TTS_FLAG_SHOULDFREE` 会 `pfree(tts_tuple)`；`MinimalTuple` 类似）。
2. `ReleaseTupleDesc(slot->tts_tupleDescriptor)` 若 descriptor 引用计数由它持有（槽位释放自己对 tuple descriptor 的引用）。
3. 若 `shouldFree` 为真：`pfree(slot->tts_values)`、`pfree(slot->tts_isnull)`（这些数组若非固定）、`pfree(slot)` 对象本身；否则保留 slot 对象（用于重置表后重用）。
4. 处理完所有 slot 后 `list_free(tupleTable)`（若 shouldFree）。
在 `ExecutorEnd` 时（或 `InitPlan` 失败时）`estate->es_tupleTable` 会被以 `shouldFree=true` 重置，从而释放所有 slot；这是「pin 被放掉」的时机。节点在 `ExecEnd` 里则清空自己的槽位（`ExecClearTuple(ps_ResultTupleSlot)`）以便资源及时释放。

### `FreeExecutorState`

`FreeExecutorState(EState *estate)`：在其它上下文中调用（不能是 `es_query_cxt` 本身）。它遍历 `estate->es_exprcontexts`（若有残留的 ExprContext，调 `FreeExprContext(ec, false)` 释放）；释放 JIT 上下文（`if (estate->es_jit) jit_release_context(...)`，JIT 代码内存不在普通上下文里）；释放 partition directory（`DestroyPartitionDirectory`）；然后 `MemoryContextDelete(estate->es_query_cxt)` —— 一次性回收所有查询内存（包括 EState 自己）；`estate` 指针失效。注意：此时**不会**自动释放 tuple table 里 slot 的 buffer pin（除非之前 `ExecResetTupleTable` 已经做过），所以正常路径的 `ExecutorEnd` 会先 `ExecEndPlan` → 释放槽位，再 `FreeExecutorState`。

### 错误路径

正常路径之外，若执行中 `ereport(ERROR)`：控制不会走到 `ExecutorEnd`。此时清理由上层：
- 事务级的 `ResourceOwner`（执行器读过/写过的 buffer 若持有 pin 并登记在当前 ResourceOwner 名下，会在事务中止时被报告/释放；执行器在 `ReadBuffer` 等操作时注册）—— 释放 buffer pin 与锁。
- 内存上下文：Portal/查询的内存上下文被删除，回收工作区的内存。
不过，这种「错误路径自动清理」**不覆盖**所有资源：比如函数回调产生的资源、JIT 代码、某些缓存，仍需要代码自身的回调或显式清理。所以正确的做法不是依赖错误路径，而是让每个资源的生命周期都有明确的归属（内存上下文或显式 release）。

## 边界与常见误解


- 以为删掉 `es_query_cxt` 就释放了所有资源：不 —— 它只回收内存；buffer pin、关系锁引用、快照引用、shutdown 回调、JIT 代码等外部资源必须显式释放（`ExecResetTupleTable`、`UnregisterSnapshot`、`shutdown callbacks` 等）。
- 以为 `TupleTableSlot` 里的元组都归 slot 所有：不 —— `TTSOpsBufferHeapTuple` 的槽位指向共享缓冲区中的元组、持有 pin，slot 不「拥有」那块内存。清空时必须 `ExecClearTuple` 放 pin。
- 以为 `ExecResetTupleTable` 的 `shouldFree=false` 会泄漏 slot：不 —— 它仍清空内容、放 descriptor 引用，只是保留 slot 对象（供重用）；`shouldFree=true` 才释放 slot 对象与它的 Datum 数组。
- 以为 `ExprContext` 的 `ecxt_per_query_memory` 与 `ecxt_per_tuple_memory` 是一回事：不 —— 长期（如缓存、SRF 状态、函数数据）放前者，短期（每行产生的 Datum）放后者；每行只 reset 后者。
- 以为不重置 per-tuple context 也没关系（内存上下文最后会删）：不 —— 在返回大量行的查询里，每行分配的临时对象会持续累积（直到上下文被删），内存会随行数增长。所以必须每行重置。
- 以为重扫只是「从头再来」：不 —— 重扫要先运行 shutdown callbacks 取消尚未完成的 SRF 等状态（`ReScanExprContext`），否则会残留或重复。
- 以为 `FreeExecutorState` 可以在 `es_query_cxt` 里调用：不行 —— 它要删除 `es_query_cxt` 本身（在当前上下文里删自己）。应在父上下文中调用。
- 以为「错误路径」就不用管资源：错误路径由 ResourceOwner（pin/锁）与内存上下文删除处理一部分，但执行器的显式清理（End 路径）对正常执行仍是必需的；不是所有资源能被错误路径兜住。
- 以为 `PlanState` 是全局共享的：不 —— 每个 `Plan` 节点有自己对应的 `PlanState`，它们共享一个 `EState`（都指向它）。
- 以为 EState 里的 `es_exprcontexts` 是所有节点共用的上下文：不 —— 每个需要表达式求值的节点有自己的 `ExprContext`（在 init 时创建），列表只是用来统一清理。

## 关键取舍


- **把大部分 query-lifespan 内存统一放进一个 context，而非每个对象单独释放。** 源码事实：EState 本身也在 `es_query_cxt` 中，最终 `MemoryContextDelete` 一次回收工作数据。放弃精细逐项 free 的复杂度，代价是必须把外部资源（pin、关系锁/引用、函数 callback、JIT context）显式挂到正确 shutdown 路径，不能指望 allocator 清理它们。
- **为每个 ExprContext 单设 per-tuple context，而非将短期 Datum 结果留在 EState query context。** 这样每个 tuple 后可 reset 大量 pass-by-reference 临时结果而不触碰长寿命缓存；代价是为每个上下文增加 memory-context 元数据和 reset 操作。真实 caller 是 `ExecutorRun` 中每次根节点拉取前的 `ResetPerTupleExprContext`，它防止结果内存随着 tuple 数增长。
- **tuple table reset 将“释放资源”和“释放 slot 内存”分开。** `shouldFree=false` 仍会 clear/release 内容、放掉 descriptor 引用，但保留 slot 以便 EPQ 或节点复用；若每次只置空内容而不调 ops release，buffer-backed slot 的 pin 会泄漏。反过来每次都释放 slot 会令重用场景频繁重新分配。

- **用 per-query 内存上下文统一回收**：代码简单、不易泄漏内存；代价是外部资源（pin、关系锁、回调）必须另行显式清理（且要挂对路径）。
- **每行重置的 per-tuple 上下文**：支持长查询返回大量行而不累积内存；代价是多一层内存上下文的创建/重置开销。
- **`ExprContext` 的 shutdown 回调**：让 SRF 等「求值过程中产生的资源」可被取消/释放；代价是回调的注册与时机（commit vs error）要正确。
- **`TupleTableSlot` 的操作表抽象**：一个槽位可指向共享缓冲区里的元组（零拷贝）或自有副本；代价是释放逻辑依赖正确的 ops（清空必须走 release 才能放 pin）。
- **`ExecResetTupleTable` 区分「清空内容」与「释放对象」**：`shouldFree=false` 重用 slot、减少分配；`shouldFree=true` 是最终清理；代价是调用点要传对标志。
- **错误路径依靠 ResourceOwner 与内存上下文**：不需要在每条错误分支写清理代码；代价是「不是所有资源都能被自动回收」，某些外部资源仍需在正常路径显式释放（否则错误路径会泄漏）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/execUtils.c` | `CreateExecutorState` | 创建 query context，并在其中初始化一次 executor invocation 的 EState |
| `src/backend/executor/execUtils.c` | `FreeExecutorState` | 收尾残留表达式上下文、JIT/partition 资源并删除整个 query context |
| `src/backend/executor/execUtils.c` | `CreateExprContext` | 为节点创建 query-lifespan ExprContext 与独立 per-tuple workspace，并登记给 EState |
| `src/backend/executor/execUtils.c` | `FreeExprContext` | 执行 shutdown callback、释放 per-tuple context 并从 EState 脱链 |
| `src/backend/executor/execTuples.c` | `ExecResetTupleTable` | 逐 slot 清理数据、pin 与 descriptor，可选择保留或销毁 slot 本身 |
| `src/backend/executor/execMain.c` | `ExecutePlan` | 每次输出 tuple 拉取前 reset per-tuple expression context |

- `src/backend/executor/execUtils.c`：`CreateExecutorState`、`FreeExecutorState`、`CreateExprContext`、`FreeExprContext`、`ResetExprContext`、`ReScanExprContext`、`ExecAssignExprContext`、`RegisterExprContextCallback`。
- `src/backend/executor/execTuples.c`：`ExecCreateTupleTable`、`ExecResetTupleTable`、`ExecInitResultslot`、`ExecClearTuple`（内联于 execTuples 头/文件）。
- `src/backend/executor/execMain.c`：`ExecutorStart`、`ExecutorRun`、`ExecutorEnd`（对 EState/tuple table 的使用与清理）。
- `src/include/executor/executor.h`：`EState`、`ExprContext`、`PlanState` 等定义。
- `src/include/executor/tuptable.h`：`TupleTableSlot`、`TupleTableSlotOps`、`ExecClearTuple`。

- `src/backend/executor/execUtils.c`：`CreateExecutorState`、`FreeExecutorState`、`CreateExprContext`、`FreeExprContext`、`ResetExprContext`、`ReScanExprContext`、`ExecAssignExprContext`、`RegisterExprContextCallback`。
- `src/backend/executor/execTuples.c`：`ExecCreateTupleTable`、`ExecResetTupleTable`、`ExecInitResultSlot`、`ExecClearTuple`。
- `src/backend/executor/execMain.c`：`ExecutorStart`、`ExecutorRun`、`ExecutorEnd`（对 EState/tuple table 的使用与清理）。
- `src/include/executor/executor.h`：`EState`、`ExprContext`、`PlanState` 等定义。
- `src/include/executor/tuptable.h`：`TupleTableSlot`、`TupleTableSlotOps`、`ExecClearTuple`。

## 与主核 / AI 的关系


暂无直接对应。设计查询执行状态时应把 query context 与 per-tuple 临时结果分开，并为 buffer pin、descriptor 引用等非内存资源定义显式 release 路径。

执行状态与资源生命周期的模式对任何「有大量临时对象和外部资源的长任务」都有参考价值：把内存按作用域分批回收（上下文），把外部资源显式登记与释放（所有者/回调），并按更短的作用域（每行）重置临时区。这里的关键经验是「搞清楚哪些东西属于内存、哪些属于资源」；混淆两者，要么泄漏，要么为了释放而写出容易出错的逐项清理。

## 参考


- [PostgreSQL 官方源码：EState 与 ExprContext 管理](https://github.com/postgres/postgres/blob/master/src/backend/executor/execUtils.c) —— 支撑上下文分层、重扫 callback 与释放顺序
- [PostgreSQL 官方源码：TupleTableSlot 资源重置](https://github.com/postgres/postgres/blob/master/src/backend/executor/execTuples.c) —— 支撑 slot 内容释放与 descriptor 引用处理
- [PostgreSQL 官方源码：EState/ExprContext 结构](https://github.com/postgres/postgres/blob/master/src/include/nodes/execnodes.h) —— 支撑运行状态与 tuple/param 上下文字段

- [PostgreSQL 源码：execUtils.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execUtils.c)
- [PostgreSQL 源码：execTuples.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execTuples.c)
- [PostgreSQL 源码：executor.h](https://github.com/postgres/postgres/blob/master/src/include/executor/executor.h)
- [PostgreSQL 源码：tuptable.h](https://github.com/postgres/postgres/blob/master/src/include/executor/tuptable.h)

