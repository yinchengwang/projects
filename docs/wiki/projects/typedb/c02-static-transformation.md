---
project: typedb
feature: static-transformation
page_type: feature
schema_version: 1
refs:
  - path: compiler/transformation/transform.rs
    symbols: [apply_transformations]
  - path: compiler/transformation/redundant_constraints.rs
    symbols: [optimize_away_statically_unsatisfiable_conjunctions, prune_redundant_roleplayer_deduplication]
---
## 一句话职责

`apply_transformations` 在类型注解完成后对 Match 阶段做静态改写：删掉恒不可满足的合取与冗余的角色去重约束、插入关系索引约束、令约束变量唯一；它不估算代价，也不决定约束执行顺序。

## 机制是什么

变换位于注解与规划之间：`AnnotatedPipeline` 的每个 `AnnotatedStage::Match` 被依次应用四步——`optimize_away_statically_unsatisfiable_conjunctions`、`prune_redundant_roleplayer_deduplication`、`relation_index_transformation`、`make_constraint_variables_unique`。源码顶部的注释解释了第一条的根据：类型推断已经保证 `$x type <label>;` 这类约束无需再检查，因为变量只会被允许取标签给出的类型；`isa` 约束在类型不被命名或无后续约束时也可消除。

`optimize_away_statically_unsatisfiable_conjunctions` 从嵌套模式递归向上：disjunction 的每个分支先递归优化，若分支被标记为 unsatisfiable 则收集其 scope id 交给 `optimise_away_unsatisfiable_branches`，若所有分支都空则整个 disjunction 也不可满足；negation 与 optional 则把不可满足性向内传播。对当前合取，它读取 `ConstraintTypeAnnotations`：`LeftRight` 若 `left_to_right()` 为空（且断言 right_to_left 也为空）、`Links` 若 `player_to_role` 或 `relation_to_role` 为空，就把整段合取设为 unsatisfiable。`IndexedRelation` 在这里显式 `unreachable!`，因为该函数必须在索引插入之前调用。

`prune_redundant_roleplayer_deduplication` 处理 `LinksDeduplication`：取出两个 links 约束的 `player_to_role` 注解，若存在某个 player 同时落在两者的角色类型集合里，则该去重约束是必要的，否则从 `constraints_mut()` 中移除。它同样递归进入 negation、optional 与 disjunction 的每个分支。

## 怎么实现的

`apply_transformations` 的循环用 `if let AnnotatedStage::Match { block, block_annotations, .. } = stage` 精确匹配 Match 阶段，非 Match 阶段原样保留。`relation_index_transformation` 依赖 `type_manager` 与 `snapshot`，它把适合的关系模式改写成 `IndexedRelation` 约束，让执行器可用两玩家索引直接检索。`make_constraint_variables_unique` 借助 `VariableRegistry` 重写变量编号，避免多个作用域复用变量时产生误连接。

四步顺序有隐含依赖：先删不可满足分支，避免在无效模式上做去重判断；再去重，减少索引插入的候选；再插入索引；最后统一变量编号，保证新插入的约束也拿到唯一变量。`transform.rs` 末尾还列出未实现的思路（把无返回变量的子图改成 Check、把比较下推到函数参数、三级函数内联），明确本模块当前只做这四件事。

## 关键取舍

**源码事实：** 四步顺序固定；`IndexedRelation` 在不可满足检测阶段被断言为 unreachable；`LinksDeduplication` 是否保留由两个 links 的 player/role 交集决定；函数内联仍以注释形式列为未来工作。

**架构推论：**

- 把「类型推断已经证明的事」在规划前删掉，可以缩小搜索图并避免执行期重复检查。
- 不可满足性用显式标记而非立即删除，保留结构相等比较与诊断能力。
- 关系索引插入放在去重之后，能避免在冗余约束上浪费索引机会。

**而有一处主核明显更强：** `engine/db/` 的 `btree_page.c` 与 `index_key.c` 让索引结构在存储层固定存在，规划层只需选择是否使用；TypeDB 的索引约束是编译期插入的 IR 变体，正确性依赖变换顺序。主核在「索引生命周期与存储耦合的稳定性」上更强，TypeDB 用顺序敏感换来了模式级自动改写。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `compiler/transformation/transform.rs` | `apply_transformations` | 四步静态改写总入口 |
| `compiler/transformation/redundant_constraints.rs` | `optimize_away_statically_unsatisfiable_conjunctions` | 不可满足分支剪枝 |
| `compiler/transformation/redundant_constraints.rs` | `prune_redundant_roleplayer_deduplication` | 冗余玩家去重约束消元 |

## 参考

- [TypeDB 文档：查询优化](https://typedb.com/docs/typedb/concepts/type-system)
- [TypeDB 官方仓库：静态变换实现](https://github.com/typedb/typedb/blob/master/compiler/transformation/transform.rs)

## 与主核 / AI 的关系

对 agent 工程有四点启示：把「已被前置分析证明的事实」在规划前删掉，能同时减少搜索空间与运行时检查；不可满足性用标记而非物理删除，利于回溯与解释；变换顺序本身是契约，若某步依赖前一步产物，应在代码注释或断言里写明（如 `IndexedRelation` 的 unreachable）；把未实现优化以 TODO 注释留在模块末尾，比散落在工单里更贴近实现者。对照 `engine/db/` 的固定 B-tree 索引，TypeDB 的索引是 IR 层插入的；agent 设计类似管线时应把「变换顺序」当成可测试的接口，而不是隐性惯例。
