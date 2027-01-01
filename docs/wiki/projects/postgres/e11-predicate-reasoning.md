---
project: postgres
feature: predicate-reasoning
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/util/predtest.c
    symbols: [predicate_implied_by, predicate_refuted_by]
  - path: src/backend/optimizer/plan/analyzejoins.c
    symbols: [remove_useless_outer_joins]
  - path: src/backend/optimizer/prep/prepqual.c
    symbols: [canonicalize_qual]
---

# 谓词推理与连接简化

<figure class="wiki-viz" data-viz="postgres-e11-predicate-reasoning" data-kind="flow-chart" data-title="谓词推理与连接简化：蕴含、反驳与无用外连接"></figure>

## 一句话职责


谓词推理尝试证明条件蕴含、矛盾或可冗余，从而判断部分索引适用性、过滤不可达分支并安全简化某些外连接。

谓词推理（`predtest.c`）保守地判定布尔条件的蕴含（`predicate_implied_by`）与反驳（`predicate_refuted_by`）：按 AND/OR 递归分解、原子层面用相同表达式、布尔常量、strict 函数的 IS NOT NULL 规则与 btree 操作符族的蕴含关系；`canonicalize_qual` 只对顶层 AND/OR 去重与提公共项（CHECK 与 WHERE 的三值语义不同）；调用者用它证明部分索引谓词被查询条件蕴含、去掉已被索引条件覆盖的过滤、以及 `remove_useless_outer_joins` 通过唯一性证明移除不改变结果的 LEFT JOIN。

## 先讲个场景


优化器做很多决定时，其实是在问一个逻辑问题：「如果条件 A 成立，那么条件 B 是否一定成立？」举例：
- **部分索引**：索引只收集满足谓词 `WHERE active` 的行。查询有 `WHERE active AND id = 5` 时，能不能用这个索引？可以 —— 因为查询的条件蕴含了索引的谓词（查询只取 active 的行）。如果查询没有过滤 active，就不能用（索引里没有 inactive 的行）。
- **去掉多余的过滤**：查询 `WHERE x > 10`，而索引扫描已经按 `x > 5` 加条件读了行 —— `x > 10` 显然蕴含 `x > 5`，所以索引扫描只需检查 `x > 10`，不必再检查那部分被覆盖的条件。
- **矛盾检测**：`WHERE x > 10 AND x < 5` 不可能有结果，可以认为扫描是空的。
- **外连接化简**：一个 `LEFT JOIN` 的内侧，如果通过唯一索引可证明「至多匹配一行」且它的列没被用到，那么这个连接不改变结果 —— 可以把它拿掉，让计划更简单。
这些问题的作答者是 `predtest.c` 里的谓词推理函数：`predicate_implied_by`（A 是否蕴含 B）与 `predicate_refuted_by`（A 是否反驳 B，即 B 必不成立）。同时，`canonicalize_qual` 对布尔表达式做「化简」（提取公共项、去重），`analyzejoins.c` 的 `remove_useless_outer_joins` 用唯一性证明去掉无用的外连接。
非常关键的一点是：**这个推理是保守的**。它是一个基于递归规则和操作符族（btree 操作符的蕴含关系）的证明器，不是通用的一定理证明器。对它认识的形式，能给出「成立」的确定结论；对它不认识的，一律回答「没证明」。而「没证明」不表示「不成立」—— 调用方由此放弃某个优化（保守保留条件），但绝不会因此出错。
这一页讲：两个入口及 weak/strong 语义、递归的 AND/OR 分解、原子谓词的证明（同表达式、strict 函数、操作符序）、`canonicalize_qual`、在部分索引与索引条件中的使用、以及外连接移除。

## 数据结构长什么样


### 推理函数的「输入结构」：表达式树与 List

`predicate_implied_by(List *clause_list1, List *clause_list2, bool weak)` 的两个参数都是 `Node`（表达式）的 List，每个 List 被当作一个**合取**（AND）。对单个表达式也可以包进只有一个元素的 List。表达式是通常的布尔表达式树：`BoolExpr`（`AND`/`OR`/`NOT`）、`OpExpr`（操作符）、`NullTest`（IS NULL/IS NOT NULL）、`BooleanTest`、`Const`、`FuncExpr`/`ScalarArrayOpExpr` 等。函数把这些表达式递归地分解成「合取的子句」与「析取的分支」；在原子层面，它需要识别：
- 相同的表达式（`equal(expr1, expr2)`）—— 直接得证；
- 布尔常量（`TRUE`/`FALSE`）的规则；
- 操作符比较：`OpExpr` 两侧（通常是「变量/表达式 操作符 常量」或「变量 操作符 变量」），配合操作符所在的 **btree 操作符族** 的「蕴含关系」；
- `NullTest` 与严格函数（`proisstrict`）的规则。

它不建立任何持久的数据结构（不像 EC 那样存在 PlannerInfo 里）：每次调用都只是对两棵表达式树做递归比较。这也是它作为保守证明器的实现方式。

### 用到的元数据：操作符族与证明关系

操作符族（`pg_opfamily`）在 btree 里带有「蕴含」的语义：对于某个操作符族，定义了一组操作符（`<`、`<=`、`=`、`>=`、`>`）之间的蕴含关系（如 `<` 蕴含 `<=`，`>=` 蕴含 `>`），以及跨类型时的证明函数（`pg_amop` 的 `amoppurpose`、`oprproof` 的 `btequalimage` 等）。`predtest.c` 用 `operator_predicate_proof` 判断「`x OP1 c1` 是否蕴含 `x OP2 c2`」，其中需要知道这两个操作符属于同一操作符族（且方向一致），再根据操作符的蕴含关系（或通过比较常量 `c1`/`c2`）得出。元数据来自 syscache 中的 `opfamily`/`amop` 等。

### `canonicalize_qual` 与 `is_check`

`canonicalize_qual(expr, is_check)` 的 `is_check`：在 CHECK 约束里 `NULL` 的真值是「满足」（约束不因其失败）；在 WHERE 里是「不满足」（行被过滤）。所以对同一个表达式（例如 `x IS NOT NULL AND ...`），两种语义下的化简规则不同（去掉恒真/恒假的部分的方式不同）。函数内部用「规范化成 AND-of-OR」的结构来识别重复：把顶层 AND 的子句扁平化、对每个 OR 分支内的 AND 子句做排序/哈希，找出在多个 OR 分支中重复的项（可提取为公因子 `A AND (B OR C)`）。

### 推断的结果用在哪里：`RestrictInfo` 与索引

谓词推理的结论通常不直接改变表达式树，而是改变「哪些候选被允许 / 哪些条件可以省略」的决定：`IndexOptInfo.indpred` 非空的索引只有在 `predicate_implied_by(indpred, baserestrictinfo, false)` 为真时才被 `create_index_paths` 考虑；而索引扫描已经用 `indexquals` 约束了行，若某条 `baserestrictinfo` 条件被 `indexquals` 蕴含，则它可以被移入「由索引保证」而不再进入 `qpqual`（回表过滤）。这两个用途分别发生在索引路径生成（`indxpath.c`）与计划生成时条件的划分（`createplan.c` 的一类步骤）里。在 `canonicalize_qual` 一侧，化简的是 `Query.jointree`/约束的表达式本身（可重复重写，规划对 Query 的改写本来就是一次性的）。

## 机制是什么



`predtest.c` 对 AND/OR 表达式递归执行蕴含与反证检查，可选择 strong/weak 语义以分别处理 CHECK 约束和查询条件；原子谓词通过简单表达式规则及可证明的操作符序推理。它不是完整一阶逻辑求解器：遇到不支持或无法证明的形式就返回未证明，调用者必须保守保留原条件。谓词中的非 immutable 表达式不能作为稳定索引谓词证明依据。

不同 caller 将证明结果用于不同安全目标：索引路径检查 query quals 是否蕴含部分索引 predicate；`analyzejoins.c` 通过内连接唯一性证明尝试移除不增加行数的 LEFT JOIN；`canonicalize_qual` 则在顶层 WHERE/JOIN ON/CHECK 的布尔结构中提取重复子句。此页负责逻辑推理与其连接简化调用，不负责等式归一/EC/pathkeys（e10），也不负责部分索引候选生成或最终 Plan 构造。

谓词推理是「保守证明」的机制：它只在一个小而明确的规则集合内给出「必然成立」的结论，规则外的输入都返回「不知道」。这么做的理由是**优化的正确性依赖证明的可靠性** —— 如果错判了「A 蕴含 B」，就会漏掉该过滤的行（部分索引）或错误地删除连接。因此它的设计目标是在「够用」与「可靠」之间取平衡：规则覆盖了常见的范围比较、等值、NULL 判定（它们占多数查询），而复杂表达式宁可不证明。

谓词推理是「保守证明」的机制：它只在一个小而明确的规则集合内给出「必然成立」的结论，规则外的输入都返回「不知道」。这么做的理由是**优化的正确性依赖证明的可靠性** —— 如果错判了「A 蕴含 B」，就会漏掉该过滤的行（部分索引）或错误地删除连接。因此它的设计目标是在「够用」与「可靠」之间取平衡：规则覆盖了常见的范围比较、等值、NULL 判定（它们占多数查询），而复杂表达式宁可不证明。

换个角度说，谓词推理是「局部可证明」：它不试图把条件转成一个逻辑公式再解，而是在表达式树的形状上做归纳 —— AND 的结论逐子句证、OR 的结论要看分支。这个递归结构的「规则集合」有限，因此结论可靠；也正因如此，它只能识别「形如 x > 10、x IS NOT NULL、f(x) = 1（f 严格）」这样规范化的原子，而不理解任意的代数等价。

## 怎么实现的



1. `canonicalize_qual` 假定常量折叠已完成且 AND/OR 已扁平化，只在顶层 AND/OR 结构寻找 OR-of-AND 重复项，按 WHERE 与 CHECK 对 NULL 的不同真值语义简化常量。它不强制转成理论上的 CNF/DNF，以免逻辑展开制造大量冗余子句。
2. `predicate_implied_by`/`predicate_refuted_by` 将顶层 List 视作 AND，对表达式分类为 AND、OR 或 atom，递归按组合逻辑规则交错分解两边；strong/weak implication/refutation 区分“不为真”与“必须为假”等三值逻辑要求。
3. 原子蕴含先处理相同表达式、布尔常量关系和严格函数推出 `IS NOT NULL` 等规则，再查 operator family 的证明关系；反证有单独实现，处理 `IS NULL`/`IS NOT NULL`、strictness 与反向操作符，不能简单地把“不蕴含”当成“已反证”。
4. 部分索引 caller 仅在 quals 不含 mutable function 时调用蕴含证明；index scan plan 构造还可证明额外 scan clause 已由 stripped index quals 覆盖后从 qpqual 移除。若 proof 无把握则保留 clause 作执行期 recheck。
5. `remove_useless_outer_joins` 遍历 SpecialJoinInfo，要求目标是对单一 base relation 的 LEFT JOIN、内侧不被上层需要，且 join quals 能证明内侧对外侧唯一；成立才从 jointree 移除该 join 并清理其关系引用。证明不成立就保留原连接。

实现上，`predtest.c` 的递归函数按表达式的布尔结构分派：对 `BoolExpr` 的 AND/OR 分别做特殊处理，其他（OpExpr、NullTest、Const、FuncExpr 等）归入「原子」按规则比较。原子比较里有一簇针对 btree 操作符的函数：`operator_predicate_proof` 会查操作符族、判断两个比较是否同族的可推导关系，`refute_predicate_proof` 用另一套（含 NULL 语义）规则做反驳。`canonicalize_qual` 则是另一路：对表达式做规范化的局部重写，不用递归证明。

实现上，`predtest.c` 的递归函数按表达式的布尔结构分派：对 `BoolExpr` 的 AND/OR 分别做特殊处理，其他（OpExpr、NullTest、Const、FuncExpr 等）归入「原子」按规则比较。原子比较里有一簇针对 btree 操作符的函数：`operator_predicate_proof` 会查操作符族、判断两个比较是否同族的可推导关系，`refute_predicate_proof` 用另一套（含 NULL 语义）规则做反驳。`canonicalize_qual` 则是另一路：对表达式做规范化的局部重写，不用递归证明。

实现上还有「weak 与 strong」这一维。三值逻辑里，一个条件为「假」与为「NULL」是不同的：在 WHERE 中两者都会把行过滤掉，但在 CHECK 约束中 NULL 被视为「通过」、只有 FALSE 才失败。所以 `predicate_implied_by`/`predicate_refuted_by` 都带一个 `weak` 参数来区分「在弱意义下（允许 NULL 也成立）」与「强意义下（必须为真才成立）」；调用者根据自己的语义（CHECK 还是查询条件）选相应的版本。这避免了把「NULL 时也成立」与「只有真时成立」搞混。

## 一次操作里数据怎么变


### 一次蕴含检查的递归

`predicate_implied_by(clauses1, clauses2, weak)`：对 `clauses2` 的每一个子句（这些子句的合取需要被证明），调内部递归 `predicate_implied_by_recurse`（或 `predicate_implied_by_simple_clause`）：
1. **对要证的子句 B，先看其形状**：
   - B 是一个 AND（嵌套的 BoolExpr）→ 证明它的每个子项都被 clauses1 蕴含；
   - B 是一个 OR → 证明它的某一个（或某些）析取项被蕴含（至少一项为真则整个 OR 为真 —— 但也需要结合三值的规则）；实现是对 OR 的每个分支尝试；
   - B 是原子 → 到下一步。
2. **原子证明**：
   - 若 B 与 clauses1 里某个子句表达式完全相同（`equal`）→ 成立；
   - 若 B 是 `expr IS NOT NULL`，而 clauses1 里有一个「必然产生非空结果的表达式」—— 如一个 strict 函数的调用（`f(x) = y` 这种比较在 WHERE 中为真意味着 `f(x)` 非空）→ 可由 strict 规则推出 `x IS NOT NULL`；
   - 若 B 是某个操作符比较（例如 `x > 5`），而 clauses1 里有 `x` 的其它比较（`x > 10`、`x = 7`）→ 用操作符族的证明关系判断蕴含；
   - 是 `BooleanTest`（IS TRUE/IS FALSE 等）与 `NOT` 的情况按重写处理。

### 一次反驳检查

`predicate_refuted_by(clauses1, clauses2, weak)`：形状与蕴含类似（对 B 的合取逐个子句被反驳；对 OR 则要求每个分支都被反驳 —— 因为 OR 为真需要至少一项真），但原子规则不同：
- `x > 5` 反驳 `x IS NULL`：strict 函数对 NULL 返回 NULL，条件不为真；所以「x > 5 为真」与「x IS NULL」不能同真；
- `x IS NULL` 反驳 `x > 5`，反之亦然；
- 对两个比较 `x > 5` 与 `x < 3`：用操作符之间的关系 + 常量比较得出它们不可能同真（矛盾）。
- 要注意「不蕴含」并不等于「反驳」：`x > 5` 不蕴含 `x < 3`，但它也反驳（矛盾）—— 需要分别用正确的关系（`>=` 的反向是 `<` 等）。

### canonicalize_qual 的处理

`canonicalize_qual(expr, is_check)`（`prepqual.c`）：它先假定表达式已经过 `eval_const_expressions`（常量折叠）和 `flatten_and_or`（把嵌套 AND/OR 摊平）。它把表达式的顶层（与每个 AND 的子句）变成一种标准形：AND 的列表里，每个元素可能是 OR（其自身是 AND 的列表）。然后：对每个 OR 分支，找它内部的 AND 子句列表里的「公共项」（用排序后的比较/哈希）—— 如果两个 OR 分支共享一个合取项 `A`，则 `(A AND B) OR (A AND C)` 可以化为 `A AND (B OR C)`。对 `is_check` 与查询：常量 `TRUE`/`FALSE`/`NULL` 在 AND/OR 中的化简规则不同（CHECK 下 NULL 是满足；WHERE 下 NULL 是不过滤？不，是「过滤掉这一行」）。这里**不做**完整的分配律展开、不转 CNF/DNF —— 那是为了让表达式不膨胀。

### 用在外连接移除

`remove_useless_outer_joins(root)`（`analyzejoins.c`）：对 `root->join_info_list` 里的每个 `SpecialJoinInfo`（其 `jointype` 是 `JOIN_LEFT`）：要求它连接的是「一个 base relation 作为内侧」（`sjinfo->min_righthand` 只含一个成员，且是一个 base rel）；这个关系对连接条件（`sjinfo` 的 `join_quals`）是**唯一**的（有唯一索引或主键被这些等值条件覆盖：`relation_is_distinct_for` / 在关系的索引里找唯一约束）；并且「上层并不需要它的输出列」（该关系的属性没有被上层引用，`attrelid` 检查）。满足这些条件时：这个 LEFT JOIN 不会让行数变化（内侧至多一行，且它的列不被需要）→ 可以从 jointree 中把该 JOIN 的右侧（及其连接）移除，把外连接变成内连接（或直接把右 RHS 去掉）。之后的关系建模与连接搜索就不再包含它了。

## 边界与常见误解


- 以为 `predicate_implied_by` 会做通用的逻辑推理：不。它只认识有限的形式（相同表达式、布尔常量、操作符族蕴含、严格函数等）；其它一律返回假（未证明）。
- 以为「返回假」=「不成立」：不，那是「不能证明」。调用方会保守保留原条件（只是放弃优化，不会因此出错误结果）。
- 以为蕴含与反驳可以互相转换：不。「A 不蕴含 B」并不等于「A 反驳 B」：可能只是有时真有时假。反过来，`x > 5` 与 `x < 3` 不只是「不蕴含」，它们互相「反驳」（矛盾）—— 这是另一个函数。
- 以为谓词推理能处理任意函数/表达式：不能。它依赖操作符族的证明信息（btree 的操作符含义），函数、类型转换、复杂表达式通常不能被证明。
- 以为部分索引的谓词可以是任意表达式：不，**必须 immutable**（否则规划期与运行期的求值结果可能变化，证明会失效）；查询条件若含 mutable 函数也不能用来证明索引可用。
- 以为 `canonicalize_qual` 能做完全的逻辑化简（CNF/DNF、因式分解等）：不，它只在顶层做「去重/提公共项」，避免表达式膨胀。
- 以为 CHECK 和 WHERE 用同一套化简规则：不，三值语义不同（CHECK 下 NULL 是满足，WHERE 下是不过滤？不，是被过滤），所以函数有 `is_check` 分支。
- 以为外连接移除很自由：只对「单一 base 关系内侧 + 被唯一约束证明至多一行 + 列不被需要」的 LEFT JOIN 做；其它（表达式/子查询内侧、多列、被引用）保留。
- 以为等价类（EC）就是谓词推理：不是 —— EC 处理等值（`=`）的归一并推导等式；predtest 处理布尔组合的蕴含/反驳。两者都依赖操作符族信息，但用途不同。

## 关键取舍


- **源码事实：**蕴含/反证只使用可证明的递归与操作符规则，不试图做任意公式求解；无法证明返回 false，caller 保留原谓词。若把“未证明”当成“成立”，可能漏掉部分索引必需过滤或错误删除行。
- **源码事实：**谓词 predicate 必须 immutable，避免规划时和执行时函数结果变化造成错误证明；查询 clause 的可变性也由相应 caller 约束。若允许 volatile 条件参与部分索引适用证明，执行时真假变化会使索引漏行。
- **源码事实：**`canonicalize_qual` 只提取局部重复项而不做一般 CNF/DNF 展开；覆盖通用布尔等价变换理论更完整，却可能造成指数级表达式膨胀和更多后续规划工作。
- **源码事实：**外连接移除只覆盖可证明内侧唯一、单关系右侧且属性/PlaceHolderVar 不需在连接上方的 LEFT JOIN；更广泛的外连接变换需要额外处理 NULL 扩展、变量需求和 jointree 范围，保守限制避免改变 SQL 语义。

- **保守证明（无法证明即返回假）**：正确性有保证；代价是有些逻辑上成立的条件无法被发现（失去优化机会）。
- **不实现通用逻辑求解**：实现简单、规划快；代价是覆盖的等价/蕴含形式有限。
- **依赖操作符族证明信息**：可领会类型特定的比较序（`>` 的蕴含关系）；代价是自定义操作符/类型可能没有证明信息。
- **部分索引/索引条件要求 immutable**：保证规划时的证明在运行期仍成立；代价是对含 volatile 或 mutable 函数的情况不能优化。
- **`canonicalize_qual` 只做顶层局部化简**：避免表达式膨胀；代价是不能化简需要全局代数变换的表达式。
- **外连接移除只覆盖「可证明唯一」的窄情形**：安全；代价是更一般的外连接变换需要处理 NULL 扩展、PlaceHolderVar 与变量需求，很难自动证明。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/util/predtest.c` | `predicate_implied_by` | 递归证明条件集合是否推出目标谓词 |
| `src/backend/optimizer/util/predtest.c` | `predicate_refuted_by` | 独立证明条件是否使目标谓词必假/不成立 |
| `src/backend/optimizer/plan/analyzejoins.c` | `remove_useless_outer_joins` | 迭代删除可证明不改变输出行数的外连接 |
| `src/backend/optimizer/prep/prepqual.c` | `canonicalize_qual` | 简化顶层 WHERE/ON/CHECK 中可提取的重复 OR 子句 |

- `src/backend/optimizer/util/predtest.c`：`predicate_implied_by`、`predicate_refuted_by`、`predicate_implied_by_recurse`、`predicate_refuted_by_recurse`、`operator_predicate_proof` 等。
- `src/backend/optimizer/prep/prepqual.c`：`canonicalize_qual`。
- `src/backend/optimizer/plan/analyzejoins.c`：`remove_useless_outer_joins`、`join_is_removable`。
- `src/backend/optimizer/path/indxpath.c`：对部分索引谓词的蕴含检查（`predicate_implied_by(indpred, ...)`）。
- `src/backend/optimizer/util/plancat.c`：`get_relation_info` 里收集索引的 `indpred`（供匹配用）。
- `src/include/optimizer/optimizer.h`：谓词推理与规范化的对外声明。

- `src/backend/optimizer/util/predtest.c`：`predicate_implied_by`、`predicate_refuted_by`、`predicate_implied_by_recurse`、`predicate_refuted_by_recurse`、`operator_predicate_proof` 等。
- `src/backend/optimizer/prep/prepqual.c`：`canonicalize_qual`。
- `src/backend/optimizer/plan/analyzejoins.c`：`remove_useless_outer_joins`、`join_is_removable`。
- `src/backend/optimizer/path/indxpath.c`：对部分索引谓词的蕴含检查（`predicate_implied_by(indpred, ...)`）。
- `src/backend/optimizer/util/plancat.c`：`get_relation_info` 里收集索引的 `indpred`（供匹配用）。
- `src/include/optimizer/optimizer.h`：谓词推理与规范化的对外声明。

## 与主核 / AI 的关系


暂无直接对应。规则化谓词证明可作为优化器安全性设计的概念参照，但主核若做谓词化简须自行核对 NULL、volatile 与外连接语义。

谓词推理体现的是「在可靠性与覆盖范围之间的取舍」：一个保守证明器宁可放过可优化的情形，也不冒证明错误的险。这个思路在自动化决策系统里同样重要 —— 当根据规则或模型对输入做推断（比如判断某过滤条件能否被提前、某个依赖是否能跳过）时，必须有一条「不能确定时就退回保守行为」的路径；同时，度量「哪些结论能被证明」的规则集合越清晰，系统就越可预测、越可审计。

## 参考


- [PostgreSQL 官方源码：predtest.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/predtest.c) —— 支撑蕴含/反证递归、strong/weak 规则及操作符证明。
- [PostgreSQL 官方源码：analyzejoins.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/analyzejoins.c) —— 支撑外连接唯一性检查与 jointree 移除条件。
- [PostgreSQL 官方源码：prepqual.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepqual.c) —— 支撑顶层布尔条件的重复子句简化。

- [PostgreSQL 源码：predtest.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/util/predtest.c)
- [PostgreSQL 源码：analyzejoins.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/analyzejoins.c)
- [PostgreSQL 源码：prepqual.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/prep/prepqual.c)
- [PostgreSQL 文档：部分索引](https://www.postgresql.org/docs/current/indexes-partial.html)

