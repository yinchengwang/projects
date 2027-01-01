---
project: postgres
feature: tuplesort
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/sort/tuplesort.c
    symbols: [tuplesort_begin_common, tuplesort_performsort, tuplesort_gettuple_common]
  - path: src/backend/utils/sort/tuplesortvariants.c
    symbols: [tuplesort_begin_heap]
---

# 元组外部排序

<figure class="wiki-viz" data-viz="postgres-h03-tuplesort" data-kind="flow-chart" data-title="元组外部排序 tuplesort"></figure>

## 一句话职责


tuplesort 把一批元组在内存内排好序，内存不足时生成有序 run 落到逻辑磁带并做多路归并，再按需逐条取回。

讲 tuplesort 排序引擎：内存排序、workMem 记账、run 写磁带、多路归并与取数，以及各排序变体的回调。

## 先讲个场景



`ORDER BY`、`GROUP BY`（排序分组）、`DISTINCT`、`CREATE INDEX`、`MERGE JOIN` 都需要把一批数据排好序。数据可能很小（几十行，放得进内存），也可能很大（几千万行，内存根本装不下）。PostgreSQL 用同一个组件处理这两种情况：**tuplesort**。它藏在 Sort 节点、聚合节点、建索引等很多地方，向下依赖「逻辑磁带」来写临时文件，向上通过 `SortSupport` 的比较器理解「怎样算 A < B」。

tuplesort 的核心思路是外部排序：先把能装进 `work_mem` 的元组读进内存数组，排好序之后如果还有更多输入，就把这一批写成一个**有序段**（run）落到临时文件上；这些 run 一个个产生，最后用**多路归并**（一个堆维持每个 run 的当前最小元组）把它们合并成一个有序流。若调用者要求随机访问（比如要能回退或倒着读，`Material` 的 mark/restore 或某些连接），最后的结果必须**物化**成一个可重读的 run；否则可以在最后一遍归并里边归并边吐元组，省掉一次写盘读盘。

本页讲的是 tuplesort 这层：状态与阶段、变体回调、内存记账、run 生成与归并、取数。逻辑磁带（临时文件怎么组织与预读）是另一页；比较器（SortSupport）的语义、以及执行器何时选用排序，也各有归属。

## 数据结构长什么样



### `Tuplesortstate` 的字段与阶段

tuplesort 的状态是一个很大的结构（`Tuplesortstate`，在 `tuplesort.c` 里的私有定义，外部只看到 `Tuplesortstate *`）。关键字段分成几组：**阶段** `status`（`TSS_INITIAL` 还在内存累积；`TSS_BUILDRUNS` 已经写出过 run、正在继续累积并写更多 run；`TSS_SORTEDINMEM` 内存结果已排好序；`TSS_SORTEDONTAPE` 结果已物化在磁带上；`TSS_FINALMERGE` 正在做最终归并）；**内存** `memtuples`（元组指针数组）、`memtupcount`、`memtupsize`、`sortcontext`（保存元组本身的上下文）、`maincontext`、`allowedMem`（workMem 字节上限）、`availMem`（剩余）、`memtupalloc`、`slab` 相关；**磁带** `tapes[]`、`maxTapes`、`destTape`、`tp_fib`/`tp_runs` 等 run 分布状态；**排序键** `sortKeys`（`SortSupport` 数组）、`nKeys`、`tupleDesc`；**变体回调** `comparetup`、`writetup`、`readtup`、`arg`；以及 `bounded`/`bound`（有界排序）、`randomAccess`（随机访问要求）、`current`（内存结果的游标）等。

### 变体回调与 `TuplesortMethod`

tuplesort 把「与具体数据形态有关」的操作抽成变体回调：`comparetup(a, b, state)` 比较两个待排元组；`writetup(state, tape, ...)` 把一个元组写到磁带上；`readtup(state, tape, ...)` 从磁带读回一个元组。不同变体（heap 行、单个 Datum、索引元组、cluster 等）各自实现这三件事。`tuplesort_begin_heap` 里用 `SortSupport` 数组为每一个排序列建立比较器：`PrepareSortSupportFromOrderingOp` 依据该列的排序操作符（如 `<`）找到合适的比较函数，并填入排序规则（collation）、方向（`ssup_reverse`）、NULL 位置（`ssup_nulls_first`）等；真正的比较通过 `ApplySortComparator` 按列依次调用，直到有一列分出差值。

### `SortSupport` 与缩写键

`SortSupportData` 里保存了 `ssup_cxt`、`ssup_collation`、`ssup_nulls_first`、`ssup_attno`、`ssup_extra`、比较函数 `comparator` 以及缩写键相关字段（`abbrev_converter`、`abbrev_abort`、`abbrev_full_comparator`...）。对字符串类型，tuplesort 可以启用「缩写键」（abbreviated key）：先把一个字符串压成一个小的、可比较的数值（通常是对数形式的权重编码），比较时先比缩写键，只有相等时才退回到完整比较。这能显著降低长字符串排序的比较成本 —— 这也是为什么 `TSS_SORTEDINMEM` 的排序有时只用了 `onlyKey`（单键）快速路径。

### 两个内存上下文与「每批次」的重置

tuplesort 创建时建两个上下文：`maincontext`（保存 `Tuplesortstate` 本身以及可跨批次复用的结构，如 slab、排序键数组）与 `sortcontext`（保存本批次的元组副本）。每当 `dumptuples` 把一个 run 写完，它会把 `sortcontext` 重置（`MemoryContextReset`）并清空 `memtuples` 的计数 —— 于是这一批元组占的内存被整体回收，下一批从头开始积累。这种「每批次重置」正是内存上下文思想的直接应用：不需要逐个释放元组，只需重置整个上下文。而 `maincontext` 中的 `SortSupport` 数组与比较器缓存则一直保留，不必每批重建。归并阶段还会额外需要 slab（一组固定大小的元组槽，用来装从磁带读回的元组），它也是从 `maincontext` 分配的。

### `LogicalTapeSet` 与 `LogicalTape`

外部排序用的临时存储是「逻辑磁带」：`LogicalTapeSet` 表示一个临时文件上的一组逻辑磁带（`maxTapes` 条），`LogicalTape` 是其中一条。`tuplesort` 在 `inittapes` 时创建这个磁带集（`LogicalTapeSetCreate`），每条磁带是一个带读写位置的流，可以顺序写、rewind、顺序读；它支持「冻结」（freeze：把一条磁带当前写到的位置固定，之后只读）以及为每条磁带设置的读缓冲（预读）。磁带的物理实现（块链、临时文件的分配）属于 `logtape.c`，`tuplesort` 只通过 `LogicalTapeWrite`/`LogicalTapeRead`/`LogicalTapeRewindForRead` 等接口使用它。

### 有界排序用的堆

当 `bounded` 为真（调用者只要前 `bound` 个元组）时，tuplesort 在内存中维持一个「限界堆」：元组数达到 `bound` 后，新的元组只在比堆顶（当前第 N 小）更小时才替换堆顶并调整堆。这样只需在内存里保留 N 个元组而不是全部；`tuplesort_performsort` 后按顺序吐出这 N 个。堆的实现与 `binaryheap` 类似，比较用 `SortSupport`。

## 机制是什么



排序状态按变体提供比较、写入、读取回调，tuplesort.c 负责通用批处理、内存记账、run 生成、归并和取数。小输入直接在 `memtuples` 数组中排序后顺序返回；超过 `workMem` 则建立逻辑磁带集合，把每次内存排序结果作为一个 run 写出，随后用堆做多路归并。

边界上它不实现底层临时文件块链和缓冲预读（那是逻辑磁带层），也不负责具体列比较语义（由 SortSupport 与变体 comparator 提供）。调用者负责提供输入元组与排序键定义；排序不改变元组本身的 MVCC 可见性，也不决定 executor 何时使用哪种排序节点。若调用者请求随机访问，最终结果必须物化为可倒带/后向读取的单个 run；否则可在归并最后一遍边归并边返回。

tuplesort 的设计可以理解为「一个引擎 + 多个可替换的接口」。向上，调用者只需 `tuplesort_begin_xxx` 选择一个变体、反复 `put` 元组、`performsort`、然后 `get` 元组；具体的元组形态（整行、单个值、索引项）与比较方式由变体给出。向下，它通过逻辑磁带的接口（`ltsWriteBlock`/`ltsReadBlock`/`LogicalTapeWrite`/`LogicalTapeRead` 等）读写临时文件，而不管物理文件怎么布局。中间是排序引擎自己的状态机：从 `TSS_INITIAL` 到 `TSS_BUILDRUNS` 再到 `TSS_SORTEDINMEM`/`TSS_SORTEDONTAPE`/`TSS_FINALMERGE`。这一状态机决定了「现在是在内存排序、在写 run、还是在归并」，也决定了 `gettuple` 该走哪条路径。

tuplesort 的设计可以理解为「一个引擎 + 多个可替换的接口」。向上，调用者只需 `tuplesort_begin_xxx` 选择一个变体、反复 `put` 元组、`performsort`、然后 `get` 元组；具体的元组形态（整行、单个值、索引项）与比较方式由变体给出。向下，它通过逻辑磁带的接口（`ltsWriteBlock`/`ltsReadBlock`/`LogicalTapeWrite`/`LogicalTapeRead` 等）读写临时文件，而不管物理文件怎么布局。中间是排序引擎自己的状态机：从 `TSS_INITIAL` 到 `TSS_BUILDRUNS` 再到 `TSS_SORTEDINMEM`/`TSS_SORTEDONTAPE`/`TSS_FINALMERGE`。这一状态机决定了「现在是在内存排序、在写 run、还是在归并」，也决定了 `gettuple` 该走哪条路径。

还有一个「调用时机」上的约束：tuplesort 是一个有状态的流式对象，`put` 阶段与 `get` 阶段不能随意交错（`performsort` 是分界）。在 `TSS_INITIAL` 时可以继续 `put` 也可以 `performsort`；一旦 `performsort` 完成，就只能 `get`；如果 `get` 到中途要重新开始（`tuplesort_rescan`），必须有随机访问能力。`tuplesort` 也支持 `tuplesort_reset`（清空重来，复用已分配的内存与磁带），这让一个排序节点可以在重扫时重用其排序状态而不必重新 `begin`。

## 怎么实现的



1. `tuplesort_begin_common` 建立 `TupleSort main` 与 `TupleSort sort` 内存上下文，分配排序状态，设定至少 64KB 的 workMem 下限，并初始化每批次的 tuple 上下文、数组与 slab 等状态。并行排序时拒绝带 RANDOMACCESS 的协调组合。
2. `tuplesort_begin_heap` 调用通用初始化后配置 heap 变体的 `comparetup`、`writetup`、`readtup` 及 `arg`；按排序键逐列建立 `SortSupport`，用 `PrepareSortSupportFromOrderingOp` 取得比较器，并在仅有单键且未启用缩写键时启用 `onlyKey` 优化。
3. 输入阶段按状态追加元组到内存数组：若仍能容纳于内存且未 LACKMEM，则继续累积；有界排序在超过目标数量或内存不足时转成限界堆；否则调用 `inittapes`、`dumptuples` 切换到外部排序，把已累积元组排序后写入当前输出磁带并标记 run 结束。
4. `tuplesort_performsort` 按当前状态收尾。TSS_INITIAL 的内存排序直接排数组；并行 worker 必须写出自己唯一的最终 run；leader 接管 worker 磁带并归并。TSS_BUILDRUNS 先 `dumptuples` 刷尽剩余元组，再 `mergeruns`。
5. `mergeruns` 分配 slab、缩小 `memtuples` 为每个输入磁带的堆槽，重分布 workMem 作为磁带缓冲；每遍把上一遍输出磁带转为输入并 rewind。无随机访问且每个输入磁带只剩一个 run 时，进入 `TSS_FINALMERGE` 边归并边取数；否则遍历 `mergeonerun` 生成新的物化结果磁带并 freeze。
6. `tuplesort_gettuple_common` 按状态取数：内存结果按 `current` 索引扫描；物化磁带结果读取带长度前缀的记录并复用 slab 槽；最终归并状态反复取堆顶、从对应源磁带读下一条并替换堆顶。读完一个 run 时 `tuplesort_heap_delete_top` 收缩堆，全部读完返回 false。

实现上的关键是在内存预算与 I/O 之间权衡。内存记账：`USEMEM`/`FREEMEM`/`LACKMEM` 宏在每次分配元组或准备归并时更新 `availMem`；当 `availMem` 低于安全边距时，输入阶段就会触发 `inittapes`/`dumptuples`，让内存不超 `workMem`。归并度：`tuplesort_merge_order` 按可用内存与每个磁带的缓冲开销算出一遍能同时归并多少路（至少 `MINORDER`，源码中的值约 6，避免内存极小时退化成太多遍的归并），然后 `mergeruns` 按这个度划分输入的 run 集合、逐遍归并。`TUPLESORT_RANDOMACCESS`：决定结果是否必须物化 —— 随机访问要求结果是一整条可倒带的逻辑磁带。`TSS_FINALMERGE`：省掉最后一轮物化归并的优化。另外，源码里对「有界排序」（`tuple_bound`）有专门路径：只在内存里保留前 N 个（用堆），一旦达到上限就不需要继续保存全部元组 —— 这是 LIMIT 优化（top-N 排序）的实现基础。

实现上的关键是在内存预算与 I/O 之间权衡。内存记账：`USEMEM`/`FREEMEM`/`LACKMEM` 宏在每次分配元组或准备归并时更新 `availMem`；当 `availMem` 低于安全边距时，输入阶段就会触发 `inittapes`/`dumptuples`，让内存不超 `workMem`。归并度：`tuplesort_merge_order` 按可用内存与每个磁带的缓冲开销算出一遍能同时归并多少路（至少 `MINORDER`，源码中的值约 6，避免内存极小时退化成太多遍的归并），然后 `mergeruns` 按这个度划分输入的 run 集合、逐遍归并。`TUPLESORT_RANDOMACCESS`：决定结果是否必须物化 —— 随机访问要求结果是一整条可倒带的逻辑磁带。`TSS_FINALMERGE`：省掉最后一轮物化归并的优化。另外，源码里对「有界排序」（`tuple_bound`）有专门路径：只在内存里保留前 N 个（用堆），一旦达到上限就不需要继续保存全部元组 —— 这是 LIMIT 优化（top-N 排序）的实现基础。

实现中还有一个与并行有关的路径：`tuplesort_begin_common` 里对并行排序有专门的处理，并行 worker 各自做本地排序并写出自己的最终 run（`tuplesort_leader` 与 `shared` 状态配合），最后由 leader 的 tuplesort 接管这些磁带再归并 —— 这就是并行 `Sort`/并行 `CREATE INDEX` 里排序的基础。另外，`tuplesort_gettupleslot` 返回的槽位由调用者提供，tuplesort 用 `readtup` 把元组还原并填入该槽位，必要时物化，避免每行分配新对象。

## 一次操作里数据怎么变



以一条 `SELECT * FROM t ORDER BY x LIMIT 100` 且 `work_mem` 有限的查询为例，看内存中的数据怎样变化。

`ExecInitSort` 建立 `SortState`，`ExecSort` 首次调用时创建 tuplesort（`tuplesort_begin_heap`），然后循环从子节点拿元组，调 `tuplesort_puttupleslot` 把它交给排序。每一次 `put` 都做四件事：把元组复制进排序自己的 `sortcontext`（因为子节点的槽位在下一次 `ExecProcNode` 时会被覆盖）；追加到 `memtuples` 数组（必要时扩容）；把内存占用记到 `availMem`；如果发现已经超过了 `allowedMem` 或输入结束时就转入写 run。

数据量小的时候：输入结束 → `tuplesort_performsort` 发现状态还在 `TSS_INITIAL`，于是对 `memtuples` 做一次内存排序（比较用之前准备好的 `SortSupport`），状态变成 `TSS_SORTEDINMEM`；之后每次 `tuplesort_gettupleslot` 从 `current` 索引处取一个元组，直到取完。整个过程没有磁盘 I/O。

数据量大时：在输入过程中某个时刻，`availMem` 不足以容纳下一批元组（`LACKMEM`），tuplesort 调 `inittapes` 建好逻辑磁带，再调 `dumptuples`：对当前内存里已排好序的元组逐个 `writetup` 写到当前输出磁带（一个 run），写完后重置内存上下文以回收这批元组的空间，随后继续接收新输入、又积累出新的 run。输入结束后 `tuplesort_performsort` 在 `TSS_BUILDRUNS` 状态先 `dumptuples` 刷掉最后一批，然后 `mergeruns`：把 `memtuples` 缩小成每个输入磁带一个堆槽，把 `workMem` 的剩余预算当作磁带读缓冲，然后做多路归并 —— 每一遍把若干输入磁带的当前最小元组放入堆，反复取堆顶写出到输出磁带，并从被取走的那条磁带补进下一条。若每路只剩一个 run 且不要求随机访问，就不物化，直接进入 `TSS_FINALMERGE`：每次取堆顶就是返回给上层的下一个元组，边归并边输出。最后 Sort 节点用 LIMIT 只取前 100 个就停 —— 但注意排序本身（若未使用有界排序）已经把输入排完了。

补充一个「取数」时的细节：在 `TSS_FINALMERGE` 状态下，每次 `tuplesort_gettuple_common` 都会检查堆顶元素对应的那条输入磁带，从它读下一个元组；如果该磁带读完了（这个 run 结束），就调用 `tuplesort_heap_delete_top` 把堆顶去掉、堆缩小；否则用 `tuplesort_heap_replace_top` 把新元组放回堆顶并向下调整。返回给调用者的就是刚刚取走的那个最小元组。堆中的每个元素其实只是一条「指向哪个磁带、该磁带当前首元组是什么」的记录，所以 M 路归并的内存只需约 M 个元组（外加每条磁带的读缓冲）—— 这正是多路归并相对于「把全部数据读进内存」节省内存的原因。

## 边界与常见误解



- **误解：外部排序总是要跑好多遍、写出完整结果才能返回。** 若不需要随机访问且归并到最后每条输入磁带只剩一个 run，tuplesort 会进入 `TSS_FINALMERGE` 状态，边归并边吐元组，省掉最后一轮结果写盘与读盘。要求随机访问时则必须把结果物化成一个可重读的 run。
- **误解：`work_mem` 就是排序能用的全部内存。** 它设定了排序内存的上限（`allowedMem`），但还要从中扣除磁带缓冲等开销；归并阶段还会重新把这笔预算分给每个磁带的读缓冲。实际可用内存小于 `work_mem` 的字面值。
- **误解：并行排序不需要写临时文件。** 并行 worker 各自把自己的输入排成一个唯一的最终 run 写到磁带上，由 leader 接管这些磁带再归并。
- **误解：tuplesort 的排序是稳定的。** 源码不保证稳定性：比较器只按排序键比较，键相同的行的相对顺序由排序算法（如堆/快速排序）决定。
- **误解：tuplesort 负责比较字符串或数字。** 比较语义在 `SortSupport` 与变体里；tuplesort 只是调用 `comparetup`/`ApplySortComparator`。
- **边界**：本页只讲 tuplesort 的排序流程与状态。逻辑磁带（`logtape.c`）怎样把临时文件切成磁带、块链与预读怎样工作，是另一页；每种比较器的细节、执行器里各个节点怎样调用 tuplesort，也是各自的页。
- **误解：`tuplesort` 自己管理临时文件的创建与清理。** 它通过逻辑磁带集间接使用临时文件，临时文件的生命周期由 `LogicalTapeSet`（以及 `BufFile` 层）管理；tuplesort 结束时会结束磁带集并释放它们。

## 关键取舍


- **源码事实：**内存不足后按 workMem 决定 merge order，run 写到逻辑磁带；若不需要随机访问且已接近每个磁带单 run，则跳过最后一次物化归并，边归并边输出。**架构推论：**省掉一整轮结果写盘/读盘，代价是结果磁带保持输入状态、生命周期与取数调用绑定；全量物化实现更简单，但会多一次数据往返。
- **源码事实：**归并使用堆中每个输入 run 的当前首元组，M 路归并内存只需约 M 个元组，另将剩余 workMem 作为磁带预读缓冲；代码注释说明预读是为改善临时文件访问局部性。**架构推论：**以少量堆内存和较多磁带缓冲换取顺序 I/O；完全依赖逐条随机读盘会让每次归并都等待寻道。
- **源码事实：**`inittapestate` 先从可用内存扣除 `maxTapes * TAPE_BUFFER_OVERHEAD`，`tuplesort_merge_order` 根据可用内存计算归并度，并保证至少 `MINORDER`（源码宏值为 6）。**架构推论：**更大的归并度减少归并遍历次数但分摊到每个磁带的缓冲更少；固定最小归并度避免极小内存下退化成大量 pass。

- **源码事实：**内存不足后按 `workMem` 决定归并度，run 写到逻辑磁带；若不需要随机访问且已接近每个磁带单 run，则跳过最后一次物化归并，边归并边输出。**架构推论：**省掉一整轮结果写盘/读盘，代价是结果磁带保持输入状态、生命周期与取数调用绑定；全量物化实现更简单，但会多一次数据往返。
- **源码事实：**归并使用堆中每个输入 run 的当前首元组，M 路归并内存只需约 M 个元组，另将剩余 `workMem` 作为磁带预读缓冲。**架构推论：**以少量堆内存和较多磁带缓冲换取顺序 I/O。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/sort/tuplesort.c` | `tuplesort_begin_common` | 建上下文、算 workMem、初始化通用批次与并行状态。 |
| `src/backend/utils/sort/tuplesort.c` | `tuplesort_performsort` | 依状态完成内存排序、run 写出或归并并置结果状态。 |
| `src/backend/utils/sort/tuplesort.c` | `tuplesort_gettuple_common` | 从内存数组、物化磁带或最终归并堆取下一元组。 |
| `src/backend/utils/sort/tuplesortvariants.c` | `tuplesort_begin_heap` | 配置 heap 变体回调并为各排序列建立 SortSupport。 |

- `src/backend/utils/sort/tuplesort.c`：`tuplesort_begin_common`、`tuplesort_puttupleslot`、`tuplesort_performsort`、`tuplesort_gettuple_common`、`inittapes`、`dumptuples`、`mergeruns`、`tuplesort_merge_order`。
- `src/backend/utils/sort/tuplesortvariants.c`：`tuplesort_begin_heap`、`tuplesort_begin_datum`、`tuplesort_begin_index_btree` 等各变体与它们的 `comparetup`/`writetup`/`readtup`。
- `src/include/utils/tuplesort.h`：对外的函数声明与 `Tuplesortstate` 前置声明。
- `src/backend/utils/sort/sortsupport.c`：`PrepareSortSupportFromOrderingOp` 等比较器准备；`src/include/utils/sortsupport.h` 的 `SortSupportData`。

## 参考


- [PostgreSQL 文档：work_mem 资源消耗](https://www.postgresql.org/docs/current/runtime-config-resource.html#GUC-WORK-MEM) —— 说明排序可用内存上限的配置来源。
- [PostgreSQL 官方源码：tuplesort 外部排序](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/tuplesort.c) —— 对照 run 生成、归并和取数状态机。

- [PostgreSQL 源码：tuplesort.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/tuplesort.c)
- [PostgreSQL 源码：tuplesortvariants.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/tuplesortvariants.c)
- [PostgreSQL 源码：logtape.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/logtape.c)

## 与主核 / AI 的关系


暂无直接对应。主核可借鉴以内存阈值切换内存排序与外部归并的分层接口；磁带块管理与比较器契约须由主核自身临时存储和类型系统实现。

外部排序是数据库里「内存有限但数据无限」时的典型算法：分批排好写盘（run），再多路归并。tuplesort 的实现展示了这套算法的工程版本：用什么数据结构和调度（堆、磁带领的缓冲、缩写键）只是其中一部分；更难的是**内存预算的计算与切换时机**、**是否需要物化结果**、以及**如何与逻辑磁带、比较器解耦**。对自研内核的启发是：把排序引擎做成「状态机 + 可插拔的比较/读写回调 + 独立的临时存储层」，这样同一份引擎可以被 Sort 节点、建索引、聚合等很多地方复用。

