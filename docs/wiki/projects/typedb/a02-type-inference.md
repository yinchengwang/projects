---
project: typedb
feature: type-inference
page_type: feature
schema_version: 1
refs:
  - path: compiler/annotation/inference/type_seeder.rs
    symbols: [TypeGraphSeedingContext, TypeInferenceGraph, seed_types, propagate_vertex_annotations, prune_abstract_types_from_thing_vertex_annotations_recursive]
  - path: compiler/annotation/type_inference.rs
    symbols: [TypeInferenceMode, resolve_value_types, get_all_concept_types]
  - path: compiler/annotation/inference/match_inference.rs
    symbols: [TypeInferenceGraph, TypeInferenceEdge, TypeInferenceExpression]
---
## 一句话职责

`TypeGraphSeedingContext` 把 TypeQL 模式里的标签、kind、isa/has/links 与函数调用约束转成变量类型集合的推断图，迭代传播到不动点后裁剪抽象类型；它只计算「变量可能是什么类型」，不读取实例数据，也不生成存储访问指令。

## 机制是什么

推断的输入是 IR 的 `Conjunction` 与上层已经算好的 `VertexAnnotations`。`TypeGraphSeedingContext` 持有快照、`TypeManager`、函数签名索引、变量注册表与 `TypeInferenceMode`，后者有三个变体：`ConcreteSubtypesOnly` 用于查询、`IncludeAbstractSubtypes` 用于 schema 函数、`ExactAndExplicit` 用于写阶段。`is_write_stage` 与 `prune_abstract` 都直接读这个模式，因此同一段模式在不同阶段会得到不同精度与不同抽象类型集合。

核心结构是 `TypeInferenceGraph`：顶点是 `Vertex<Variable>`（变量、类型常量或参数），边承载类型约束关系。`create_graph` 先 `build_recursive` 把合取以及内部 disjunction/negation/optional 递归展开成图，再把上游注解按 `add_or_intersect` 预置到变量顶点。随后 `seed_types` 做五件事：直接从标签与函数签名给顶点种类型；给未注解的值顶点补注解；循环 `propagate_vertex_annotations` 直到不再变化；按需从剩余未注解的概念顶点继续种类型；最后在需要时调用 `prune_abstract_types_from_thing_vertex_annotations_recursive` 去掉 thing 变量上的抽象类型，再补种边与表达式。

## 怎么实现的

`seed_types` 的外层 `while some_concept_vertex_was_directly_annotated` 与内层 `while changed` 构成两重不动点：内层把已知类型沿图边传播到所有可达顶点，外层在传播停滞后再挑一个尚未注解的概念顶点赋予候选集合，重新启动传播。这样即使某些约束链上没有直接标签，也能通过「先假定一个类型、再交叉验证」的方式收敛。`add_or_intersect` 的语义确保上游注解只会被收窄，不会被下游放宽。

`resolve_value_types` 负责属性类型到值类型的映射：它只接受 `Type::Attribute`，对没有值类型的属性类型返回 `InternalAttributeTypeWithoutValueType`，对非属性类型返回 `InternalValueTypeOfNonAttributeType`，避免把值类型注解错误挂到实体/关系上。`get_all_concept_types` 则把 `get_object_types` 与 `get_attribute_types` 合并成全集，供需要 `AnyConcept` 的函数参数使用。

边的语义由 `TypeInferenceEdge`、`TypeInferenceExpression` 表达：`seed_edges` 按 `stage_type` 决定枚举子类型的方式，`seed_expressions` 把算术/比较表达式的温度也纳入推断。`prune_abstract` 在查询与写阶段为真，只有 schema 函数保留抽象子类型，这正好对应「查询实例不能是抽象类型、写阶段必须落在具体且显式声明的类型上」的语义。

## 关键取舍

**源码事实：** 三种 `TypeInferenceMode` 分别控制是否包含抽象子类型；传播采用双层 while 不动点；上游注解通过 `add_or_intersect` 单调收窄；抽象类型只对 `IncludeAbstractSubtypes` 保留。

**架构推论：**

- 用不动点而不是一次性拓扑遍历，是因为 `isa`/`sub`/`plays`/`relates` 约束会形成环，需要反复收紧才能收敛。
- 把「查询/schema 函数/写」拆成三种模式，避免用一份注解同时服务三种语义不同场景，减少条件分支散落。
- 先注解再用注解消除冗余约束（`optimize_away_statically_unsatisfiable_conjunctions`），使后续规划器面对的是已缩小的问题图。

**而有一处主核明显更强：** `engine/db/` 的 `catalog_table_cols_locked` 与 `catalog_table_indexes_locked` 直接从系统表枚举列/索引，元数据类型是确定的 C 结构体；TypeDB 的类型注解要在运行时沿图传播并裁剪，类型集合可能膨胀后再收窄。主核在「schema 元数据的确定性与可预测成本」上更强，TypeDB 换来的是类型层次与角色约束的表达力。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `compiler/annotation/inference/type_seeder.rs` | `TypeGraphSeedingContext` | 推断上下文与模式控制 |
| `compiler/annotation/inference/type_seeder.rs` | `TypeInferenceGraph` | 变量/类型顶点与约束边容器 |
| `compiler/annotation/inference/type_seeder.rs` | `seed_types` | 种子注解与两层不动点 |
| `compiler/annotation/inference/type_seeder.rs` | `propagate_vertex_annotations` | 沿边传播类型集合 |
| `compiler/annotation/inference/type_seeder.rs` | `prune_abstract_types_from_thing_vertex_annotations_recursive` | 递归裁剪抽象类型 |
| `compiler/annotation/type_inference.rs` | `TypeInferenceMode` | 查询/函数/写三种推断模式 |
| `compiler/annotation/type_inference.rs` | `resolve_value_types` | 属性类型到值类型映射 |
| `compiler/annotation/type_inference.rs` | `get_all_concept_types` | 概念类型全集 |
| `compiler/annotation/inference/match_inference.rs` | `TypeInferenceEdge` | 约束边的类型语义 |
| `compiler/annotation/inference/match_inference.rs` | `TypeInferenceExpression` | 表达式参与推断 |

## 参考

- [TypeDB 文档：类型系统与推断](https://typedb.com/docs/typedb/concepts/type-system)
- [TypeDB 官方仓库：类型推断种子实现](https://github.com/typedb/typedb/blob/master/compiler/annotation/inference/type_seeder.rs)

## 与主核 / AI 的关系

对 agent 工程有五点启示：把同一段约束在不同语义场景下的解释拆成显式模式枚举，比到处写 `if is_write` 更可审计；上游约束与下游推断之间用「只交集不并集」的单调规则，可以避免推断结果被意外放宽；不动点循环要有明确的收敛条件与调试断言，否则环图会让迭代失控；把抽象/具体类型裁剪放在推断尾部，能让前期传播规则保持统一；把值类型与概念类型的映射单独校验，可阻止类型错位。这一点明显区别于 `engine/db/` 依赖固定 schema 结构的做法——TypeDB 的代价更高，但 agent 面对开放领域模型时更需要这种弹性。
