---
project: postgres
feature: equivalence-and-order
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/path/equivclass.c
    symbols: [process_equivalence, generate_base_implied_equalities]
  - path: src/backend/optimizer/path/pathkeys.c
    symbols: [make_canonical_pathkey, truncate_useless_pathkeys]
---

# 等价类与排序传播

<figure class="wiki-viz" data-viz="postgres-e10-equivalence-and-order" data-kind="flow-chart" data-title="等价类与排序传播：EquivalenceClass 与 PathKey"></figure>

## 一句话职责


等价类把可证明相等的表达式归一为共享成员集合，再将这种关系传播为可用于连接、索引顺序与排序消除的 PathKey 属性。

等价类（`EquivalenceClass`）把查询里的等值条件归一为「值相等」的表达式成员：`process_equivalence` 把可合并的等值（类型、操作符族、collation、安全等级与外连接域允许）吸收进 EC（合并/加入/新建，合并时旧 EC 用 `ec_merged` 指根不释放），`generate_base_implied_equalities` 由含常量的 EC 生成「成员 = 常量」限制、由无常量 EC 生成同关系链式等式与连接等式，`make_canonical_pathkey` 以 (canonical EC, opfamily, 方向, NULL 序) 共享 PathKey，`truncate_useless_pathkeys` 与 `pathkey_is_redundant` 剪去不被上层需求使用或没有区分度的排序键。

## 先讲个场景


一个常见的查询是「三张表按等值列连起来」：`WHERE a.id = b.aid AND b.k = c.k AND a.id = 5`。优化器要决定连接顺序、选哪些索引、要不要排序。它能做出这些决定，靠的是能从这些等式里**推导**出更多信息：
- 从 `a.id = b.aid` 与 `b.aid = c.ck` 推出 `a.id = c.ck`（传递性）。只有这样，当把 `a` 与 `c` 直接连接（跳过 `b`）时才知道它们有等值条件。
- 从 `a.id = 5` 与 `a.id = b.aid` 推出 `b.aid = 5` —— 于是对 `b` 的扫描可以用 `aid = 5` 这个限制，哪怕原查询里没写。
- 既然「按 `a.id` 排序」与「按 `b.aid` 排序」在等值意义下是同一个顺序，那么对 `a` 用索引扫描得到的排好序的结果，上游若需要按 `b.aid` 排序就可以直接利用，不必再排一次。
这些推导由**等价类**（`EquivalenceClass`，EC）来做。EC 是「一组值相等的表达式」的集合，由等值条件（`=`）构造：每次处理一个等值条件，就把它的两边并到同一个 EC（若已有则合并两个 EC，若都没有则新建）。
与它配套的是 **PathKey**：一个排序键的规范表示 = (EC, 排序操作符族, 方向, NULL 顺序)。因为 EC 把不同的列归到「同一个值」，PathKey 也就把「按 a 排」与「按 b 排」归成同一个 —— 路径之间比较排序、需求是否已被满足，只要比较 PathKey 即可。
这套东西有两个方向上的作用：**推出条件**（由 EC 生成「成员 = 常量」「成员 = 成员」的等式，供连接与索引匹配使用）与**传递排序**（由 EC 把某路径的输出顺序「翻译」为上游能认的顺序）。这一页讲：`EquivalenceClass`/`EquivalenceMember`、`process_equivalence` 的合并规则、`generate_base_implied_equalities`、PathKey 与 `make_canonical_pathkey`、查询排序需求的生成、`truncate_useless_pathkeys`、以及 EC 在连接与索引中的用途。

## 数据结构长什么样


### `EquivalenceClass`（EC）

定义在 `pathnodes.h`：`ec_opfamilies`（这个 EC 依据的操作符族列表，可能有多个 —— 例如既有 btree 的也有 hash 的）、`ec_collation`（排序规则）、`ec_members`（`EquivalenceMember` 链表）、`ec_sources`（导致这个 EC 的 `RestrictInfo` 列表，原条件）、`ec_derives`（由这个 EC 派生出的等值条件 `RestrictInfo`）、`ec_relids`（成员涉及的关系集合）、`ec_has_const`（是否含常量成员）、`ec_has_volatile`、`ec_below_outer_join`（它是否在外连接下面 —— 其推导不能越过外连接）、`ec_broken`（是否无法归一：比如缺跨类型的等值操作符）、`ec_merged`（若被合并到别的 EC，指向它）、`ec_constvalues`（`ec_has_const` 时的常量值）、`ec_jdomain`（JoinDomain：常量成员的作用域 —— 哪个连接域内这个常量才有效）。还有一个常用的规范约束：EC 的「成员」里不能有两个同属一个基础关系的成员（它们会被生成一个基础约束 `member1 = member2`）。

### `EquivalenceMember`

每个成员是一个表达式：`em_expr`（`Node *` —— Var、Const 或其它表达式）、`em_relids`（它依赖的关系集合）、`em_nullable_relids`（它可能被外连接变成 NULL 的那些关系 —— 影响推导能否成立）、`em_is_const`（是否常量）、`em_is_child`（是否属于某个继承子关系）、`em_datatype`、`em_jdomain`（所在 JoinDomain）。成员的表达式可指向一个关系（Var），也可以任意表达式（如 `upper(x)` 与一个常量等价 → 生成关于表达式的约束）。

### `PathKey` 与它的共享

`PathKey` 的结构：`pk_eclass`（一个 `EquivalenceClass *`，规范化的根）、`pk_opfamily`（排序操作符族）、`pk_strategy`（正序/逆序的 `StrategyNumber`）、`pk_nulls_first`、`pk_opfamily` 与 `pk_ordering`。**canonical PathKey 的共享**：`make_canonical_pathkey` 在 `root->canon_pathkeys` 里查找「相同 (canonical EC, opfamily, strategy, nulls_first)」的 PathKey，有就返回、没有就创建。因为 PathKey 会被大量使用与比较（每个路径的 pathkeys 列表），复用同一个对象使「两个路径的排序相同」可以退化为指针（列表）比较。

### 用于比较需求的「排序需求集合」

`root` 上有一组 pathkeys 供匹配：`query_pathkeys`（最终输出顺序）、`group_pathkeys`（分组）、`distinct_pathkeys`（去重）、`window_pathkeys`（窗口）、`sort_pathkeys`（内部排序需求）、`setop_pathkeys`（集合运算）。`pathkeys_contained_in(a, b)`（判断 a 是否为 b 的前缀/子序列）用于「需求能否被已有顺序满足」；`truncate_useless_pathkeys` 用这些需求把路径的 pathkeys 截短到「有用」的部分。

### JoinDomain 与常量作用域

`JoinDomain`（`jdomain`）是给「等值推理」划作用域的辅助结构：它记录一组关系与它们之间可用的连接域。常量成员（`= 5` 这样的条件）只有在同一个连接域内才能用来约束 EC 中其它成员 —— 例如外连接的空值侧、不同连接层级之间，常量相等并不意味着「另一个成员也等于这个常量」。`EquivalenceClass` 的 `ec_jdomain` 与 `EquivalenceMember` 的 `em_jdomain` 记录这一点；`generate_base_implied_equalities` 与连接等值推导在生成条件时也按域来限制范围。`em_nullable_relids` 是类似的安全网：它列出哪些关系可能把该表达式置为 NULL，从而判断「在某个外连接之后，这个等值还成不成立」。这些字段的存在说明：等价类的「值相等」结论只在特定范围内有效，推导时必须带上这个范围。

## 机制是什么


`EquivalenceClass`（EC）由操作符族、collation、成员表达式及来源条件等组成；mergejoinable 等式只有在表达式/数据类型匹配、操作符族一致且安全级别允许立即执行时才可并入。完成合并后，规划器生成基础约束和跨关系连接的 implied equalities，不必在每个 join 顺序上重复使用原始相等条件。常量成员会产生 `member = const` 限制，普通多关系成员在关系可用时产生连接等式。

`PathKey` 用 EC、排序 opfamily、比较方向和 NULL 顺序描述路径输出顺序；同一 canonical EC 可表明两个排序项在相等意义上冗余，常量受限的 EC 也可能令排序键无区分力。此页负责等式归一、pathkey 传递及冗余顺序消除，不负责候选路径支配/最终 cheapest 选择（e08）或谓词一般逻辑证明（e11）。EC 合并完成后才可创建 canonical PathKey，避免已有路径键指向非 canonical 成员。

等价类背后的数学很简单：等值（在同一个操作符族里）是一个等价关系，所以可以像并查集那样把「值相等」的表达式归到一起，用一个代表（canonical EC）来问「这两个表达式是不是同一个值」。一旦能问这个问题，很多推理就都变成它的实例：「这个列有没有等于某个常量」「这两个关系之间有没有可用的等值连接条件」「这条路径的排序是否满足那个需求」。所以 EC 的价值不在「存储」而在「让优化器在整条规划中复用一个统一的等价关系」，避免了在每个连接顺序、每条索引路径上都重新推导。

## 怎么实现的


1. `process_equivalence` 仅检查适合 merge 的等式；若条件带非零 security level 且表达式非 leakproof，则拒绝吸收，避免将安全策略允许延迟的谓词提前执行。表达式先按所需类型/collation canonicalize，再查找匹配 opfamily 与 collation 的 EC。
2. 两端已在同一 EC 时记录 source；分别位于不同 EC 时，在允许合并阶段将成员、来源、派生子句和 relids 并到目标 EC，将被并 EC 通过 `ec_merged` 指向目标而不立即释放，以免悬空 PathKey；只有找到一侧时新增另一成员，均未命中则新建双成员 EC。
3. `generate_base_implied_equalities` 标记 `ec_merging_done`，然后按是否含常量生成基础限制等式；无常量 EC 对同一基础关系的成员生成足够连接它们的链式等式，并把相关 EC 索引登记到 base rel。缺少跨类型 equality operator 时标记 `ec_broken`，后续回退到原始 source RestrictInfo。
4. `make_canonical_pathkey` 要求 EC 合并完成，追随 `ec_merged` 到 canonical EC，再以 EC/opfamily/cmp type/NULL 顺序查找或创建共享对象。PathKey 列表可用指针身份快速比较。
5. `truncate_useless_pathkeys` 检查查询 ORDER BY、窗口、setop、GROUP BY、DISTINCT 和 merge join 哪些需要前缀或成员顺序；只保留被这些需求使用的键。常量 EC 或重复 EC 项由 `pathkey_is_redundant` 判为不增加排序区分度。

从实现角度，EC 的构造分两段：先「吸收」（`process_equivalence`，随约束分发的遍历进行）把原始等值条件归并成 EC；再「生成」（`generate_base_implied_equalities` 及其 join 版本）从 EC 产出可用的 `RestrictInfo`（基础约束、连接条件）。这个「吸收—生成」的两段是为了让对 EC 的所有推导都能一次性做完 —— 也解释了为什么 `ec_merging_done` 这个标志存在：在合并完成前生成的 canonical pathkey 可能指向一个马上会被合并掉的 EC（就错了）。

还有安全与语义的边界：带安全屏障等级的条件（`security_level > 0`）只有在表达式 leakproof 时才允许吸收；外连接下方的 EC 推导不能越过空值扩展（`ec_below_outer_join`、`em_nullable_relids`）；常量成员的作用域由 `JoinDomain` 限定。这些检查表明，EC 不是「纯逻辑的等式集合」，而是带「在什么位置、什么条件下才成立」的语义。

## 一次操作里数据怎么变


### 构造：`process_equivalence`

`make_one_rel`（在连接搜索之前）会遍历 rel 的RestrictInfo 里可充当连接条件的等值项，对每个调 `process_equivalence(root, &restrictlist, rinfo, nulls_first)` —— 但只对那些「是 mergejoinable 等值」的条件（两个表达式可由某个等值操作符关联，且类型/排序规则一致或可转换）。流程：
1. **语义检查**：如果这个条件的 `security_level > 0`（它来自带安全屏障的视图，需要「不能泄漏信息」才能对外求值），而表达式不是 leakproof —— 就不能把它吸收进 EC（因为把它提前到外部执行可能泄漏）。也要检查它的 `outer_relids` 是否适合（外连接空值侧的等值不能随便归一）。
2. **规范化**：把两边的表达式按 EC 的「操作符族需要的类型」处理（`canonicalize_ec_expression`：cast/relabel/collate，让两边类型一致）—— 这一步决定了能否与已有 EC 的成员「认出是同一个表达式」。
3. **在 EC 中查找**：对 left、right 分别检查是否已有一个 EC 包含这样的成员（按表达式、类型与 collation 匹配，且该 EC 的 opfamilies 兼容）。`process_equivalence` 会处理三种情形：
   - **两边都已在某个 EC**（可能是同一个 EC，也可能是两个不同的 EC）：把两个 EC 合并（`merged_ecs`）：把被并的成员的来源/派生/引用计数并入目标 EC；被并的 EC 标 `ec_merged` 指向目标（不立刻删掉，因为 PathKey 可能引用旧 EC，要通过它找到 canonical 的）。
   - **只有一边在某个 EC**：把另一边作为新的 `EquivalenceMember` 加入该 EC（要检查是否「同一个基础关系已有成员」的话则要特殊处理 —— 生成一个基础约束而不是直接加成员）。
   - **两边都不在**：新建一个 EC（成员 = 两边），`ec_sources` 记这个条件。
4. 若最终被吸收，这个 `RestrictInfo` 会被标记为「已经被 EC 覆盖」（`rinfo->mergeopfamilies` 等），在连接条件生成时作为 EC 的派生而不是单独用。

### 生成条件：`generate_base_implied_equalities`

构造完所有 EC 后（`ec_merging_done = true` 之后才允许 `make_canonical_pathkey`），对每个 EC 调 `generate_base_implied_equalities_for_ec` 一类逻辑：
- **含常量的 EC**：`ec_has_const` 时，对每个（非 const 的）成员生成一个「member = const」的 `RestrictInfo`（作为相应关系的基础约束），放进该关系的 `baserestrictinfo`（或者作为 join clause）。这使「间接的常量约束」可用于索引选择。常量成员还受 `JoinDomain` 限制：只有当该关系在对的连接域内时，这个「= const」才成立。
- **无常量的 EC**：对同一基础关系的多个成员生成链式的等式（`member1 = member2`），作为该关系上的基础约束；此外为连接产生等值条件 —— 在 `generate_join_implied_equalities` 中，给某个 join 对（rel1, rel2）生成「两边成员之间的等值条件」，这是连接条件（可在哈希/合并连接里用）。
- **`ec_broken`**：若某 EC 在归一时发现缺少跨类型的等值操作符（无法把它翻译成可用的条件），标 `ec_broken`，后续对该 EC 的推导回退到用原始 `ec_sources`（不推导，至少不丢）。

### 排序需求：从查询到 PathKey

`subquery_planner` 在建好 base rel 之前要做 `make_pathkeys_for_sortclauses` 之类：把 `Query` 里的 `sortClause`（ORDER BY）、`groupClause`、`distinctClause`、`windowClause` 的排序部分翻译成 `PathKey` 列表。做法是：对每个排序项表达式，找它所在的 EC（没有就 `process_equivalence`/新建一个单成员 EC），然后 `make_canonical_pathkey(root, ec, opfamily, strategy, nulls_first)`。这些列表存进 `root->query_pathkeys`、`root->group_pathkeys` 等（也在 `root` 的查询层上）。

对一条候选路径（例如索引扫描的某条）：它的 `pathkeys` 由索引的键序生成（`build_index_pathkeys`：索引的每一列对应一个 EC，方向按索引定义 / 反向扫描）。`pathkeys_contained_in(pathkeys_needed, path_pathkeys)` 判「路径的输出顺序是否已满足需求」—— 若是，上层不必再加 Sort；若只满足前缀，可考虑 Incremental Sort。

### 截断：`truncate_useless_pathkeys` 与冗余

`truncate_useless_pathkeys(root, rel, pathkeys)`：遍历 `pathkeys`，逐个看它（作为前缀）是否被某个需求用到（query_pathkeys、group_pathkeys、distinct_pathkeys、window_pathkeys、setop_pathkeys、merge join 的 pathkeys）；一旦某一下标之后的键不再被任何需求需要，就截掉（保留到最大有用长度）。另外 `pathkey_is_redundant` 判断一个 pathkey 是否不增加区分度（其 EC 是常量，或与列表中前面的 EC 相同）；是则去掉。这样保留的 pathkeys 既足以让上层「认出来」（我是有用的排序），又不冗长。

### 使用：连接、索引、排序

- **连接条件**：`make_join_rel` 里 `generate_join_implied_equalities` 会基于 EC 给这个连接对生成等值条件；`add_paths_to_joinrel` 中判断「能否用哈希/合并连接」的等值条件也来自 EC（mergeclauses）。
- **索引匹配**：`create_index_paths` 里用 EC 判断「某个列与某个连接条件/常量在同一类」→ 索引可用；也能生成「按 EC 排序」的 index pathkeys。
- **路径的排序比较**：`add_path` 比较 pathkeys；`grouping_planner` 的 `create_ordered_paths`/`create_distinct_paths` 检查路径 pathkeys 是否满足需求，以决定是否加 Sort。

## 边界与常见误解


- 以为等价类只是「把等号两边的列放在一起」：它还携带操作符族、collation、类型、常量、安全等级、外连接域等；这些约束决定「这个等值能不能用来推导、能不能跨关系传播」。
- 以为任何 `=` 条件都能进 EC：不。它必须是 mergejoinable 的（属于某个等值操作符族且两边可比较），带安全屏障等级的条件还要求表达式 leakproof，否则会被拒绝吸收。
- 以为 EC 合并不需要在意「不存在的等值操作符」：若两边类型不同且没有对应跨类型等值操作符，这个 EC 会 `ec_broken`，推导回退到原始条件（不能把它们随意当等价）。
- 以为「合并了 EC 就可以扔掉被并的 EC」：不 —— 它标记 `ec_merged` 指向目标，因为已有的 PathKey/引用仍可能指向它；`make_canonical_pathkey` 会追到根。
- 以为 PathKey 只是「列名 + 方向」：它是 (canonical EC, opfamily, strategy, nulls_first) 的共享对象；一样的排序由同一个 PathKey 表示。因此「按 a 排」与「按 b 排」在 a = b 时是同一个 PathKey。
- 以为排序需求靠名字匹配：不 —— 靠 pathkeys 的包含关系（前缀/子序列），这需要排序键的表达式在 EC 里归一。
- 以为常量成员的「= 常量」约束对所有关系都成立：受 `JoinDomain` 限制 —— 外连接的空值侧、不同连接域中的常量并不「对所有成员」成立。
- 以为等值推导可以越过外连接/安全屏障：不可以；`ec_below_outer_join`、`security_level`、`em_nullable_relids` 等会限制推导的范围。
- 以为 `truncate_useless_pathkeys` 只去掉「没用的」：它也可能去掉「冗余的」（常量 EC、重复 EC 的排序键）；过度截断会让上层失去「用已有顺序免排序」的机会，保留太多则增加比较开销 —— 取舍。

## 关键取舍


- **源码事实：**EC 用普通成员列表合并，注释指出若性能成为瓶颈可考虑更优 UNION-FIND；当前简单列表减少结构复杂性，但查找/合并可能随成员数量线性增长。若换复杂并查集，需额外维护 canonical 指针和 PathKey/关系索引一致性。
- **源码事实：**等价类吸收后生成最少化的基础等式，而不是每个成员两两连接；无常量情形按同一 base rel 成员链式连等。跨类型 operator 不足会破坏推导不变量，标记 `ec_broken` 并回退原始条件，而不是丢弃语义约束。
- **源码事实：**`truncate_useless_pathkeys` 对 ORDER BY 等要求顺序前缀，对 GROUP BY/DISTINCT 则可利用不要求相同位置排列的已排序键；保留无用 pathkey 会增加比较/排序工作，过度截断则会丢失上层免 Sort 或 merge join 的机会。
- **源码事实：**EC 常量只在同一 JoinDomain 中匹配，且带安全延迟的非 leakproof 条件不会形成 EC；放宽作用域可能跨外连接或安全边界错误传播等式，代价远大于少一次优化机会。

- **等价类的并查式合并（用列表）**：实现简单直观；注释里提到若成为瓶颈可用更好的并查集结构 —— 代价是大 EC 的查找/合并可能线性增长。
- **合并后不释放被并的 EC（`ec_merged`）**：避免已有 PathKey 悬挂；代价是要通过跳转找到根、旧对象也要占内存（直到规划结束）。
- **由 EC 只生成最少化的等式**：同关系成员用链式连等、跨关系生成等值；代价是推导逻辑复杂（还要考虑常量/域）。
- **缺跨类型等值操作符时标 `ec_broken` 回退**：保证正确性；代价是这些 EC 不能参与推导（失去优化）。
- **安全等级/外连接域限制吸收**：防止把条件提前到不该求值的位置；代价是某些等值条件不能用（更少优化机会）。
- **canonical PathKey 共享**：比较快（指针）；代价是需保证所有创建都在合并完成后（否则会建出非规范的路径键）。
- **`truncate_useless_pathkeys`**：控制 pathkeys 长度（比较成本、候选的多样性）；代价是可能丢掉对某些上层有用的排序（需求集合之外的）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/path/equivclass.c` | `process_equivalence` | 检查等式可吸收条件并创建/扩充/合并等价类 |
| `src/backend/optimizer/path/equivclass.c` | `generate_base_implied_equalities` | 固定 EC 合并状态并生成基础限制等式、登记关系索引 |
| `src/backend/optimizer/path/pathkeys.c` | `make_canonical_pathkey` | 将排序需求映射到唯一 canonical EC/opfamily/方向/null 顺序键 |
| `src/backend/optimizer/path/pathkeys.c` | `truncate_useless_pathkeys` | 按上层排序、分组、去重、merge join 需求截去无用键 |

- `src/backend/optimizer/path/equivclass.c`：`process_equivalence`、`generate_base_implied_equalities`、`generate_join_implied_equalities`、`make_canonical_pathkey`、`find_ec_member_matching_expr`。
- `src/backend/optimizer/path/pathkeys.c`：`make_canonical_pathkey`、`build_index_pathkeys`、`truncate_useless_pathkeys`、`pathkey_is_redundant`、`pathkeys_contained_in`。
- `src/backend/optimizer/util/pathnode.c` 等：`create_merge_join_path` 对 pathkeys 的匹配。
- `src/include/nodes/pathnodes.h`：`EquivalenceClass`、`EquivalenceMember`、`PathKey`、`JoinDomain`。

- `src/backend/optimizer/path/equivclass.c`：`process_equivalence`、`generate_base_implied_equalities`、`generate_join_implied_equalities`、`make_canonical_pathkey`、`find_ec_member_matching_expr`。
- `src/backend/optimizer/path/pathkeys.c`：`make_canonical_pathkey`、`build_index_pathkeys`、`truncate_useless_pathkeys`、`pathkey_is_redundant`、`pathkeys_contained_in`。
- `src/backend/optimizer/path/pathnode.c`：`create_merge_join_path` 中对两侧排序键（pathkeys）的匹配。
- `src/include/nodes/pathnodes.h`：`EquivalenceClass`、`EquivalenceMember`、`PathKey`、`JoinDomain` 的定义。

## 与主核 / AI 的关系


暂无直接对应。等价类与排序属性可类比查询优化中的表达式规范化和物理属性传播；不能据此推断主核使用同类 opfamily 或 pathkey 表示。

等价类是个很漂亮的「归一化」例子：把一个在查询里散落出现的概念（相等），整理成一个可查询、可推导、可比较的规范结构，然后在多个不同用途上复用它。它对检索与计划系统的启发是：把「等价」「重复」「依赖」这类隐式关系显式化、规范化，能同时简化条件推导、排序复用与候选路径比较；而规范化时必须带上它的「适用范围」（操作符族、排序规则、安全边界、外连接域），否则推理会在边界处出错。

## 参考


- [PostgreSQL 文档：查询规划器](https://www.postgresql.org/docs/current/planner-optimizer.html) —— 提供优化器及物理路径选择的整体背景。
- [PostgreSQL 官方源码：equivclass.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/equivclass.c) —— 支撑等价类成员归一、派生等式及失效回退。
- [PostgreSQL 官方源码：pathkeys.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/pathkeys.c) —— 支撑 canonical pathkey 和有用排序前缀处理。

- [PostgreSQL 源码：equivclass.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/equivclass.c)
- [PostgreSQL 源码：pathkeys.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/path/pathkeys.c)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)

