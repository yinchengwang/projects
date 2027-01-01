---
project: postgres
feature: path-ranking
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/util/pathnode.c
    symbols: [add_path, set_cheapest, compare_path_costs]
---

# 路径支配与最优选择

<figure class="wiki-viz" data-viz="postgres-e08-path-ranking" data-kind="flow-chart" data-title="路径支配与最优选择：add_path、模糊代价与 set_cheapest"></figure>

## 一句话职责


路径排序机制为同一关系维护一组不可互相替代的物理实现候选，并在关系路径构造结束时标记后续连接或顶层规划所需的低成本代表。

`add_path` 把候选路径与 `RelOptInfo.pathlist` 中已有的路径逐维比较（disabled_nodes、启动/总代价的 1.01 模糊比较、pathkeys、required_outer、行数、parallel_safe），被支配的丢弃或删除、互不支配的并存；`set_cheapest` 从候选里选出 `cheapest_startup_path`/`cheapest_total_path` 并按参数集合记录 `cheapest_parameterized_paths`；`add_partial_path` 对并行部分路径做类似处理。

## 先讲个场景


在路径生成、连接搜索里，优化器会不断产生候选路径：同一个关系，顺序扫描一条、索引扫描两条、位图扫一条；同一个 joinrel，嵌套循环、哈希、合并各有若干条。这些路径都要放进 `RelOptInfo` 的 `pathlist`。但一条路径的优劣不是「总代价」一个数字能说清的：
- 一条路径**开始得很快**（启动代价低）但总代价高 —— 对 `LIMIT 10` 这类只取前几行的查询，这可能是更好的选择。
- 另一条路径的**输出已经按连接键排序** —— 上层若是合并连接或 `ORDER BY`，这条路径可能省掉一次排序。
- 第三条是一条**参数化路径** —— 它不能单独执行，但作为嵌套循环的内侧、按外层给出的值去走索引时非常高效。
如果 `pathlist` 只留「总代价最低」的那一条，后面这些场景就会失去合适的候选。所以 PostgreSQL 的做法是：**保留一组互不「支配」的路径**。`add_path` 把新路径与已有候选逐项比较；如果某条已有路径在所有维度上都不比新路径差（且至少一项更好），新路径被丢弃；反过来，新路径支配了某些已有路径，就把它们删掉；谁也不能支配谁的，就都保留。
比较的维度包括：被禁用的计划节点数、启动代价与总代价、输出排序（`pathkeys`）、参数化需求（`required_outer`）、估计行数、以及是否并行安全。代价比较用一个 **1% 的模糊门槛**（相差不到 1.01 倍视为相等）来避免浮点误差让计划「抖动」。
另一头，`set_cheapest` 从保留下来的候选里选出「总代价最低」与「启动代价最低」的路径（写入 `RelOptInfo` 的 `cheapest_*` 字段），以及按参数集合分组的参数化候选。这一页讲路径的支配规则、代价的模糊比较、`add_path`/`set_cheapest` 的流程、`pathkeys` 与参数化路径的比较方式。

## 数据结构长什么样


### `Path` 上参与比较的字段

参与「支配」判断的字段：`disabled_nodes`（这条路径里被禁用的计划节点个数 —— 例如被 `enable_*` 关掉但不得不用的节点；越少越好）、`startup_cost`、`total_cost`（启动与总代价）、`pathkeys`（输出排序，一个 `PathKey` 链表）、`param_info`（`ParamPathInfo *` —— 非空表示这条路径依赖外部参数；其中 `paramids` 与它所需的外层关系集合）、`rows`（估计的输出行数）、`parallel_safe`（能否安全并行）、`parallel_aware`、`parallel_workers`。还有一个「是否考虑启动代价」的上下文（`RelOptInfo.consider_startup`、`consider_param_startup` 为真时才会在比较中纳入启动代价）。

`RelOptInfo` 中与比较有关的部分：`pathlist`（候选路径链表，按（disabled_nodes, total_cost）有序 —— 让比较时可以提前停止）、`partial_pathlist`（并行部分路径）、`cheapest_total_path`、`cheapest_startup_path`、`cheapest_parameterized_paths`（按参数集合分组的廉价候选）。`ParamPathInfo` 里 `paramids`（哪些参数号）、`ppi_rows`（参数给定时的估计行数）、`ppi_clauses` 等等 —— 用来按 `required_outer` 比较与分组。

### 比较的「模糊」门槛

`STD_FUZZ_FACTOR` 是 `1.01`。代价比较（`compare_path_costs_fuzzily` 之类）用：

- `cost1 > cost2 * 1.01` → 认为 1 显著更差；`cost1 < cost2 / 1.01` → 认为 1 显著更好；
- 否则视为「差不多」（相等）。

它作用的两个方向：如果新路径的代价比旧路径「没高出 1%」，就当作相等 —— 接下来的比较维度（排序/行数/并行）决定去留；如果「没低出 1%」也同样视为相等。这样对于几乎相同的代价，旧路径（先来的）会更有优势（保留），从而让计划稳定。这个因子只在「代价比较」里用；「禁用节点数」与「行数」等是直接比较的。

### `PathKey`：一条排序需求

`PathKey` 描述「按什么排序」：`pk_eclass`（一个等价类，说明参与排序的是哪些列/表达式）、`pk_strategy`（排序操作符，如小于或大于 —— 正序/逆序）、`pk_nulls_first`（NULL 排前还是排后）、`pk_opfamily`（排序用的操作符族）。路径的 `pathkeys` 是一个 `PathKey` 链表：链表顺序就是「第一排序键、第二排序键……」的次序。比较两条路径的 `pathkeys` 时，看它们是否完全相同（同长度、同成员、同方向/空值序），或者一条是另一条的「前缀」（更少的排序键也能被上层的需求「部分满足」，如 Incremental Sort 的场景）。等价类的存在使得「按 a 排序」与「按 b 排序」在 a = b 时被视为一致 —— 这是 `pathkeys` 能跨等价类比较的基础。

### 为什么 `pathlist` 按「禁用节点数 + 总代价」有序

`add_path` 需要把新路径与已有候选逐个比较，并在「可以断定不可能被支配」时提前结束。如果候选按 `(disabled_nodes, total_cost)` 升序排列，那么当新路径在某条候选面前已经「代价上不更优」、且该候选在其它维度也未必差时，往后的候选代价只会更大 —— 比较可以就地结束。于是这个有序性既是「便于插入」也是「剪枝的加速结构」。除此之外，`RelOptInfo` 还缓存了几个「最便宜」的指针（`cheapest_total_path` 等），避免上层每用一次就重新扫一遍 `pathlist`。

## 机制是什么



`RelOptInfo.pathlist` 不是“按成本排序后的唯一路径”，而是依支配规则删减后的候选集。`add_path` 比较禁用节点数、启动/总成本、输出排序属性、外部参数化集合、行数和并行安全性：一个方案虽总成本低但启动成本高、排序较差或要求更多外关系时，另一个方案仍可能在某些上层组合中有价值。`Path` 因而保留的不是局部唯一赢家，而是后续可能需要的非支配方案。

本机制负责路径候选支配、`cheapest_*` 字段设置，不生成访问/连接候选（e05/e06）、不计算成本和基数（e09）、不构造 executor Plan（e12）。参数化路径只在兼容的 `required_outer` 条件下比较；`add_path` 将参数化路径的 pathkeys 视作空，避免把不适用于其调用场景的排序优势当作支配依据。

路径的「好坏」是多目标的：代价只是其中一维。不同的上层需求（LIMIT、排序、合并连接、参数化嵌套循环）让不同的路径各有价值，所以优化器维护的是一个**非支配候选集**（帕累托前沿的近似）而不是单一最优。支配判断与模糊门槛是让这件事可行且稳定的两个机制：前者让可以比较的维度都参与；后者防止微小代价差异导致的计划抖动。

路径的「好坏」是多目标的：代价只是其中一维。不同的上层需求（LIMIT、排序、合并连接、参数化嵌套循环）让不同的路径各有价值，所以优化器维护的是一个**非支配候选集**（帕累托前沿的近似）而不是单一最优。支配判断与模糊门槛是让这件事可行且稳定的两个机制：前者让可以比较的维度都参与；后者防止微小代价差异导致的计划抖动。

从另一角度说，`add_path` 的机制是一种「带模糊比较的多维支配过滤器」：它不试图定义「哪个路径最好」（那取决于上层需求），而是把「明显不会有用」的候选提前排除，把「各有长处」的留下。这样连接搜索与上层规划（分组/排序）的搜索空间就被控制了，同时又不至于因为裁剪过头而失去合适的计划。

## 怎么实现的



1. 每个候选由上游路径生成器提供；`add_path` 先对启动/总成本做模糊比较，源码定义 `STD_FUZZ_FACTOR` 为 1.01，避免微小浮点差异造成不稳定删选。`disabled_nodes` 数较少者优先于成本值。
2. 成本未能分出支配关系时，再比较 `pathkeys`、`PATH_REQ_OUTER`、行数和 `parallel_safe`。路径只有在成本、排序、参数需求、行数及并行安全等相关维度上不劣且至少有优势，才能淘汰旧项；交叉优势的路径会并存。
3. 被支配的旧路径从 `pathlist` 删除，新路径若被支配则不插入。列表维持按 disabled-node 数与 total cost 排序，以让后续比较较早退出；安全可释放的 Path 节点立即回收，IndexPath 及仍属于其他 parent 的 Path 不擅自释放。
4. `set_cheapest` 遍历留存列表，分开选无参数化路径的最低 startup 与 total cost；成本相等时偏好更好的 pathkeys。参数化候选按 `required_outer` 的包含关系比较，收集不同有用参数化的代表。
5. 若没有无参数化路径，`cheapest_total_path` 回退为参数最少且总成本最低的参数化候选；`cheapest_startup_path` 仍为 NULL。上层连接搜索可从参数化候选中选择可由其外侧关系提供所需参数的路径。

实现上，`add_path` 是一个「带早退的循环」：因为 `pathlist` 使终按（disabled_nodes, total_cost）递增，当遇到一条既不在代价上被新路径支配、又在其他维度上也不比新路径差的路径时就可以结束（不必要继续）。对每条候选，比较分为「代价模糊比较」与「其他维度的比较」两段：前者用乘法判断，后者用「路径键（pathkeys）的子集/优」`pathkeys` 的优劣判断，以及参数集合的包含关系。

被淘汰的路径会被立即回收 —— 但要检查它是否被别的对象引用（例如 `IndexPath` 的 `indexinfo` 可能被多个路径共享？更准确的是某些 Path 可能是某个 relation 的 path 同时还被别的结构引用：如 SubqueryScan 的子路径、或者 IndexPath 被另一个 IndexPath 的 indexonly 变体引用）。源码用 `is_indexed_path` 与「path 是否属于别的 parent」来判断可否释放。

实现上，`add_path` 是一个「带早退的循环」：因为 `pathlist` 使终按（disabled_nodes, total_cost）递增，当遇到一条既不在代价上被新路径支配、又在其他维度上也不比新路径差的路径时就可以结束（不必要继续）。对每条候选，比较分为「代价模糊比较」与「其他维度的比较」两段：前者用乘法判断，后者用「路径键（pathkeys）的子集/优」`pathkeys` 的优劣判断，以及参数集合的包含关系。

被淘汰的路径会被立即回收 —— 但要检查它是否被别的对象引用（例如 `IndexPath` 的 `indexinfo` 可能被多个路径共享？更准确的是某些 Path 可能是某个 relation 的 path 同时还被别的结构引用：如 SubqueryScan 的子路径、或者 IndexPath 被另一个 IndexPath 的 indexonly 变体引用）。源码用 `is_indexed_path` 与「path 是否属于别的 parent」来判断可否释放。

实现还依赖一个与内存有关的小设计：「Path 对象归谁所有」。同一条路径对象可能被多个地方引用（例如 `IndexPath` 被 `bitmap` 路径引用，或者子查询扫描的子路径），所以删除与被拒绝的路径不一定能立刻释放；源码会检查它是否仍被别的 parent 或结构持有，能释放时才 `pfree`。这在大量候选中对控制内存很重要。

## 一次操作里数据怎么变


### `add_path`：与已有路径逐一比较

`add_path(RelOptInfo *parent_rel, Path *new_path)` 的流程：

1. **参数化路径的判断**：若 `new_path->param_info != NULL`，它只与 `pathlist` 里「`param_info` 的 `paramids` 与其兼容（相同集合、或其子集/超集关系）」的路径比较。对于参数化路径，「排序优势」不被当作保留理由（比较时把 pathkeys 视作空）—— 因为这样路径是给嵌套循环当内侧用的，内侧的排序对上层没有直接价值。
2. **与 `old_path` 比较**：按顺序（列表已按 disabled_nodes + total_cost 排序）遍历 `pathlist`：
   - 若旧路径支配新路径（旧的不差且至少一项好）→ 新路径被拒，返回（释放新路径，若安全）。
   - 若新路径支配旧路径 → 记下要删掉旧路径（`delete_old`）。
   - 若互不支配 → 继续比下一条。
3. **决定**：若新路径没有被任何旧路径支配，把它插入列表，并把标记为删除的旧路径移除（释放它们 —— 如果这些 Path 不是「还被别的 parent 引用」的，比如 IndexPath 可能也是另一个关系的索引路径的话不释放）。若顺序允许，按「disabled_nodes 与 total_cost」插入到合适的位置（保持有序）。
4. 对 `new_path` 的「支配」判断还要看：新路径是否有可能在某些特殊用途上比旧路径好（如它满足某些 `pathkeys`、或它的 `required_outer` 更少）。

比较的细节（`compare_paths` 或 `add_path` 内部的逻辑）大致是：先后比 `disabled_nodes`；再比总代价与启动代价（看 `consider_startup`：是否把启动代价当独立维度）；若分出胜负则结束。若代价维度未能分出（互有高低或都相等），则比：
- `pathkeys`：谁提供更多的排序信息（或更少的排序 / 「更有用」）；参数化路径不作此比。
- `required_outer`：参数需要的集合（更少/更小的更好 —— 子集可以被用的场景更多）。
- `rows`：同样条件下返回更少行更好？
- `parallel_safe`：能安全并行的优于不能的。
只有占据所有维度都不劣、且在某维度显著更优，才算支配。

### `set_cheapest`：标出最优

`set_cheapest(RelOptInfo *parent_rel)` 遍历 `pathlist`：
- 记录 `cheapest_startup_path`（`startup_cost` 最小，用模糊比较；相等时偏好更好的 pathkeys）与 `cheapest_total_path`（`total_cost` 最小）。
- 若路径是参数化的（`param_info` 不为空）：把它加入 `cheapest_parameterized_paths`（按 `required_outer` 区分，每组留最便宜的；可能多组）。
- 如果 `pathlist` 里根本没有无参路径（特殊情形），`cheapest_total_path` 回退到参数化候选里「参数最少且最便宜」的那条，`cheapest_startup_path` 置空。
- 无参路径的最优被用于「一般选择」（例如没有特殊要求时上层用的 default 路径）；参数化候选留给连接搜索。

### `add_partial_path`：并行路径的类似过程

并行部分路径（`partial_pathlist`）用 `add_partial_path` 加入：比较的规则与 `add_path` 类似，但关注的是部分路径（它的输出只有全部数据的一部分、将被 Gather 汇合），且不会与普通路径混在一起比较。每条部分路径有它的 `parallel_workers` 与代价。「并行路径可以跟普通路径组合」时（如 Gather 放在普通路径之上）由上层（`create_gather_path`）来处理。

## 边界与常见误解


- 以为 `pathlist` 里最后只剩最便宜的那条：不 —— 它是「非支配候选集」，能保留多条（有不同排序、不同启动代价、不同参数化需求的）。
- 以为「支配」就是总代价更低：不 —— 支配是多维比较（disabled_nodes、代价、排序、参数、行数、并行安全），一方在所有维度不差且至少一项更好才算支配；如果互有高低，两者都保留。
- 以为代价比较是阶的：它用了 1% 的模糊门槛；相差 1% 以内视为相等（然后看其他维度）。
- 以为参数化路径可以靠「输出排序」获得保留：不 —— 对参数化路径，排序优势不参与支配判断（它当内侧用，排序无用）。
- 以为 `cheapest_total_path` 总是无参的：特殊情形（没有任何无参路径）会回退到一个参数化路径；正常情况是无参中最便宜的。
- 以为 `set_cheapest` 之后`pathlist` 只剩一条：不，`pathlist` 仍保留其他非支配候选，`cheapest_*` 只是标记（指针）。
- 以为被淘汰的 Path 会一直留着占内存：若安全（不属于别的父关系等）会立即释放；IndexPath 等例子有例外。
- 以为支配判断与「输出的行数」无关：行数也参与（在代价相当时的比较维度之一）—— 更少行通常更好（后续节点的处理更少）。
- 以为排序（pathkeys）优势一定让路径胜出：只在代价相当时作为比较维度；代价明显更高时仍可能被淘汰（除非没有别的路径能满足排序需求）。
- 以为 add_path 的比较顺序可按任意：列表按（disabled_nodes, total_cost）排序，比较可以提前退出（当后面的路径已经完全不可能代表优势时）。

## 关键取舍


- **源码事实：**成本比较采用 1.01 的模糊门槛，降低舍入差异导致的候选抖动；代价是小于阈值的实际成本差异可能被视为相等。若精确比较所有成本，保留路径和最终计划更容易受浮点误差及平台细节影响。
- **源码事实：**以多维支配而非仅保留最低 total cost，保留低 startup、不同排序或参数化需求的候选；代价是 planner 要持有并比较更多 Path。若只留单一总成本赢家，LIMIT/merge join/参数化内连接可能失去更适合的输入路径。
- **源码事实：**参数化路径不以 pathkeys 获胜，且启动成本只在 `consider_param_startup` 开启时用于保留；这是压缩参数化候选集的策略。源码 caller `set_cheapest` 将参数最少路径作为 fallback，供无无参数化路径时继续规划；若把所有参数化路径都视为全功能候选，会扩大搜索和内存开销。

- **多维支配而不是只留最便宜**：让上层能按各自的偏好（排序/启动/参数化）选到合适的路径；代价是候选多、比较成本高。
- **1.01 模糊门槛**：计划稳定、不受浮点误差影响；代价是真正的 1% 差异被当作相同（可能选了略差的那条）。
- **参数化路径单独比、不享受排序优势**：缩小候选、匹配其用途；代价是有些参数化路径的排序价值被忽略（但它当内侧时本来也用不上）。
- **行数纳入比较**：相同代价下偏好「更少行」的路径；代价是行数估计不准时可能影响判断。
- **`cheapest_parameterized_paths` 分组保存**：连接搜索能查到「给定这组外层参数，最便宜的内侧路径」；代价是要维护多组。
- **被支配路径立即释放**：内存不浪费、规划时间短；代价是释放或保留的判断要小心（有些 Path 不能随手 pfree）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/util/pathnode.c` | `add_path` | 对新候选执行多维支配判定、删旧项或按顺序插入 |
| `src/backend/optimizer/util/pathnode.c` | `set_cheapest` | 从 surviving pathlist 中填充 startup/total/parameterized 代表 |
| `src/backend/optimizer/util/pathnode.c` | `compare_path_costs` | 按 disabled-node 优先级及指定 startup/total 准则做精确排序比较 |

- `src/backend/optimizer/util/pathnode.c`：`add_path`、`add_partial_path`、`set_cheapest`、`compare_path_costs`、`compare_path_costs_fuzzily`、`compare_pathkeys`、`compare_paths`。
- `src/backend/optimizer/util/pathnode.c` 内与参数化路径相关的比较/收录逻辑（`ParamPathInfo` 的使用）。
- `src/include/nodes/pathnodes.h`：`Path`、`ParamPathInfo`、`PathKey`、`RelOptInfo` 的最优路径字段。
- `src/backend/optimizer/path/costsize.c`：产生 `startup_cost`/`total_cost` 的代价函数（比较的输入）。

- `src/backend/optimizer/util/pathnode.c`：`add_path`、`add_partial_path`、`set_cheapest`、`compare_path_costs`、`compare_path_costs_fuzzily`。
- `src/backend/optimizer/util/pathnode.c` 中与参数化路径比较/收录的逻辑（`ParamPathInfo` 的使用）。
- `src/include/nodes/pathnodes.h`：`Path`、`ParamPathInfo`、`PathKey`、`RelOptInfo` 的最优路径字段。
- `src/backend/optimizer/path/costsize.c`：产生 `startup_cost`/`total_cost` 的代价函数（比较的输入）。

## 与主核 / AI 的关系


暂无直接对应。可将其理解为保留“对后续运算仍有价值”的多方案，而非每步贪心选一个局部赢家；不能据此推断主核具有同样的成本维度或模糊比较常量。

路径支配是「多目标剪枝」的具体实现：保留那些在某个维度上可能被需要的候选，丢弃被全面支配的；代价比较设一个模糊门槛以稳定决策。这种「按多维偏序做候选剪枝」的思路，对需要多目标权衡的系统是通用的（例如检索系统要在延迟、召回、结果多样性等维度间保留不同候选、再在最后按具体需求选择）。

## 参考


- [PostgreSQL 文档：查询规划器](https://www.postgresql.org/docs/current/planner-optimizer.html) —— 说明规划器在执行前选择计划的职责。
- [PostgreSQL 官方源码：pathnode.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/pathnode.c) —— 支撑路径支配、成本比较与 cheapest 字段设置。

- [PostgreSQL 源码：pathnode.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/pathnode.c)
- [PostgreSQL 源码：costsize.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/costsize.c)
- [PostgreSQL 文档：EXPLAIN 与代价参数](https://www.postgresql.org/docs/current/using-explain.html)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

