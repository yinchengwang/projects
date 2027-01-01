---
project: postgres
feature: sort-and-materialization
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeSort.c
    symbols: [ExecSort, ExecInitSort]
  - path: src/backend/executor/nodeIncrementalSort.c
    symbols: [ExecIncrementalSort]
  - path: src/backend/executor/nodeMaterial.c
    symbols: [ExecMaterial, ExecMaterialMarkPos]
---

# 排序与物化节点

<figure class="wiki-viz" data-viz="postgres-f10-sort-and-materialization" data-kind="flow-chart" data-title="排序与物化节点：Sort、IncrementalSort、Material 与 Memoize"></figure>

## 一句话职责


Sort 与 IncrementalSort 把子计划元组组织为所需顺序，Material 则缓存元组流以支持回退、重扫或标记恢复。

`Sort` 用 `ExecInitSort` 按 eflags 定 `randomAccess`/`bounded`、`ExecSort` 在首次调用时把 child 的元组逐个 `tuplesort_puttupleslot` 后 `tuplesort_performsort`，之后只从结果取（并吸收 child 的回退需求）；`IncrementalSort` 以 LOAD/READ × FULL/PREFIX 四阶段状态机在「整块 fullsort」与「按前缀组 prefixsort」间切换（先收集至少 32 条做判断，`group_pivot` 处理边界）；`Material` 用惰性 tuplestore 缓存顺序输出（到 store 末尾才向 child 继续读），并支持 mark/restore/rescan 的回读；`Memoize` 则按参数键缓存子计划结果（LRU、不 spill）。

## 先讲个场景


执行器数据流里有两类「通用服务节点」，它们不改变行，只是改变**行流过来的方式**：
- **Sort**（`Sort` 节点）：把 child 送来的所有元组先读进 `tuplesort`（一个排序引擎，可能在内存、也可能外部排序），排好后按方向逐个取出。它阻塞：第一个结果返回之前，必须读完所有输入。好处是输出严格有序，并且它把「可回退、可从后往前读、可 mark/restore」这些能力集中在「排序结果」上 —— child 本身不需要支持这些（节点在初始化时把这些 eflags 从 child 的 eflags 里屏蔽掉）。
- **IncrementalSort**（增量排序）：如果 child 已经按某个「前缀」有序（例如索引给了 `ORDER BY a`，而查询要 `ORDER BY a, b`），那么只需在「每个相同的 a 组内」对 `b` 排序。它不是「全排」也不是「每组都排」：初始化时先收集至少 32 条（`DEFAULT_MIN_GROUP_SIZE`）来避免为太小的组反复启动排序；根据样本判断组的大小，大组用「前缀组内排序」（`prefixsort_state` 只排剩余键），否则整批 fullsort。这两种排序模式用一个状态机（LOAD/READ × FULL/PREFIX）交替推进。
- **Material**（物化）：把 child 的输出缓存在 `tuplestore` 里，供「回退、重扫、mark/restore」使用。它是**惰性**的：顺序向前时，游标到了缓存末尾才向 child 要下一行并把它存起来；只有反向读、重扫、mark/restore 才从 store 里回读。这样「只能前向、不能重扫」的 child 也能被套进需要这些能力的执行计划。
还有 **Memoize**（参数键的哈希缓存）：它和 Material 名字相近但用途不同 —— Memoize 按「参数值」缓存子计划的结果（参数相同的重复调用直接回放），容量不够时用 LRU 驱逐、**不写临时文件**；Material 则按顺序缓存整个流。规划器决定是否插入这些节点；节点只负责执行。
这一页讲：`ExecInitSort` 对 `randomAccess`/`bounded` 的判断与 `ExecSort` 的「填满 → 排序 → 取数」、`IncrementalSort` 的四个阶段与组判断、`ExecMaterial` 的惰性缓存与 mark/restore/rescan 的回读、以及 `Memoize` 的对照。

## 数据结构长什么样


### `SortState`

`SortState` 继承公共的 `SortState` 头（`nodeSort.h`）：`sort_Done`（是否已完成排序）、`bounded`（是否是「有界的 top-N 排序」）、`bound`（要保留多少行）、`randomAccess`（需要随机访问 → 支持 backward/mark/rewind）、`tuplesortstate *tuplesortstate`（排序引擎的状态，可能是内存/外部排序）、`sort_slot`（排序结果的槽位），还有 `sort_columns`（排序列信息）等。`ExecInitSort` 根据 `eflags` 设置 `randomAccess`，并把 `eflags` 里 `EXEC_FLAG_REWIND`/`BACKWARD`/`MARK` 位从 child 的 `eflags` 中清除（Sort 自己实现这些能力）。`bounded`/`bound` 来自计划（有 LIMIT 时，只保留最小的 N 个）。

### `IncrementalSortState`

`IncrementalSortState` 有：`status`（一个枚举：`INCSORT_LOADFULLSORT`、`INCSORT_READFULLSORT`、`INCSORT_LOADPREFIXSORT`、`INCSORT_READPREFIXSORT`）、`sort_Done`、`bounded`/`bound`、`incsort_info`（`IncrementalSortInfo`：每列的比较函数、方向、nulls first 等，`presortedCols` 是前缀列数）、`fullsort_state`/`prefixsort_state`（两个 `Tuplesortstate *`：整块排序与组内排序）、`groups`（组的信息：`group_pivot` 等）、`nTuples`、`nGroups`、`groups_with_duplicates`、`tuplesortstate`（当前使用的），以及 instrumentation 信息。`DEFAULT_MIN_GROUP_SIZE` 是源码里的常量（32），作为「先收集多少条才判断组大小」的门槛。

### `MaterialState` 与 tuplestore

`MaterialState` 继承 `ScanState`，有：`eflags`（该节点的执行标志）、`tuplestorestate *tuplestorestate`、`tuplestorestate` 的 read pointer、`eof`（store 是否已经读到 child 的末尾）等。`tuplestorestate` 是 `tuplestore` 的句柄：支持 `tuplestore_puttupleslot`（存一行）、`tuplestore_gettupleslot`（按指针取一行）、`tuplestore_rescan`（重扫）、`tuplestore_copy_read_pointer`（在 read pointer 0 与 mark pointer 1 之间复制）、`tuplestore_trim`（丢掉不再需要的行）等。若 `EXEC_FLAG_MARK` 被要求，会分配第二个 read pointer 供 mark 用。

### 排序状态里「键」与「结果」的两层

`Tuplesortstate`（tuplesort 的内部状态）保存的是排序引擎需要的一切：排序键（`SortSupport` 数组：每列的比较函数、排序规则、方向、null 顺序）、输入元组（内存数组或磁盘上的 run 文件）、归并状态、`bounded` 的堆。Sort 节点本身的状态（`SortState`）更像一个「控制器」：`sort_Done`（是否已排序完成）、`tuplesortstate`（引擎句柄）、`randomAccess` 与 `bound`（传给引擎的选项）、`sort_slot`（取结果用的槽位）。「键」在 `ExecInitSort` 时由计划的 `sortColIdx`/`sortOperators`/`sortCollations`/`sortNullsFirst` 构造为 `SortSupport`，传给 `tuplesort_begin_heap`。

### `IncrementalSort` 的组数据：`groups`、`presortedCols`

`IncrementalSortState` 的「组」信息是一个按前缀键比较的队列：它记录当前组的边界（`group_pivot` 是「跨批边界的第一条下一组元组」—— 放在这里以免在切换模式时丢掉）。`presortedCols` 是「前几列已由 child 保证有序」的列数；整块排序（fullsort）用全部键（`incsort_info` 的所有列），组内排序（prefixsort）只比较从 `presortedCols` 起的后缀列（用同一个 `incsort_info` 但跳过前 `presortedCols` 列）。`fullsort_state` 与 `prefixsort_state` 是两个独立的 `Tuplesortstate`，各自可 `reset` 复用，且每个批次的排序都有单独 instrumentation（`InstrStartNode`/`InstrStopNode` 的给定 node id）。此外还有 `nTuples`（读入多少）、`nGroups`（看到多少组）、`groups_with_duplicates` 等统计，用于决定「用哪种模式」。

### `Material` 与 `Memoize` 的缓存结构

`MaterialState` 的核心是 `tuplestorestate`：它支持多个 read pointer（活动读指针 0 与 `mark` 指针 1），`EXEC_FLAG_MARK` 时分配第二个；`eof` 记录「store 已经读到 child 的末尾没有」。`tuplestore` 自身在内存超过上限（`work_mem`）时会写到临时文件（`tuplestore` 的「溢出到磁带」策略），所以 Material 的缓存也是「有限内存 + 可溢写」。

`MemoizeState` 的核心是一张哈希表（`MemoizeEntry` 链）：key 是参数值的元组（`MemoizeKey`），每个 entry 有它自己的一段 results（一个 `tuplestore`）、状态（READY/COMPLETE/INCOMPLETE/ERROR/BYPASS）、LRU 链位置、命中/未命中计数等。`memoize_mem_limit`（或 `work_mem`）限制缓存总内存；满了就驱逐 LRU。与 Material 的顺序缓存不同，Memoize 的「缓存键」是参数值，所以它只能用于参数化内侧（对同一参数值的重复调用）。

## 机制是什么



`Sort` 节点负责把 child 元组完整交给 `tuplesort` 后再按执行方向读出；它定义执行器何时初始化、填充、完成和重扫排序状态，不负责外部排序的 run 生成与归并算法。`IncrementalSort` 假设 child 已有排序键前缀，只对同一前缀组内未排序后缀排序，并以混合状态机平衡小组启动开销与大组排序成本。

`Material` 采用惰性 tuplestore：顺序向前且游标到达缓存末尾时继续从 child 读取并缓存；只有回退、重扫或 mark/restore 需求出现时才从 store 回读。它不计算排序键，也不选择算法或分配永久结果集；超内存缓存的存储策略由 tuplestore 承接。`Memoize` 虽在本组范围里是相关执行状态，但采用参数键 hash cache/LRU、容量不足驱逐且不 spill；本页将它与 Material 的顺序缓存区分。

这些节点的共同主题是「**改变流的时序**」：Sort 把无序的流排成有序（阻塞）；IncrementalSort 利用已有的前缀顺序减少重排；Material 让一个只能向前的流变得可回退/可重读；Memoize 让同一参数值的重复调用可以复用结果。它们本身不改变行集合，但改变了「行什么时候以什么顺序、被读几次」—— 因此它们需要管理额外的状态（排序结果、缓存），并且都有「内存预算」的问题（tuplesort 的 work_mem、tuplestore 的溢出到磁盘、Memoize 的 LRU）。

这些节点的共同主题是「**改变流的时序**」：Sort 把无序的流排成有序（阻塞）；IncrementalSort 利用已有的前缀顺序减少重排；Material 让一个只能向前的流变得可回退/可重读；Memoize 让同一参数值的重复调用可以复用结果。它们本身不改变行集合，但改变了「行什么时候以什么顺序、被读几次」—— 因此它们需要管理额外的状态（排序结果、缓存），并且都有「内存预算」的问题（tuplesort 的 work_mem、tuplestore 的溢出到磁盘、Memoize 的 LRU）。

这些节点还有一个共同的「控制维度」：**方向与能力**。执行器有一个 `es_direction`（Forward/Backward）和一个 `eflags`（REWIND/BACKWARD/MARK/EXPLAIN_ONLY 等）。Sort 把「回退能力」吸收到自己身上（`randomAccess`），Material 用 tuplestore 的指针提供回退与 mark/restore —— 于是 plan 的上面（如嵌套循环的内侧、Merge Join 的 inner）可以要求这些能力，而不用让扫描节点本身支持。反过来，如果上层没要求这些能力（`eflags` 里没有），Sort 就不需要分配额外的内存（不 `randomAccess`）、Material 可以不缓存（`eflags == 0` 时不建 store）。

## 怎么实现的



1. `ExecInitSort` 由 eflags 决定 `randomAccess`：若调用方可能 rewind/backward/mark，就要求随机访问输出；同时屏蔽传给 child 的这些标记，因为 Sort 会替 child 吸收回退需求。单列单键可走 Datum sort，其余 tuple sort。
2. `ExecSort` 首次调用把 child 强制设为 forward，按 Datum 或 tuple 逐个送入 `tuplesort_putdatum/tuplesort_puttupleslot`，结束时 `tuplesort_performsort` 并恢复原方向；`sort_Done` 置位后每次调用只从 tuplesort 取一个 slot。bounded 与 randomAccess 选项由节点状态传给排序实现。
3. IncrementalSort 状态有 `INCSORT_LOADFULLSORT/READFULLSORT/LOADPREFIXSORT/READPREFIXSORT` 等阶段。初始 fullsort 先累积至少 `DEFAULT_MIN_GROUP_SIZE`（源码常量 32）条，不在小样本上反复比较前缀；随后识别相同 presorted prefix 的组，组内用 `prefixsort_state` 只排剩余 key。若预读样本足以认为较大组用 prefix sort 划算，就切换，否则对收集的批次按全部 key fullsort。
4. 切换模式时 `group_pivot` 暂存跨批边界的第一条下一组 tuple，避免消费一次就丢失；`fullsort_state` 和 `prefixsort_state` 复用并 reset，每个批次完成时记录独立 instrumentation。bounded LIMIT 会把剩余 bound 传入 tuplesort，并相应调低需要探测的最小组规模。
5. `ExecMaterial` 在首次执行且 `eflags != 0` 时按需创建 `tuplestore_begin_heap`；`EXEC_FLAG_MARK` 会分配第二 read pointer。到 store EOF 时才调用 child，把 child slot 存入 store 后返回；反向读则从 store 读取，不会重新向前 child 拉取。
6. `ExecMaterialMarkPos` 把活动 read pointer 0 复制到 mark pointer 1，并尝试 `tuplestore_trim`；`ExecMaterialRestrPos` 反向复制 mark 到 active。`ExecReScanMaterial` 若 child 参数没变且 store 支持 rewind，可直接 `tuplestore_rescan`；child `chgParam` 改变或未请求 rewind 时清空旧 store、重扫并重新物化。
7. 对照 Memoize，`nodeMemoize.c` 中 cache key 命中回放对应参数结果，未命中执行 child 并记录结果；缓存填满时 LRU 驱逐而非写临时文件。半途未读完的条目默认不完整，semi/unique caller 可通过 single-row 标记使其提前完整；单次 scan 本身无法再容纳新 tuple 时该 entry 转 bypass，下一次 rescan 才重新尝试缓存。

实现上，这些节点有一个共同模式：**首次调用做一次性的「填充」，之后只做「取数」**。Sort 在首次调用时完成「读入全部 → 排序」，之后是 `tuplesort_gettupleslot`；Material 首次创建 tuplestore，之后每次按需「从 store 或 child 取」；IncrementalSort 在首次以及各阶段切换时做不同的「填/排」，读取阶段只是取。这样它们能适应执行器的「拉取」模型：第一次 `ExecProcNode` 可能耗时很长（阻塞），之后每次很快。

另外，「方向」与「可回退」的处理也很有意思：`eflags`（REWIND/BACKWARD/MARK）沿树向下传递，节点可以「吸收」它（Sort 的 `randomAccess`、Material 的 tuplestore 指针）或「透传」。Sort 在 `ExecInitSort` 里把这些位从 child 的 eflags 去掉 —— 这是「能力集中」的实现方式。

实现上，这些节点有一个共同模式：**首次调用做一次性的「填充」，之后只做「取数」**。Sort 在首次调用时完成「读入全部 → 排序」，之后是 `tuplesort_gettupleslot`；Material 首次创建 tuplestore，之后每次按需「从 store 或 child 取」；IncrementalSort 在首次以及各阶段切换时做不同的「填/排」，读取阶段只是取。这样它们能适应执行器的「拉取」模型：第一次 `ExecProcNode` 可能耗时很长（阻塞），之后每次很快。

另外，「方向」与「可回退」的处理也很有意思：`eflags`（REWIND/BACKWARD/MARK）沿树向下传递，节点可以「吸收」它（Sort 的 `randomAccess`、Material 的 tuplestore 指针）或「透传」。Sort 在 `ExecInitSort` 里把这些位从 child 的 eflags 去掉 —— 这是「能力集中」的实现方式。

实现上，这些节点都用「一个枚举状态 + 一个首次/每次的分支」来驱动：Sort 的 `sort_Done`；IncrementalSort 的 `status`（四阶段）；Material 的 `eof` 与方向；Memoize 的 `mstatus`。每次 `ExecProcNode` 被调用时，按当前状态推进（可能读 child、可能从缓存取、可能返回 NULL）—— 与连接的「状态机」形式相同，只是状态更少。

「内存预算」通过几个参数传递：tuplesort 用 `work_mem`（与 `randomAccess`/`bounded` 选项）；tuplestore 有内存上限并会溢出到临时文件；Memoize 有自己的 `memoize_mem_limit`/条目数限制并用 LRU 驱逐。这些参数来自 GUC（`work_mem`、`enable_memoize` 等）与计划。

## 一次操作里数据怎么变


### `ExecSort` 的「填满—排序—取数」

`ExecSort(SortState *node)`：
1. 若 `node->sort_Done` 为假（还没排序）：
   - 先把 `estate->es_direction` 临时强制设为 `ForwardScanDirection`（读取 child 的一侧）。
   - 若 `tuplesortstate == NULL`：`tuplesort_begin_heap(...)`（或对单列 Datum 排序的 `tuplesort_begin_datum`），参数包括：排序键的个数、每列的 `SortSupport`（比较函数、排序规则等）、`randomAccess`、`bounded`、`bound`、`workMem` 等。
   - 循环：`slot = ExecProcNode(child)`；为空结束；否则 `tuplesort_puttupleslot(tuplesortstate, slot)`（或 `tuplesort_putdatum`）。（`bounded` 时 tuplesort 只保存最好的 N 个。）
   - `tuplesort_performsort(tuplesortstate)`：完成排序（若数据超过内存，这里会做外部排序/归并）。
   - 设 `sort_Done = true`，恢复原来的方向。
2. 现在从排好的结果中取数：`tuplesort_gettupleslot(tuplesortstate, direction, node->ss_ScanTupleSlot, ...)`（或者 `tuplesort_getdatum` 对 Datum）。有值返回该槽位，没有返回 NULL。
此后每次 `ExecProcNode` 只调用第 2 步。
`ExecReScanSort`：如果 `tuplesortstate` 存在，`tuplesort_rescan`（把 read pointer 移回开头，方向按需要）；否则 `sort_Done = false`（下次会重新填）。`ExecEndSort`：`tuplesort_end`，释放。

### `ExecIncrementalSort`

`ExecIncrementalSort` 用一个状态机在两种模式之间交替：
- 开始：`INCSORT_LOADFULLSORT` —— 读入 child 的元组到「整块排序」的收集里，直到达到 `DEFAULT_MIN_GROUP_SIZE`（32）条或 child 结束；然后进入 `READFULLSORT` 之前还判断：这些组的规模是否值得改用 prefix sorting（看 `groups` 的统计）；若值得，切换。
- `INCSORT_READFULLSORT`：把已收集的这批按「全部 key」fullsort（`fullsort_state`），逐条输出。
- `INCSORT_LOADPREFIXSORT`：读入同一前缀组的更多行；组内只要按剩余键排序（`presortedCols` 列不加比较）。
- `INCSORT_READPREFIXSORT`：对当前组用 `prefixsort_state` 排序、逐条输出；组结束（前缀键变化）→ 存下一条作为下一组的开始（`group_pivot` 处理跨批边界）→ 再按需切换。
- `bounded`：若查询有 LIMIT，已收集的 `bound` 用完后可提前结束。
这一状态机的目的是「不要为了小样本/小组付出整块排序的代价，也不要为了超大组付出全部重排的代价」。细节：`fullsort_state` 与 `prefixsort_state` 是各自独立的 `Tuplesortstate`，每次用完后 reset 复用；每个批次有独立的 instrumentation。

### `ExecMaterial`

`ExecMaterial(MaterialState *node)`：
- 如果 `node->eflags != 0` 且 `tuplestorestate == NULL`：创建 tuplestore（`tuplestore_begin_heap(false, false, work_mem)`）。
- 若当前方向是向前：
  - 先尝试从 store 取：`tuplestore_gettupleslot(store, true, false, slot)`（取「当前 read pointer 处」的一行并前进）；若成功 → 返回该槽位（这是此前已缓存的行）。
  - 若取不到（到 store 末尾）且 `eof` 还没到：`slot = ExecProcNode(child)`；若为空 → 设 `eof = true`，返回 NULL；否则 `tuplestore_puttupleslot(store, slot)`（把这一行存进 store，read pointer 随之推进）并返回 slot。
- 若方向是反向：只从 store 读（不能向 child 要）：`tuplestore_gettupleslot(store, false, true, slot)`；有就返回，没有则 NULL。
(实际实现里用 `tuplestore_gettupleslot` 的 eof 标志与 `node->eof`、`node->eflags` 等判断；「顺序向前读、到达末尾时才向 child 继续」就是惰性。)
`ExecMaterialMarkPos`：`tuplestore_copy_read_pointer(store, 0, 1)`（把活动 read pointer 复制给 mark pointer），并尝试 `tuplestore_trim`（丢掉 mark 之前的旧行）；`ExecMaterialRestrPos`：`tuplestore_copy_read_pointer(store, 1, 0)`（从 mark 恢复到活动）。
`ExecReScanMaterial`：若 `node->chgParam == NULL` 且 store 支持 rewind → `tuplestore_rescan(store)`；否则清空 store、`ExecReScan(child)` 并重新物化（`eof = false`）。

### `Memoize` 的对照

`ExecMemoize(MemoizeState *node)`：对当前（参数化的）参数值求出 `cache key`（参数元组）；在哈希表（`MemoizeEntry` 链）里查找：命中 → 从该 entry 的 `results`（tuplestore）回放结果；未命中 → 执行 child 并把结果逐条存进 entry 的 tuplestore；缓存满（超过 `memoize_mem_limit`/条目容量）→ LRU 驱逐最久未用的 entry（**不写临时文件**）。半途未读完的 entry 默认「不完整」（incomplete），SEMI/unique 的调用者可用 `single-row` 标记使其提前完整；若一次扫描无法再容纳新元组，该 entry 进入 bypass（本次不缓存），下次重扫再试。与 Material 的顺序缓存（整条流、可在流上回退）不同，Memoize 是「按参数值」缓存子计划的输出（不同参数值各自一段结果）。

## 边界与常见误解


- 以为 Sort 会实现排序算法：不 —— 排序（内存/外部）由 tuplesort 引擎完成；Sort 节点只负责「何时喂、何时取、如何重扫」。
- 以为 Sort 可以流式输出：不 —— 第一个结果之前要读完（或 bounded 时只要读到 top-N 足够结束）整批输入；排序的结果要等全部/足够多的输入。
- 以为 Sort 的子节点必须支持回退/backward：不 —— Sort 自己处理这些能力（`randomAccess`），并在 eflags 中把 REWIND/BACKWARD/MARK 从 child 去掉。
- 以为 `IncrementalSort` 总是比 Sort 快：不 —— 它依赖 child 已按前缀有序；若前缀组都很小，它的「先收集 32 条 + 切换」开销可能让「整块排序」更合适，所以它按样本的大小决定用哪种。
- 以为 `DEFAULT_MIN_GROUP_SIZE` 是「每组至少这么多」：不 —— 它是「先收集多少条才开始判断组规模」的门槛（避免对小样本反复排序）。
- 以为 `Material` 会一开始就把 child 全读完：不 —— 它是惰性的：向前读到 store 末尾时才继续向 child 要；只有回退/mark/restore/重扫才回读。
- 以为 `Material` 会把所有行复制一份并永远保留：不 —— 它在 child 输出时逐行存；重扫时可能直接 `tuplestore_rescan`（若 child 可 rewind 且参数没变），或在清空后重新物化。
- 以为 `Material` 与 `Memoize` 是一回事：不 —— Material 顺序缓存「流的已读部分」；Memoize 按参数值缓存子计划的结果（哈希键、LRU、不 spill）。
- 以为 `Memoize` 会 spill 到磁盘：不 —— 容量不足时 LRU 驱逐（不写临时文件）；未读完的条目默认不完整。
- 以为「排序节点能保证所有方向都可用」：不 —— 只有 `randomAccess` 为真（eflags 里有相关标志）时才为 backward/mark/rewind 分配资源；否则只能向前。

## 关键取舍


- 源码事实：Sort 把 backward/mark/rewind 能力集中在排序结果上，child 不必支持这些能力；代价是第一次返回前需消费全部 child 元组并完成排序。若流式排序边读边出，不能保证后续更小键值不破坏已输出顺序。
- 源码事实：IncrementalSort 对小组先使用 fullsort 再决定是否按前缀分组；源码以 `DEFAULT_MIN_GROUP_SIZE` 过滤过多微小 group sort 的开销。全部输入统一做整表 Sort 会失去早期返回和局部内存优势；无条件给每组单独 sort 又可能让许多小组启动开销高于排序本身。
- 源码事实：Material 只在游标回读时使用已缓存数据，在纯 forward-only 情况下可不创建 tuplestore；需要反向/mark 才物化并维护 read pointer。始终物化会增加内存/临时文件写入，而从不物化则不能满足 rescan/restore。
- 源码事实：Memoize 的策略与 Material 不同，缓存用完时驱逐 LRU，不把旧参数结果写磁盘；若当前填充 entry 本身超预算，则丢弃它并进入 bypass。源码注释指出这是为了避免没有可驱逐空间时继续保存无收益数据，代价是该参数后续重复出现仍要重新执行 child。

- **Sort 阻塞但换有序**：输出严格有序、可随机访问；代价是必须读完（或足够）输入，首个结果延迟高。
- **Sort 吸收回退能力**：child 不必支持 backward/mark/rewind；代价是 Sort 要 `randomAccess` 的额外内存/时间。
- **`bounded` 排序**：有 LIMIT 时只保留最小的 N 个，内存/时间更省；代价是只有「只需要前 N 个」的情形（不能用于要全部的结果）。
- **IncrementalSort 的样本门槛（32）**：避免为小样本反复比较前缀；代价是「先收集」有启动延迟，且对「小组」它回退到整块 fullsort。
- **IncrementalSort 的模式切换**：既能处理大组（只排后缀），也能处理小组（整块排）；代价是实现复杂（状态机、group_pivot、两个 tuplesort 状态的复用）。
- **Material 惰性缓存**：不预读全部，省内存/启动快；代价是回退/重扫时才需要回读（若早期就回退，store 还没存到那里会无法回退到未来 —— 实际上回退只允许到已读过的位置）。
- **Memoize 用 LRU 不 spill**：实现简单、不占磁盘；代价是缓存满时丢失结果（被驱逐的条目下次要重算）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeSort.c` | `ExecSort` | 首次填充并完成排序，之后按方向逐项读取结果 |
| `src/backend/executor/nodeSort.c` | `ExecInitSort` | 根据调用方 eflags 配置随机访问能力并约束 child 的执行标记 |
| `src/backend/executor/nodeIncrementalSort.c` | `ExecIncrementalSort` | 在 fullsort 与 prefix-group sort 间切换并逐批输出 |
| `src/backend/executor/nodeMaterial.c` | `ExecMaterial` | 在 child EOF 边界惰性写入 tuplestore 并提供重读结果 |
| `src/backend/executor/nodeMaterial.c` | `ExecMaterialMarkPos` | 保存活动读指针位置并尝试回收 mark 之前的存储 |

- `src/backend/executor/nodeSort.c`：`ExecInitSort`、`ExecSort`、`ExecReScanSort`、`ExecEndSort`。
- `src/backend/executor/nodeIncrementalSort.c`：`ExecInitIncrementalSort`、`ExecIncrementalSort`、`ExecReScanIncrementalSort`。
- `src/backend/executor/nodeMaterial.c`：`ExecInitMaterial`、`ExecMaterial`、`ExecMaterialMarkPos`、`ExecMaterialRestrPos`、`ExecReScanMaterial`。
- `src/backend/executor/nodeMemoize.c`：`ExecInitMemoize`、`ExecMemoize`、`ExecMemoizeMarkPos`、`ExecMemoizeRestrPos`、`ExecReScanMemoize`。
- `src/backend/utils/sort/tuplesort.c`：`tuplesort_begin_heap`、`tuplesort_puttupleslot`、`tuplesort_performsort`、`tuplesort_gettupleslot`、`tuplesort_rescan`。
- `src/backend/utils/sort/tuplestore.c`：`tuplestore_begin_heap`、`tuplestore_puttupleslot`、`tuplestore_gettupleslot`、`tuplestore_rescan`、`tuplestore_copy_read_pointer`。
- `src/include/executor/nodeSort.h`、`nodeIncrementalSort.h`、`nodeMaterial.h`、`nodeMemoize.h`。

- `src/backend/executor/nodeSort.c`：`ExecInitSort`、`ExecSort`、`ExecReScanSort`、`ExecEndSort`。
- `src/backend/executor/nodeIncrementalSort.c`：`ExecInitIncrementalSort`、`ExecIncrementalSort`、`ExecReScanIncrementalSort`。
- `src/backend/executor/nodeMaterial.c`：`ExecInitMaterial`、`ExecMaterial`、`ExecMaterialMarkPos`、`ExecMaterialRestrPos`、`ExecReScanMaterial`。
- `src/backend/executor/nodeMemoize.c`：`ExecInitMemoize`、`ExecMemoize`、`ExecMemoizeMarkPos`、`ExecMemoizeRestrPos`、`ExecReScanMemoize`。
- `src/backend/utils/sort/tuplesort.c`：`tuplesort_begin_heap`、`tuplesort_puttupleslot`、`tuplesort_performsort`、`tuplesort_gettupleslot`、`tuplesort_rescan`。
- `src/backend/utils/sort/tuplestore.c`：`tuplestore_begin_heap`、`tuplestore_puttupleslot`、`tuplestore_gettupleslot`、`tuplestore_rescan`、`tuplestore_copy_read_pointer`。
- `src/include/executor/nodeSort.h`、`nodeIncrementalSort.h`、`nodeMaterial.h`、`nodeMemoize.h`。

## 参考


- [PostgreSQL 文档：排序输出](https://www.postgresql.org/docs/current/queries-order.html) —— 说明查询排序结果语义。
- [PostgreSQL 文档：EXPLAIN 与执行计划节点](https://www.postgresql.org/docs/current/using-explain.html) —— 介绍 Sort、Materialize 等执行计划节点。
- [PostgreSQL 官方源码：Sort 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSort.c) —— 支撑节点初始化、child 读取及排序结果输出流程。
- [PostgreSQL 官方源码：IncrementalSort 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeIncrementalSort.c) —— 支撑 fullsort/prefixsort 状态切换。
- [PostgreSQL 官方源码：Material 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMaterial.c) —— 支撑 tuplestore 惰性填充与位置标记。
- [PostgreSQL 官方源码：Memoize 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMemoize.c) —— 支撑参数缓存、LRU 驱逐与 bypass 语义。

- [PostgreSQL 源码：nodeSort.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSort.c)
- [PostgreSQL 源码：nodeIncrementalSort.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeIncrementalSort.c)
- [PostgreSQL 源码：nodeMaterial.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMaterial.c)
- [PostgreSQL 源码：nodeMemoize.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMemoize.c)
- [PostgreSQL 文档：EXPLAIN 中的 Sort Method](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系


暂无直接对应。主核可区分“顺序重读的 Material”“有序组织的 Sort”和“按参数复用的 Memoize”，避免把三类缓存统一成不区分访问模式的存储层。

Sort/IncrementalSort/Material/Memoize 都是「把流的时序与复用方式改写」的算子：阻塞排序以延迟换有序；增量排序利用部分有序；物化以内存换可回退；缓存以内存换取同一参数重复调用的复用。它们的取舍（延迟 vs 吞吐、内存 vs 重算、缓存 vs 溢写）在任何「流水线/批处理」系统中都存在 —— 这也是执行器设计里最像「系统调度」的一部分。

