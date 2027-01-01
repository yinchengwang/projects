---
project: postgres
feature: modify-and-partition-routing
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeModifyTable.c
    symbols: [ExecModifyTable, ExecInsert, ExecUpdate]
  - path: src/backend/executor/execPartition.c
    symbols: [ExecSetupPartitionTupleRouting, ExecFindPartition]
---

# 修改节点与分区路由

<figure class="wiki-viz" data-viz="postgres-f13-modify-and-partition-routing" data-kind="flow-chart" data-title="修改节点与分区路由"></figure>

## 一句话职责


ModifyTable 把子计划产出的行应用到目标关系上，并在目标为分区表时按分区键把行分发到正确的叶子分区。

执行 INSERT/UPDATE/DELETE/MERGE 的统一节点：消费子计划的行、按目标关系（含分区路由）完成写入，并处理触发器、约束、冲突与 RETURNING。

## 先讲个场景


在应用侧，插入一个字面上很简单的语句 `INSERT INTO measurements VALUES (...)` 背后可能是一张按时间分区的分区表：这一行应该进哪个分区？那条 `UPDATE` 把某个分区的行改成了会落到另一个分区的键，又该怎么处理？这一页讲的就是 **修改节点**（ModifyTable）和它内部的**分区路由**（tuple routing）：执行器如何把子计划产出的每一行变成对表的一次写入，以及分区表的行如何被送到正确的叶子分区。

区别于查询节点（它们把行往上传），修改节点是「消费行」的节点：它的子计划产出要插入/更新的新值，而它负责把这些值变成实际的表操作。它同时还要维护一堆与写入有关的语义：行触发器在动作之前/之后运行、约束（NOT NULL、CHECK、分区约束、RLS）要检查、唯一索引冲突要走 ON CONFLICT 处理、RETURNING 要把结果逐条返回。很多 SQL 语义的细节（触发器的先后、冲突的解决、RETURNING 的行）都在这个节点的控制流里体现。

分区路由是它的一部分，但**不是独立的执行节点**：当修改的目标是一个分区根表时，节点为每一行按分区键逐层下降找到叶子分区，然后使用那个分区的 `ResultRelInfo`（包含它的关系描述、索引、约束、触发器状态）去完成写入。这个设计把「一张表」和「很多分区」之间的差别藏在路由里，让上层（子计划、RETURNING、触发器）看到的仍是一张目标表。

需要明确本页不覆盖什么：分区裁剪（决定跳过哪些分区）、分区定义本身、继承展开属于规划与元数据侧；约束表达式的语义、属性映射的构建规则也不是这里；而真正的堆插入/索引写入由 TableAM 与索引 AM 负责。

## 数据结构长什么样



### `ModifyTableState` 与它的上下文

修改节点的执行状态是 `ModifyTableState`：`operation`（`CMD_INSERT`/`CMD_UPDATE`/`CMD_DELETE`/`CMD_MERGE`）、`mt_nplans` 与 `mt_plans[]`（子计划状态数组）、`mt_whichplan`（当前从哪个子计划取行）、`resultRelInfo`（当前结果关系）、`mt_partition_tuple_routing`（分区路由状态）、`mt_resultOidAttno` 与 `mt_lastResultOid`（多头关系时从行里取 `tableoid` 列来切换关系）、`mt_merge_pending_not_matched`（MERGE 的待执行动作）、`mt_TransitionCaptureState`（过渡表捕获）等。另有一个 `ModifyTableContext`（栈上的局部结构）把每次调用的 `mtstate`、`estate`、`planSlot`、`tmfd` 等串起来传给 `ExecInsert`/`ExecUpdate` 等辅助函数。

### `ResultRelInfo`：结果关系的「全部记账」

对一个要写入的关系，执行器需要知道它的关系描述（`ri_RelationDesc`）、索引（`ri_IndexRelationDescs`/`ri_IndexRelationInfo`）、触发器描述（`ri_TrigDesc`）、约束信息（`ri_ConstraintInfo`）、外表的 FDW 例程（`ri_FdwRoutine`）、分区信息（`ri_PartitionInfo`）、以及行级安全策略与其他检查选项等。`InitResultRelInfo` 会建或填充它；修改节点为每个目标关系（包括每个分区）持有一个 `ResultRelInfo`。分区路由的 `PartitionTupleRouting` 里就有针对每个分区的 `ResultRelInfo` 数组，第一次路由到某分区时才创建（见实现）。此外，触发器的「过渡表」状态 `TransitionCaptureState` 记录 OLD/NEW TABLE 的 tuplestore。

### `PartitionTupleRouting` 与 `PartitionDispatch`

`PartitionTupleRouting`：`partition_root`（根表）、`memcxt`（分配内存的上下文）、`partitions[]`（按分区 OID 索引的 `ResultRelInfo`）、`partition_dispatch_info[]`（每一层分区表的 `PartitionDispatch`）。`PartitionDispatch` 是「一层分区表的路由器」：`reldesc`（该层关系）、`keytuple`（分区键的类型/属性信息）、`indexes[]`（本层各分区在其父表中的下标 → 一个 `ResultRelInfo` 的引用，初始为 -1，首次命中时填）、`nparts`、`parent`（父层 dispatch）。`ExecFindPartition` 从根 dispatch 沿 `get_partition_for_tuple` 给出的分区下标逐层下降。

### 行上的「垃圾列」：`tableoid`、`ctid`、`wholerow`

修改节点要处理的行常常携带几个系统列（源码里叫 junk column），它们不是用户要的列，而是执行器为定位/分派准备的：`tableoid`（这一行来自/应去哪个关系，`mt_resultOidAttno` 是它的列下标）—— 当一个查询涉及多个结果关系时，修改节点据此逐行切换 `ResultRelInfo`；`ctid`（这一行在页里的物理位置）—— UPDATE/DELETE 用它定位要改的旧行；`wholerow`（整行旧值）—— 当目标不是普通堆表（外部表、视图等）无法用 ctid 定位时，或者要把它作为触发器的 OLD 值、作为 UPDATE 未修改列的来源时使用。这几列由子计划（往往是 `EvalPlanQual` 相关或扫描节点）算出，修改节点用 `ExecGetJunkAttribute` 类接口按列下标取出。

### 过渡表与 `TransitionCaptureState`

带 `AFTER ... REFERENCING OLD TABLE AS ... NEW TABLE AS ...` 的语句需要把整条语句改动的所有行收集成「过渡表」。修改节点为每个结果关系持有一个 `TransitionCaptureState`：它引用（或建立）存储 OLD/NEW 行的 `Tuplestorestate`，以及要捕获哪几类动作的列映射（`cdc_old_tuplestore`、`cdc_tuplestore`）和「行类型是否与根表一致」的映射信息。每执行完一行动作就把相应行插入对应过渡表，语句结束时（`ExecEndModifyTable` / `ExecPostprocessPlan` 附近）它们被冻结供后续查询使用。一个细节：跨分区的 UPDATE 所产生的「插入」在过渡表捕获上算作 UPDATE 的 NEW TABLE，而不是 INSERT 的过渡表——因为它逻辑上是更新。

### MERGE 的动作「暂存」

`ModifyTableState` 里 `mt_merge_pending_not_matched` 是一个 `bool`：MERGE 的一行在匹配到 NOT MATCHED 分支时，可能要先执行某个动作（例如插入）才能继续输出 RETURNING；若上一次调用已经把「未匹配动作」排上但还没执行，下次进入 `ExecModifyTable` 时先把它完成再取新行。同一处还有 `mt_merge_*` 相关的暂存槽位与子计划索引（`mt_whichplan`），用来记住「这条未匹配动作要用哪个子计划的结果」。这些字段的存在说明 MERGE 在实现上并不是一个「一次处理一行、一步到位」的节点，而是把一次输入行可能引发的多个动作拆成可暂停、可继续的步骤。

## 机制是什么


ModifyTable 是 INSERT/UPDATE/DELETE/MERGE 的统一执行节点：它从子计划取行，按命令类型调用插入、更新、删除或 merge 动作，处理行触发器和约束，并把 RETURNING 结果逐条返回给调用者。目标可以是普通表、分区叶子、分区根表或外部表；当一次查询涉及多个结果关系时，行携带 `tableoid` 垃圾列来决定当前应作用的关系。

分区路由是修改节点的一部分而不是独立节点：行先按分区键在分区树中逐层下降，找到叶子分区后再沿用该分区自己的 `ResultRelInfo`（包含分区的关系描述、索引、约束与触发器状态）。本机制不负责分区裁剪、分区定义本身、继承展开或执行期分区选择策略；那些属于规划与元数据侧。它也不负责属性映射算法的构建，路由只需要在根行类型与分区行类型不一致时调用已有的映射设施搬运列。

边界上还要区分三件事：分区约束检查在本机制内触发，但约束表达式的语义与构建不属于本机制；索引插入、堆插入由 TableAM 承接，这里只负责按命令语义调用并维护统计；并发更新冲突的 EvalPlanQual 重试属于本节点的控制流，但它复用的是通用的 EPQ 机制，不自行定义可见性规则。

路由本身有两层意思要分开：一是**定位**（这一行该去哪个分区），二是**适配**（根表的行类型与分区的行类型可能不同，需要按列映射转换）。`ExecFindPartition` 负责前者，`ExecPrepareTupleRouting` 在拿到叶子分区后调用 `execute_attr_map_slot` 做完后者。两者合起来让上层代码「只看见一张目标表」，而实际写入发生在不同的物理关系上。同时，修改节点对每个被命中的分区都持有一份 `ResultRelInfo`（关系、索引、触发器、约束），所以「写入一个分区」的语义与「写入一张普通表」完全一致。

## 怎么实现的


1. `ExecModifyTable` 首次调用先触发 BEFORE STATEMENT 触发器，然后在循环里重置 per-output 与 per-tuple 表达式上下文，再从子计划取一行。若存在 `mt_merge_pending_not_matched`（上一条 MERGE 遗留的待执行动作）就先把它执行完再继续，保证 RETURNING 结果按行顺序逐条返回而不打乱动作次序。
2. 当节点带 `mt_resultOidAttno` 时，从行里取 `tableoid` 垃圾列，与 `mt_lastResultOid` 比较；变化时通过 `ExecLookupResultRelByOid` 重新定位 `ResultRelInfo`。对 UPDATE/DELETE/MERGE，还按 relkind 分别取 ctid 垃圾列或 wholerow 垃圾列：前者用于堆类关系定位待改行，后者用于外部表或视图，同时作为触发器 OLD 值与 UPDATE 未修改列的来源。
3. 分区路由的入口是 `ExecPrepareTupleRouting`：先调 `ExecFindPartition` 得到叶子分区的 `ResultRelInfo`，再按过渡表捕获的需要决定是记录原始未转换行还是转换后的行，最后在存在根到子映射时用 `execute_attr_map_slot` 把槽转换为分区行类型。
4. `ExecSetupPartitionTupleRouting` 只建立最小的 `PartitionTupleRouting` 骨架：记录 `partition_root` 与分配用的内存上下文，并为根表初始化一个 `PartitionDispatch`。每个分区的 `ResultRelInfo` 推迟到真正有行路由过去时才创建，注释说明这是为了让“向分区表插入单行”这类常见情形保持低开销。
5. `ExecFindPartition` 先检查根表自身的分区约束，再从根 `PartitionDispatch` 逐层下降：用 `FormPartitionKeyDatum` 取分区键值，用 `get_partition_for_tuple` 得到分片下标；命中叶子时优先复用 `dispatch->indexes` 中已建好的 `ResultRelInfo`，其次尝试复用 ModifyTable 已持有的同 OID 关系信息（此时校验它允许 INSERT 并初始化路由信息），都没有才新建。中途遇到子分区表则继续下降，并在行类型变化时转换槽。
6. 若命中的是 default 分区，`ExecFindPartition` 会当场做一次分区约束检查，注释给出的理由是分区在并发新增后 default 的约束可能已变化，且不能只依赖 `ExecInsert` 来检查，否则非叶层的 default 分区会被漏掉。
7. `ExecInsert` 先在 `proute` 非空时执行上面的路由与行类型转换，并物化槽；随后按需打开分区索引，依次处理 BEFORE ROW 与 INSTEAD OF 触发器、外部表批次/FDW 插入或本地表的 RLS WITH CHECK、约束、分区约束、ON CONFLICT 的推测插入循环，最后调用 `table_tuple_insert` 与 `ExecInsertIndexTuples`。捕获过渡表时，跨分区 UPDATE 产生的插入被算进 UPDATE 的 NEW TABLE 而不是 INSERT 的过渡表。
8. `ExecUpdate` 由 `ExecUpdatePrologue` 处理 BEFORE ROW UPDATE 触发器并允许其取消更新，INSTEAD OF 与 FDW 路径分流后，本地表进入 `ExecUpdateAct`。当目标行不满足分区约束时，`ExecUpdateAct` 转成 `ExecCrossPartitionUpdate`：先以 `changingPart` 语义删除旧分区中的行（跳过 RETURNING），删除成功后再把转换回根行类型的槽交给从根表开始的 `ExecInsert` 重新路由。删除未成功时，普通 UPDATE 在并发更新场景下会取最新行、重新投影新行并返回重试信号，从而避免 DELETE 失败但 INSERT 成功导致总行数增加；`ON CONFLICT DO UPDATE` 触发跨分区移动则直接报错。

实现上的另一个取舍是 `canSetTag`：只有「顶层」的修改（不是由规则/触发器重写的内部操作）才会计数到 `es_processed`、才会产生命令标签，这保证了 `INSERT 0 1` 这类命令标签反映的是用户语句实际影响的行数，而不是内部重写造成的额外写入。此外 `nodeModifyTable.c` 里的 `ExecUpdateEpilogue`、`ExecUpdateAct`、`ExecDeleteAct` 等按「动作前（Prologue）—动作（Act）—动作后（Epilogue）」拆分，让原地更新、跨分区更新、FDW 更新、ON CONFLICT 等路径可以复用同一段前/后处理（触发器、过渡表、RETURNING），只在中间的动作上分叉。

## 一次操作里数据怎么变


考虑一条 `INSERT INTO measurements VALUES (now(), 42.0, 'sensor-1')`，其中 `measurements` 按时间列做范围分区，一个月一个分区，且有一个 default 分区。

执行器（`ExecModifyTable`）循环做四件事：重置表达式上下文 → 调 `ExecProcNode` 从子计划取一行 → 按行里的 `tableoid`（如果有）确定 `ResultRelInfo` → 调 `ExecInsert` 写入并返回 RETURNING 行（若需要）。子计划通常是一个 `ValuesScan` 或 `Result`，产出一行。

`ExecInsert` 拿到这一行（还只是根表的行类型）和根表的 `ResultRelInfo`。因为它是一个分区根表，`proute` 非空，于是先做**路由**：`ExecPrepareTupleRouting` → `ExecFindPartition` 从根 dispatch 开始，用 `FormPartitionKeyDatum` 取这一行的时间列值作为分区键，调 `get_partition_for_tuple` 在根表的分区约束下算出该去哪个分区。假设落到「2024 年 3 月」这个叶子分区。若这是本次执行第一次路由到它，就现场创建它的 `ResultRelInfo`：打开关系、加载索引/触发器信息、准备约束。然后若根行类型与分区行类型不同，用 `execute_attr_map_slot` 把槽里的列按映射搬过去，最后物化槽（`ExecMaterializeSlot`）—— 之后就是向这个叶子分区写入。

接着是写入前的检查与动作：打开（或已经打开）该分区的索引；运行 BEFORE ROW INSERT 触发器（它可能改值、也可能返回 NULL 取消插入）；检查 NOT NULL/CHECK/分区约束（`ExecPartitionCheck` —— 对 default 分区这里会特别注意）；若有 `ON CONFLICT`，先尝试推测插入，发现唯一冲突时转而执行冲突动作；一切就绪后调用 `table_tuple_insert` 把行插入堆，再由 `ExecInsertIndexTuples` 为每个索引插入对应项。最后运行 AFTER ROW 触发器，若语句有过渡表则把这一行记入 NEW TABLE，`canSetTag` 时计数加一，若语句是 `RETURNING` 则把这行的结果槽返回给上层。

如果这行落到了 **default 分区**，`ExecFindPartition` 会当场对它做一次分区约束检查：因为 default 分区只会收录「不属于其他任何分区」的行，但在并发新增分区后其约束可能已变，而如果只靠 `ExecInsert` 的检查就会漏掉非叶子层的 default 分区。这是源码里明确写下的理由。

最后，如果这一行在 UPDATE 时把分区键改成了会落入另一个分区的值，流程会走 `ExecCrossPartitionUpdate`：先以「改变分区键」的语义删除旧分区里的那一行（这次删除不产生 RETURNING），删除成功后把槽转换回根表的行类型，交给从根表开始的 `ExecInsert` 重新路由到新分区并插入。若删除因并发更新而失败，普通 UPDATE 会取回最新版本、重新投影新行再试一次；而 `ON CONFLICT DO UPDATE` 引起的跨分区移动则直接报错，因为它无法在推测插入的协议下安全完成。

## 边界与常见误解


- **误解：分区 INSERT 会一次性为所有分区建好 `ResultRelInfo` / 打开所有索引。** 事实是 `ExecSetupPartitionTupleRouting` 只配置根 dispatch，分区的 `ResultRelInfo` 在首次命中时才建 —— 源码注释说明这是为了「向分区表插入单行」这一常见情形要快。代价是首次路由到某分区时，打开关系与加载索引的成本落在执行期。
- **误解：跨分区 UPDATE 是原地修改。** 源码的 `ExecCrossPartitionUpdate` 实现为「删除旧分区中的行 + 从根表重新路由插入」；CTID 链无法跨关系，因此无法在原位改。它还要求删除成功才插入，以免并发下把一行变成两行。
- **误解：ENTRY 约束检查只在插入时才做，所以路由可以不查。** 对 default 分区，`ExecFindPartition` 当场调用 `ExecPartitionCheck`，否则非叶层的 default 分区会被漏掉。
- **误解：MERGE 的行可以随意交错输出。** `mt_merge_pending_not_matched` 的暂存保证待执行动作先完成再取新行，从而 RETURNING 与动作次序逐行一致。
- **边界**：分区裁剪（跳过不可能的分区）、分区定义、继承展开、约束表达式语义、属性映射的构建都在别处；修改节点只使用它们。表写入与索引维护由 TableAM/索引 AM 负责，并发可见性与锁判定由 heap AM 与快照负责。

## 关键取舍

- 源码事实：`ExecSetupPartitionTupleRouting` 明确仅在配置根 dispatch，分区的 `ResultRelInfo` 由 `ExecFindPartition` 首次命中时按需分配；注释把原因写作“单行插入分区表必须快”。放弃一次性为所有分区建 `ResultRelInfo` 换来常见路径的低开销，代价是首次路由到某个分区时要临时打开关系、加载索引与触发器信息，这部分成本落在执行期而非准备期。
- 源码事实：`ExecFindPartition` 在 default 分区命中时就地调用 `ExecPartitionCheck`，而不是留给 `ExecInsert`。若把检查只放在插入路径上，非叶层的 default 子分区在继续下降时不会被检查；代价是同一行可能被检查不止一次，源码用显式注释说明这是为了保证不漏检。
- 源码事实：`ExecCrossPartitionUpdate` 把分区键更新实现为“删除加重新路由插入”，并要求删除成功才插入。CTID 链无法跨关系，因此普通 UPDATE 的 EvalPlanQual 语义在此不适用；源码选择用“删除失败即不插入”来有限地模拟这一语义，保证并发更新不会把一行变成两行，但放弃了完整的 EPQ 重检能力。
- 源码事实：跨分区 UPDATE 的插入在过渡表捕获上被记为 UPDATE 的 NEW TABLE，注释写明“被移动的行不属于 INSERT 过渡表”。若按底层动作归类成 INSERT 过渡事件，行会在两个过渡表里重复出现；代价是 `ExecInsert` 必须多带一个“这次插入由更新引起”的分支判断。
- 源码事实：`ExecModifyTable` 在入口处显式拒绝在 `estate->es_epq_active` 非空时被调用并抛错，同时保留在 CTE 子计划中被初始化与关闭的可能。放弃“允许 ModifyTable 出现在 EPQ 子计划里”使得 EPQ 重查路径只能传入子计划树，代价是这一约束要靠运行期检查而非仅靠断言来兜住易漏的测试场景。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeModifyTable.c` | `ExecModifyTable` | 驱动子计划取行、选择结果关系、分发到插入/更新/删除/merge 并返回 RETURNING |
| `src/backend/executor/nodeModifyTable.c` | `ExecInsert` | 先做分区路由与行类型转换，再走触发器、约束、ON CONFLICT、堆插入与索引插入 |
| `src/backend/executor/nodeModifyTable.c` | `ExecUpdate` | 处理更新前触发器与并发重试，并在分区约束失败时转为跨分区移动（删除加重路由插入） |
| `src/backend/executor/execPartition.c` | `ExecSetupPartitionTupleRouting` | 建立根 `PartitionTupleRouting` 骨架，把分区 `ResultRelInfo` 推迟到首次命中时创建 |
| `src/backend/executor/execPartition.c` | `ExecFindPartition` | 逐层计算分区键、下降分区树、复用或新建叶子分区信息并检查 default 约束 |

- `src/backend/executor/nodeModifyTable.c`：`ExecInitModifyTable`、`ExecModifyTable`、`ExecInsert`、`ExecUpdate`、`ExecDelete`、`ExecMerge`、`ExecCrossPartitionUpdate`、`ExecUpdateAct`、`ExecInsertIndexTuples`。
- `src/backend/executor/execPartition.c`：`ExecSetupPartitionTupleRouting`、`ExecInitPartitionDispatchInfo`、`ExecFindPartition`、`ExecPrepareTupleRouting`、`ExecCleanupTupleRouting`。
- `src/backend/executor/execMain.c`：`InitResultRelInfo`、`ExecConstraints`、`ExecWithCheckOptions`。
- `src/include/nodes/execnodes.h`：`ModifyTableState`、`ResultRelInfo`、`PartitionTupleRouting`、`PartitionDispatch`。

## 参考

- [PostgreSQL 文档：表分区](https://www.postgresql.org/docs/current/ddl-partitioning.html) —— 支撑分区表与叶子分区、分区约束及 default 分区的语义背景。
- [PostgreSQL 文档：INSERT](https://www.postgresql.org/docs/current/sql-insert.html) —— 支撑插入路径中 ON CONFLICT 与 RETURNING 的行为描述。
- [PostgreSQL 文档：UPDATE](https://www.postgresql.org/docs/current/sql-update.html) —— 支撑更新路径与分区键变化导致行移动的语义。
- [PostgreSQL 官方源码：ModifyTable 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeModifyTable.c) —— 支撑插入、更新、跨分区更新与 ON CONFLICT 推测插入流程。
- [PostgreSQL 官方源码：分区路由](https://github.com/postgres/postgres/blob/master/src/backend/executor/execPartition.c) —— 支撑按需构建分区信息与逐层分区键下降细节。

## 与主核 / AI 的关系

暂无直接对应。主核若实现分区写入，可借鉴“根关系骨架加按需叶子信息”“删除成功才重路由插入”“命中 default 时即时校验约束”的组织方式；但行类型映射的构建、索引与堆写入协议、并发重试语义必须分别由主核的属性映射层与存储层承接，不能由本节点直接套用。
