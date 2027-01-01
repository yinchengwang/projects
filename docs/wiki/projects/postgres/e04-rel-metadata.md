---
project: postgres
feature: rel-metadata
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/util/plancat.c
    symbols: [get_relation_info, get_relation_statistics]
  - path: src/backend/optimizer/util/inherit.c
    symbols: [expand_inherited_rtentry]
  - path: src/backend/optimizer/util/relnode.c
    symbols: [build_simple_rel]
---

# 关系建模与继承展开

<figure class="wiki-viz" data-viz="postgres-e04-rel-metadata" data-kind="flow-chart" data-title="关系建模与继承展开：RelOptInfo、索引信息与 AppendRelInfo"></figure>

## 一句话职责


关系建模把查询引用的 RTE 转成带目录元数据、统计估计和继承成员关系的优化器关系对象。

规划器把查询里的每个关系建成 `RelOptInfo`：`build_simple_rel` 依据 RTE 类型建模型并让真实表经 `get_relation_info` 从 relcache 装载页数、行数、`IndexOptInfo` 列表与统计对象；继承/分区由 `expand_inherited_rtentry` 展开成子 RTE、`AppendRelInfo` 列映射与子 `RelOptInfo`（含分区静态裁剪与 dummy 标记）；条件从 jointree 分发为各关系的 `baserestrictinfo` 与等价类，供上空路径生成与代价估算。

## 先讲个场景


在优化器开始「搜索出哪种连接顺序、用哪个索引」之前，它需要先把查询里的每个关系变成一个可以估算的模型：这个关系有哪些列、大概有多少行、有没有索引、哪些条件作用在它上面、它是不是某个分区父表下的一个分区……在 PostgreSQL 里，这个模型就是 `RelOptInfo`（「关系优化信息」）。
建模型的输入有三类：
- **查询树**（Query 与 RTE）：用户写的这个关系是什么（表、子查询、函数、继承/分区父表）。
- **系统目录与 relcache**：这张表的物理事实 —— 页数、行数、有哪些索引、统计信息（`pg_statistic` 的直方图与高频值）、统计对象、外键等。
- **WHERE 里的条件**：把条件分发到相关的关系上（`RestrictInfo`），等值条件抽成等价类（`EquivalenceClass`），用于连接与索引选择。
对于继承与分区表，建模步骤还要把它们「展开」：父表不是一个可扫描的实体，而是一组子关系（每个分区）；要为每个子关系建一个关系模型，并记录「父列号到子列号」的翻译表（`AppendRelInfo`）。分区表还会先做静态裁剪：把那些分区键的条件推导后不可能的分区去掉。剩下的子关系各自估算、各自生成路径，最后由追加（Append）节点汇总。
这一页讲关系建模：`RelOptInfo` 的字段与种类、`build_simple_rel` 与 `get_relation_info` 如何装载表与索引信息、`IndexOptInfo` 的字段、继承/分区展开（`expand_inherited_rtentry`）与 `AppendRelInfo`、约束的分发与等价类，以及建模型的边界（它不生成路径）。

## 数据结构长什么样


### `RelOptInfo`

`RelOptInfo` 在 `pathnodes.h` 里定义，`reloptkind` 区分它的种类：`RELOPT_BASEREL`（基表）、`RELOPT_JOINREL`（连接结果）、`RELOPT_UPPER_REL`（上层关系，如分组后的）、`RELOPT_OTHER_MEMBER_REL`（继承/分区的子成员）、`RELOPT_OTHER_JOINREL`、`RELOPT_OTHER_UPPER_REL`。它的主要字段有：`relids`（这个关系包含哪些 RTE 的下标集合，用 Bitmapset 表示）、`reltarget`（输出列的类型与表达式：`PathTarget`）、`pathlist`（候选路径的链表）、`cheapest_startup_path` / `cheapest_total_path` 等缓存的最优路径指针、`rows`（估计输出行数）、`consider_startup` / `consider_param_startup`（是否考虑按启动代价优化）、`relrowe st`（上文未提：`relrestrictinfo` 是 `baserestrictinfo`，即该关系上的约束列表）、`joininfo`（可与其他关系连接的连接条件）、`indexlist`（`IndexOptInfo` 列表）、`statlist`（统计对象列表）、`attr_needed` / `attr_widths`（哪些列被上层需要及其宽度估计）、`lateral_vars` / `lateral_referencers`（LATERAL 相关）、`reltarget`、以及继承/分区相关的 `part_rels`（各子关系的 RelOptInfo）与 `live_parts`（哪些子关系还活着）。`relids` 与 `rows` 是连接搜索里最常被用到的两个字段。

### `IndexOptInfo`

每个可用的索引一个 `IndexOptInfo`：`indexoid`（索引的 OID）、`relam`（访问方法）、`tree_height`（B 树层数，估算页访问用）、`pages` / `tuples`（索引的估计页数与行数）、`ncolumns`（列总数）、`nkeycolumns`（键列数）、`opfamily` 与 `opcintype`（每列的 opclass 与操作符族）、`indexkeys`（被索引的列，可能是表达式）、`indexprs`（表达式列表）、`indpred`（partial 索引的谓词）、`indextlist`（该索引产生的 TargetEntry 列）、`indexcollations`、`sortopfamily`/`reverse_sort`/`nulls_first`（每列的排序方向与 NULL 序，来自 `indoption`）、`unique`、以及 `hypothetical` 等。规划器据此判断「某个查询条件能不能用这个索引」「这个索引的输出是否已经有需要的顺序」「index-only scan 是否能覆盖」。索引在规划期并不是「打开索引读页」，只是定义了它的键与属性。

### `AppendRelInfo` 与子关系

继承/分区展开后，`PlannerInfo.append_rel_list` 里每一项是一个 `AppendRelInfo`：`parent_relid`（父表的 rtable 下标）、`child_relid`（子关系的 rtable 下标）、`parent_reloid` / `child_reloid`（各自的 OID，若有）、`num_child_cols`、`parent_colnos`（数组：每个子列对应父的第几列）、`child_attno`（每个父列对应子的第几列）。有了它，「父查询里对第 k 列的引用」能被翻译为「对某个子关系的第 j 列的引用」—— 这正是父表的目标列表能与子表输出对齐的原因。此外，分区表用 `PlannerInfo.partition_directory`（分区目录）与父 RelOptInfo 的 `part_rels` / `live_parts` 记录哪些分区存活：静态裁剪留下的分区在 `live_parts` 里，子关系模型在 `part_rels` 中。

### `RestrictInfo` 与 `EquivalenceClass`

条件被分发到各关系上时，每一条被包成一个 `RestrictInfo`：`clause` 是条件表达式本身，`relids` 是它引用的关系集合（`required_relids`、`outer_relids` 等也各有记录），`security_level`（来自带安全屏障的视图与泄漏证明所需的等级），`leakproof`（该条件是否对信息泄漏安全，能否在安全屏障外求值），`eval_cost`（估算的求值代价），`norm_selec`/`outer_selec`（选择率），`left_em`/`right_em` 等记录它在哪个等价类里对应哪个等价成员。规划器据此判断一个条件是否已经有等价类能帮助推断，以及能否下推给更小的关系。等值条件（形如 `a = b`，两边是不同关系的 Var 或常量）被收进 `EquivalenceClass` 与 `EquivalenceMember`：一个 `EquivalenceClass` 记录一组「相等」的表达式成员，它给出「这些列的值相同」的信息，供连接条件推导（一个等式的等价类把另一对列也连起来）与「某个列上已有的排序可被用于这个关系」的判断。排序相关的 `PathKey` 又引用等价类 —— 这样「按 a 排序」与「按 b 排序」在 a=b 时就被视为同一个顺序。

## 机制是什么



`RelOptInfo` 是规划期的关系模型：基础关系具有属性范围、行列估计、索引和统计对象等信息，子关系则作为 appendrel 成员关联父关系。`build_simple_rel` 依据 RTE 类型初始化模型，真实关系再由 `get_relation_info` 装载表、索引、统计、外键及分区信息；继承/分区父项由 `expand_inherited_rtentry` 添加子 RTE、`AppendRelInfo` 和对应关系模型。

此机制提供估算与结构，不生成具体访问路径，也不负责运行期分区裁剪。分区父项与传统继承成员在规划表示上不同：分区父表本身可不扫描，传统继承会把父表作为成员之一；路径生成阶段再为存活成员分别估算、生成候选。

关系建模可以理解成「为代价估算准备事实」：优化器的后续所有决策（用不用索引、连接顺序、选哪种连接）都建立在对每个关系的若干估计之上（行数、页数、可用索引、有哪些约束）。这些估计不是从数据里现场统计的，而是从系统目录里的统计快照（`pg_class` 的行数/页数、`pg_statistic` 的直方图与高频值）加上公式推算出来的。

另一个机制是「统一的关系抽象」：无论是真实的表、子查询、函数、继承父表，都被表示成 `RelOptInfo`；这样上层的连接搜索不用区分它们 —— 只需要知道每个关系能提供哪些列、可能有多少行、有哪些可用的访问路径。继承/分区的展开正是把「一个父关系」变成「一组有列映射的子关系」的过程。

关系建模可以理解成「为代价估算准备事实」：优化器的后续所有决策（用不用索引、连接顺序、选哪种连接）都建立在对每个关系的若干估计之上（行数、页数、可用索引、有哪些约束）。这些估计不是从数据里现场统计的，而是从系统目录里的统计快照（`pg_class` 的行数/页数、`pg_statistic` 的直方图与高频值）加上公式推算出来的。

另一个机制是「统一的关系抽象」：无论是真实的表、子查询、函数、继承父表，都被表示成 `RelOptInfo`；这样上层的连接搜索不用区分它们 —— 只需要知道每个关系能提供哪些列、可能有多少行、有哪些可用的访问路径。继承/分区的展开正是把「一个父关系」变成「一组有列映射的子关系」的过程。

模型建好后，优化器后续要做的所有「决断」都有了一个共同的比较基础：`RelOptInfo` 的 `rows` 与 `pages` 说「这里大概有多少数据」，`IndexOptInfo` 说「这里有哪些访问捷径、是否有序」，`RestrictInfo` 与等价类说「哪些条件能削减行数、哪些列彼此相等」。这就是为什么连接枚举（下一批页）不需要再看原始的 SQL —— 全部信息都已经在这一组模型里了。

## 怎么实现的



1. `query_planner` 根据 jointree 找到实际参与查询的 RTE，并由 `build_simple_rel` 在 `PlannerInfo.simple_rel_array` 建立 `RelOptInfo`；视图等未进入 jointree 的 RTE 不会仅因在 rangetable 中就建基础关系。
2. 普通关系调用 `get_relation_info`，用已有关系锁打开 relcache，记录属性边界、表空间、NOT NULL 属性和大小估计；读取有效索引描述为 `IndexOptInfo`，统计对象元数据放入 `statlist`，同时收集外键与 FDW/分区所需字段。
3. 继承关系由 `expand_inherited_rtentry` 扫描成员并按父关系锁模式取得子关系锁；为子项扩充 PlannerInfo 数组，创建 child RTE 和 `AppendRelInfo`，随后调用 `build_simple_rel` 建子模型。
4. 分区表通过分区目录先按父关系限制裁剪存活分区，再递归展开存活分区并记录 `live_parts`、`part_rels`；分区已被并发 detach/drop 时 `try_table_open` 失败则将其从存活集合移除。
5. 子项在 `build_simple_rel` 中继承父关系的 nulling/lateral 信息，经 `apply_child_basequals` 翻译父限制条件；翻译后若化简为 false/NULL，立即标记 dummy，供后续裁剪跳过。模型及目录数据留在本次规划生命周期内，不需跨后端锁保护。

从实现上说，这些函数有两个共同的关注点。一是**尽力避免对规划过程的成本有意外影响**：`get_relation_info` 只读 relcache，不读数据页；索引列表通过 `RelationGetIndexList` 拿到已缓存的 OID 列表再逐个处理；统计信息只是收集对象的元数据（列表），具体的选择率在估算时再查。二是**尽早剪掉不可能的部分**：分区裁剪在展开时就把不匹配的分区去掉；父约束翻译到子关系后若恒假就标 `dummy`；无法打开的已 detach 分区直接跳掉。这样后面枚举连接时就不会在「不存在的子关系」上浪费搜索。

从实现上说，这些函数有两个共同的关注点。一是**尽力避免对规划过程的成本有意外影响**：`get_relation_info` 只读 relcache，不读数据页；索引列表通过 `RelationGetIndexList` 拿到已缓存的 OID 列表再逐个处理；统计信息只是收集对象的元数据（列表），具体的选择率在估算时再查。二是**尽早剪掉不可能的部分**：分区裁剪在展开时就把不匹配的分区去掉；父约束翻译到子关系后若恒假就标 `dummy`；无法打开的已 detach 分区直接跳掉。这样后面枚举连接时就不会在「不存在的子关系」上浪费搜索。

从实现的组织上看，关系建模是在 `query_planner` 的开头一批步骤完成的（`setup_simple_rel_arrays` → `add_base_rels_to_query` → 章的 `build_simple_rel`，其间处理继承/分区展开）。建模过程很依赖 relcache/syscache 缓存（读取快的来源），并且对统计缺失有稳妥的默认值：没有统计（`pg_statistic` 里没有条目）就用选择率默认值，这保证建模不会因为「没 ANALYZE」而失败，只是估计可能不准。

## 一次操作里数据怎么变


### `build_simple_rel`：建一个基表关系

`query_planner` 先 `setup_simple_rel_arrays` 分配 `simple_rel_array`（按 rtable 下标），然后 `add_base_rels_to_query` 遍历 jointree 的每一个 RTE，对每个实际参与的关系调 `build_simple_rel(root, relid, parent)`。它做：
1. 分配一个 `RelOptInfo`，设 `relid`、`reloptkind`（基表），`relids` 是只含这个 relid 的 Bitmapset。
2. 若有父关系（`parent` 是父的 RelOptInfo，在继承/分区展开时用），从父继承一些性质（`reltarget` 的某些部分、security level 等）。
3. 处理 RTE 类型：`RTE_RELATION` 时调用 `get_relation_info` 读 relcache（见下）；`RTE_SUBQUERY` 时从子查询的目标列表建 `reltarget`；`RTE_FUNCTION` 时从函数返回的列类型建 `reltarget` 与估计行数（`func->funccost` 或 `rows` 估计）；`RTE_CTE`、`RTE_VALUES` 等类似地按返回列建。
4. 对基表设置 `reltarget`（各列的类型 OID、typmod、collation、Varno 等），把 `baserestrictinfo` 先留空（随后由条件分发填）、设置估计行数（基表用 `set_baserel_size_estimates`，经过 clauselist_selectivity 估算）。
5. 对带继承标志（`rte->inh`）的关系，稍后调用 `expand_inherited_rtentry` 展开成若干子关系。

### `get_relation_info`：从 relcache 装载物理事实

拿关系的 relcache entry（用 `RelationIdGetRelation` 或已有锁的 `relation_open` 的方式），read `rd_rel` 字段：`relpages`、`reltuples`、`relisshared`、`relkind`、`relispopulated` 等。把 `rel->rd_rel->relpages` 与 `reltuples` 的处理考虑为 0（未分析）时的默认：如果从没 VACUUM/ANALYZE 过，估计用默认页数/行数（比如 10 页或按磁盘大小估算）。索引列表：遍历该表在 relcache 里记录的所有索引（`RelationGetIndexList`），对每个索引打开它（带 AccessShareLock 或该事务的锁），读 `rd_index` 与 `rd_opfamily`/`rd_indoption`、`rd_indexprs`、`rd_indpred` 等，构造 `IndexOptInfo`。统计：`get_relation_statistics` 读 `pg_statistic_ext` 里属于该表的统计对象（用于扩展统计与表达式统计）。外键/约束：对连接顺序的推断（比如唯一键可以消除某些连接）需要读约束信息。

### 展开继承/分区

`expand_inherited_rtentry` 对一个 `rte->inh` 的关系：先找出它的子关系（`find_all_inheritors` 返回所有后代 OID；分区表则通过 `partition_directory` 取分区）。对于分区：先做静态裁剪 —— 用父表上的约束（`rel->baserestrictinfo` 里涉及分区键的条件）对每个分区做 `get_matching_partitions`，只留可能匹配的分区。它给每个存活子分区在 `root->parse->rtable` 里追加一个 RTE（RTE_RELATION，带 `inh = false`），在 `append_rel_list` 里加 `AppendRelInfo`（父 relid、子 relid、列映射），并 `build_simple_rel` 建立子关系模型；子关系上会应用翻译后的约束（`apply_child_basequals` 把父约束按列映射翻译成子表的表达式，再交给子关系的 `baserestrictinfo`）。翻译后若条件化简为假/空（`dummy`），这个子关系被标 `rel->dummy = true` 且在之后被跳过。若子分区在并发下已被 detach（`try_table_open` 失败），把它从存活集合中去掉，不报错。

### 约束的分发（在基础关系建好后）

`deconstruct_jointree` 遍历 jointree，把条件按「它引用哪些关系」分成三类：只引用单个关系的（`RestrictInfo` 加到该关系的 `baserestrictinfo`）、引用两个关系以上的（作为连接条件，进 `joininfo`）、以及可能化的等价类（常量 = Var 之类 → `EquivalenceClass` 与 `EquivalenceMember`）。这一步也计算每个 `RestrictInfo` 的 `security_level`、是否 `leakproof`、是否可推送/可并行。它发生在建好基础关系之后、连接搜索之前。

### 建模的边界

这条流水线只产出「关系模型与估算」：`RelOptInfo` 的 `rows`/`pathlist`、`IndexOptInfo`、约束列表、目录信息。它不枚举连接（那是 `make_one_rel` 的 `join_search` 的事）、不生成大多数访问路径（`add_path` 在下一步做）、不比较代价（路径生成时由 `cost_*` 函数）。分区裁剪在优化期只做静态的部分；运行期（`InitPlan` 的 `run-time pruning`）还会按参数值再剪一次。整个建模过程只在本次规划的内存上下文里，表结构的并发变化由本语句已拿到的锁（上层）与失效机制（relcache/syscache）兜底，规划器自身不给这些结构加锁。

## 边界与常见误解


- 以为 `RelOptInfo` 是「表」的模型：它可以是基表、连接结果、上层关系（分组/排序后的）、函数、子查询……它描述的是「关系」的一般概念，不只是物理表。
- 以为规划器读表数据来算代价：不，它读的是 `pg_class` 的页数/行数估计与 `pg_statistic` 的统计（直方图、高频值、NDV），以及 relcache 里的索引定义；不读表数据、不读索引页。
- 以为继承/分区在规划时只是「展开成子表」：还要处理列映射（appendrel 的列翻译）、把父约束翻译到子表（可能使子关系变成 dummy）、分区静态裁剪、以及并发 detach 的宽容处理。
- 以为传统继承的父表与分区父表一样「本身不扫描」：不一样。传统继承中父表是一个成员（会包括它自身的行）；分区父表本身不存储行，只作为展开的父，不作为成员。
- 以为 `get_relation_info` 每次都读盘上的统计：它读的是 syscache/relcache（内存中的已加载项），实际统计的读在估算时从缓存里读；它本身也不做 ANALYZE 那样的计算。
- 以为 `IndexOptInfo` 包含索引的具体页内容：不，它是索引的定义（键、表达式、谓词、排序、唯一性、层数估计）。扫描阶段才去访问索引页。
- 以为分区裁剪只在规划时做：运行期还有 run-time pruning（用执行参数再剪一次），规划时的只是静态的部分。
- 以为估计行数不准会报错：不会。估计只是启发（统计不准 → 计划选得差，但不影响正确性），而且没有统计时用默认选择率。
- 以为建模期间要加表锁防止别人改：规划用的是已持有的锁（查询持有的 ACCESS SHARE 等）和系统缓存；DDL 的并发会发生，但由锁与缓存失效机制处理，与建模本身无关。

## 关键取舍


- **源码事实：**传统继承父项的物理大小留给 appendrel 汇总；分区父项递归加入存活子项并以父关系承载整体。**架构推论：**避免父子页数重复计入成本，同时保留成员层级；把每个子项都当独立 SQL 引用会破坏继承语义和统一输出列映射。
- **源码事实：**对子项翻译后的限制若为常量 false/NULL，会立即标为 dummy；遇到已裁剪掉或无法打开的分区也不继续建模。**架构推论：**尽早排除空成员可减少后续统计与候选路径工作；若延迟到最终路径选择才判断，所有上游关系组合会承受无效搜索成本。

- **模型即估计**：`RelOptInfo` 保存的是估计（行数、页数）而非实际值；规划因此很快，但也把准确性押在统计上。
- **继承/分区展开为子关系**：每个子关系各自估算、各自生成路径；代价是 `appendrel` 的列翻译、条件翻译与「父表是不是成员」等语义细节很多。
- **分区静态裁剪尽量早**：少建一个子关系模型、不搜索它；代价是裁剪只能在可用条件（含参数值）的范围内做，运行期还会再剪。
- **传统继承与分区不同的成员语义**：前者父表本身是成员，后者不是；代价是同一套代码要区分两种父关系（`relkind = PARTITIONED` 与传统 `inh`）。
- **索引信息来自 relcache 的定义而非数据**：容易拿、便宜；代价是「索引是否真的有用」要靠统计估算，不能直接知道实际分布。
- **条件分发与等价类推导**：大量等值条件能被复用（例如「a=b、b=c」可得 a=c）；代价是等价类与 RestrictInfo 的簿记（`left_em`、`security_level`）相当复杂。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/util/plancat.c` | `get_relation_info` | 把关系目录、索引、统计与存储估计装入 `RelOptInfo` |
| `src/backend/optimizer/util/plancat.c` | `get_relation_statistics` | 建立可用扩展统计对象的规划期描述 |
| `src/backend/optimizer/util/inherit.c` | `expand_inherited_rtentry` | 扩展继承/分区 RTE 并建立子关系及映射 |
| `src/backend/optimizer/util/relnode.c` | `build_simple_rel` | 初始化基础/append 成员 `RelOptInfo` 并装载关系信息 |

- `src/backend/optimizer/util/relnode.c`：`build_simple_rel`、`find_base_rel`、`build_join_rel`。
- `src/backend/optimizer/util/plancat.c`：`get_relation_info`、`get_relation_statistics`、`estimate_rel_size`。
- `src/backend/optimizer/util/inherit.c`：`expand_inherited_rtentry`、`apply_child_basequals`、`get_relation_constraints`。
- `src/backend/optimizer/util/restrictinfo.c`：`make_restrictinfo`、`distribute_restrictinfo_to_rels`。
- `src/backend/optimizer/path/costsize.c`：`set_baserel_size_estimates` 等行数估算。
- `src/include/nodes/pathnodes.h`：`RelOptInfo`、`IndexOptInfo`、`AppendRelInfo`、`RestrictInfo`、`EquivalenceClass`。

- `src/backend/optimizer/util/relnode.c`：`build_simple_rel`、`find_base_rel`、`build_join_rel`。
- `src/backend/optimizer/util/plancat.c`：`get_relation_info`、`get_relation_statistics`、`estimate_rel_size`。
- `src/backend/optimizer/util/inherit.c`：`expand_inherited_rtentry`、`apply_child_basequals`、`get_relation_constraints`。
- `src/backend/optimizer/util/restrictinfo.c`：`make_restrictinfo`、`distribute_restrictinfo_to_rels`。
- `src/backend/optimizer/path/costsize.c`：`set_baserel_size_estimates` 等行数估算。
- `src/include/nodes/pathnodes.h`：`RelOptInfo`、`IndexOptInfo`、`AppendRelInfo`、`RestrictInfo`、`EquivalenceClass`。

## 参考



- [PostgreSQL 文档：继承](https://www.postgresql.org/docs/current/ddl-inherit.html) —— 传统继承的查询语义
- [PostgreSQL 源码：inherit.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/inherit.c) —— 子关系与分区展开

- [PostgreSQL 源码：plancat.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/plancat.c)
- [PostgreSQL 源码：inherit.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/inherit.c)
- [PostgreSQL 源码：relnode.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/relnode.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)
- [PostgreSQL 文档：统计信息的使用](https://www.postgresql.org/docs/current/planner-statistics.html)

- [PostgreSQL 源码：plancat.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/plancat.c)
- [PostgreSQL 源码：inherit.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/inherit.c)
- [PostgreSQL 源码：relnode.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/relnode.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)
- [PostgreSQL 文档：统计信息的使用](https://www.postgresql.org/docs/current/planner-statistics.html)

## 与主核 / AI 的关系


`RelOptInfo` 与继承展开可作为主核关系目录建模的概念对照；数据结构与裁剪阶段须按主核实现确认。暂无直接 AI 对应。

关系建模是「把物理事实映射成统一可计算模型」的一步：索引不再是一页页数据，而是一条有键/有顺序/有代价的 `IndexOptInfo`；表不再是一堆行，而是行数/页数/列统计的估计。后续所有优化决策都在这个模型上进行。这与事实，分析任务里的「为每个数据源建立统一元数据与代价描述、然后在上面做计划选择（如分布式查询规划、向量索引检索的代价模型）」在结构上相似。

