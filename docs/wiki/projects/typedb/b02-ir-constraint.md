---
project: typedb
feature: ir-constraint
page_type: feature
schema_version: 1
refs:
  - path: ir/pattern/constraint.rs
    symbols: [Constraint, Constraints, Links, Has, Isa, Unsatisfiable]
  - path: ir/pattern/conjunction.rs
    symbols: [Conjunction, NestedPattern, ConjunctionBuilder, set_unsatisfiable]
---
## 一句话职责

`Constraint` 与 `Conjunction` 把 TypeQL 模式表示为变量顶点上的约束集合和 disjunction/negation/optional 嵌套树，并为每条约束标注绑定模式与引用可选性；它不决定约束执行顺序，也不把约束翻译成存储键。

## 机制是什么

`Constraint<ID>` 是一个泛型枚举，ID 可以是翻译期的 `Variable` 也可以是编译后的 `ExecutorVariable`。变体覆盖类型层（`Is`、`Kind`、`Label`、`RoleName`、`Sub`）、实例层（`Isa`、`Iid`、`Has`、`Links`、`IndexedRelation`）、能力层（`Owns`、`Relates`、`Plays`、`Value`）、逻辑层（`ExpressionBinding`、`FunctionCallBinding`、`Comparison`、`Unsatisfiable`）以及写/去重辅助层（`DeleteConcepts`、`IsSet`、`LinksDeduplication`）。泛型化让同一套结构先被类型推断消费，再通过 `map` 映射成执行器变量。

`Constraints` 是 `Vec<Constraint<Variable>>` 的包装，提供 `variable_binding_modes`、`variable_reference_optionalities`、`vertices`、`ids_foreach` 等统一遍历接口。`Conjunction` 则由 `constraints: Constraints`、`nested_patterns: Vec<NestedPattern>` 与 `scope_id` 组成；`NestedPattern` 只有三种：Disjunction、Negation、Optional。合取与嵌套模式共同构成一棵树，而不是扁平列表。`set_unsatisfiable`/`is_set_to_unsatisfiable` 给静态优化器一个显式标记：当类型注解证明某分支不可能有解时，直接把整段合取标为不可满足，而不是删除它。

## 怎么实现的

`ConjunctionBuilder` 在翻译期收集约束和嵌套模式，`finish(parent_modes)` 时按父作用域的绑定模式计算每个变量的最终模式；`ConjunctionBuilderWithContext` 进一步持有 `BlockBuilderContext` 与参数注册表，支持 `add_disjunction`/`add_negation`/`add_optional` 递归构建。`ConstraintsBuilder::add_sub`、`add_isa`、`add_has`、`add_links`、`add_comparison`、`add_function_binding`、`add_owns`、`add_relates`、`add_plays` 等构造器把 TypeQL 语句翻译成带 `source_span` 的约束，并在此过程中创建匿名变量。

每条约束都实现 `ids`、`vertices`、`ids_foreach`、`map`、`source_span`、`hash`/`equals` 等接口，因此上层可以统一做结构相等判断、重写变量编号和输出诊断信息。`IndexedRelation` 是优化阶段插入的特殊约束，携带两个 player、两个 role_type 与 relation，供关系索引访问使用；`LinksDeduplication` 则表达「两个 links 约束的玩家不能相同」，类型注解可据此判断该去重是否多余。`Unsatisfiable` 无参数，纯粹是优化器的标记。

## 关键取舍

**源码事实：** `Constraint` 用一个泛型枚举覆盖类型/实例/能力/逻辑/写五类约束；`NestedPattern` 仅三种；`Conjunction` 带 `scope_id` 与 unsatisfiable 标记；约束统一实现 `map`、`hash`/`equals`、`source_span`。

**架构推论：**

- 用泛型 ID 让同一 IR 在「翻译期变量」与「执行期位置」之间只做一次 `map`，避免维护两套结构。
- 嵌套模式限制为三种，可以把递归遍历写成穷举匹配，编译器能强制提醒新增变体时同步更新所有访问者。
- unsatisfiable 标记让优化器不必物理删除节点，保留原始模式供诊断与结构相等比较。

**而有一处主核明显更强：** `engine/db/` 的图模态用 `graph_edge_cursor_open`/`graph_edge_cursor_next` 直接遍历邻接链，`_locked` 内部函数与 latch 配对明确；TypeDB 的 IR 层是纯描述结构，真正访问顺序要到规划器才决定。主核在「从结构到存储访问的直接性」上更强，TypeDB 用多一层 IR 换取跨模式优化空间。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `ir/pattern/constraint.rs` | `Constraint` | 五类约束的统一枚举 |
| `ir/pattern/constraint.rs` | `Constraints` | 约束列表与遍历接口 |
| `ir/pattern/constraint.rs` | `Links` | 关系-角色-玩家三元组约束 |
| `ir/pattern/constraint.rs` | `Has` | 拥有者-属性约束 |
| `ir/pattern/constraint.rs` | `Isa` | 实例-类型约束 |
| `ir/pattern/constraint.rs` | `Unsatisfiable` | 静态不可满足标记 |
| `ir/pattern/conjunction.rs` | `Conjunction` | 合取与嵌套模式容器 |
| `ir/pattern/conjunction.rs` | `NestedPattern` | 析取/否定/可选三种嵌套 |
| `ir/pattern/conjunction.rs` | `ConjunctionBuilder` | 作用域绑定模式构建 |
| `ir/pattern/conjunction.rs` | `set_unsatisfiable` | 标记不可满足合取 |

## 参考

- [TypeDB 文档：TypeQL 模式与约束](https://typedb.com/docs/typeql/overview)
- [TypeDB 官方仓库：IR 约束定义](https://github.com/typedb/typedb/blob/master/ir/pattern/constraint.rs)

## 与主核 / AI 的关系

对 agent 工程有四点启示：用泛型 ID 让中间表示在多个编译阶段复用，可以显著减少结构重复；把嵌套形态限制到可穷举的少数变体，能让新增形态时编译器帮你找出遗漏的遍历；给「已知不可行」加显式标记，比物理删除节点更利于诊断与回溯；约束结构统一暴露 `source_span`，能把优化结果映射回用户源码。对照 `engine/db/` 的 `graph_edge_cursor_open` 这类直接访问路径，TypeDB 的 IR 描述层更抽象；agent 在设计规划器时应在「可优化」与「可追踪到存储」之间显式取舍，而不是默认二者兼得。
