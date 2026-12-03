---
project: typedb
feature: schema-define
page_type: feature
schema_version: 1
refs:
  - path: query/define.rs
    symbols: [execute, process_type_definitions, define_types, define_sub, define_owns_with_annotations, define_relates_with_annotations]
  - path: concept/type_/sub.rs
    symbols: [Sub, SubAnnotation, Capability, set_annotation]
  - path: concept/type_/owns.rs
    symbols: [Owns, OwnsAnnotation, is_key, get_constraint_unique, get_constraints_regex]
  - path: concept/type_/plays.rs
    symbols: [Plays, PlaysAnnotation, set_annotation]
  - path: concept/type_/relates.rs
    symbols: [Relates, RelatesAnnotation, set_specialise, is_implicit]
---
## 一句话职责

`define::execute` 把一条 TypeQL define 语句拆成 struct、类型与函数三段，按固定顺序把 entity/relation/attribute/role 的声明及 `owns`/`plays`/`relates`/`sub` 能力与注解写进可回滚快照；它不负责实例数据写入，也不负责查询计划。

## 机制是什么

TypeDB 的 schema 不是一张表，而是一组带前缀编码的图元：`Sub` 表示类型层次，`Owns` 连接对象类型与属性类型，`Plays` 连接玩家与角色，`Relates` 连接关系与角色。这四者都实现 `Capability`，也都带自己的 `Annotation` 枚举：`SubAnnotation` 含 Doc/Meta，`OwnsAnnotation` 含 Distinct/Unique/Key/Cardinality/Regex/Range/Values/Doc/Meta，`PlaysAnnotation` 含 Cardinality/Doc/Meta，`RelatesAnnotation` 含 Abstract/Distinct/Cardinality/Doc/Meta。约束不是散落在字符串里，而是作为顶点/边属性编码进快照，例如 `Owns` 的 `CANONICAL_PREFIX` 为 `Prefix::EdgeOwns`，反向前缀为 `Prefix::EdgeOwnsReverse`。

`define::execute` 的三段顺序是硬性的：先 `process_struct_definitions`（两遍：先定义 struct 再定义字段），再 `process_type_definitions`，最后 `process_function_definitions`。类型段内部又细分为 `define_types` → `define_alias` → `define_value_type` → `define_type_annotations` → `define_sub` → `define_relates_with_annotations` → `define_relates_specialises` → `define_owns_with_annotations` → `define_plays_with_annotations`，每一遍都基于 `filter_variants!` 从 `Definable` 列表里筛出对应变体。这个顺序保证：类型先存在、值类型先绑定、层次先建立，之后才能在具体边上也注解。

## 怎么实现的

`define_types` 用 `HashSet<Label>` 收集待定义标签，避免同一 define 中重复声明；`checked_identifier` 通过 `as_str_unreserved` 拒绝把保留关键字当标识符，错误直接进入 `DefineError::IllegalKeywordAsIdentifier`。注解是否合法由 `verify_empty_annotations_for_capability!` 宏在能力不该带注解时提前拦截，并保留 `source_span` 供错误定位。

`Sub::set_annotation`、`Plays::set_annotation` 等统一接受 `&mut impl WritableSnapshot`，把注解写进边/顶点属性；读取侧提供 `is_key`、`get_constraint_unique`、`get_constraints_regex`、`get_constraints_range`、`get_constraints_values` 等访问器，把「唯一性/正则/范围/枚举值」这些约束暴露给写入校验层。`Owns` 还定义了两个默认基数常量：`DEFAULT_UNORDERED_CARDINALITY = (0, Some(1))`、`DEFAULT_ORDERED_CARDINALITY = (0, None)`，表明有序 owns 默认允许多值，无序默认最多一个。

`Relates` 独有的 `set_specialise`/`unset_specialise` 与 `is_implicit` 处理角色专门化与隐式角色；`define_relates_specialises` 在普通 relates 之后单独跑一遍，说明专门化依赖角色已经存在。函数定义最后处理，因为函数签名可能引用前面已经定义的类型与 struct 字段。

## 关键取舍

**源码事实：** define 按 struct → type → function 三段、类型内部九遍固定顺序执行；四种能力都是 `Capability` 实现并各有注解枚举；`Owns` 的有序/无序默认基数不同；`checked_identifier` 拒绝保留字；错误通过 `source_span` 保留源码位置。

**架构推论：**

- 用多遍扫描代替单遍嵌套判断，使每遍的输入都是「上一遍已经完成」的稳定集合，减少隐含顺序依赖。
- 把约束存为图边属性而不是关系表行，可以让继承与角色约束在同一快照视图下被类型推断和写入校验共享。
- 保留 `source_span` 让用户看到「哪一行 define 出错」，对 schema 这种低频但高影响的操作非常关键。

**而有一处主核明显更强：** `engine/db/` 的 `catalog_create_table_locked` 与 `catalog_create_index_locked` 在写系统表时显式带 `xid`，并由 `catalog_write_lock` 包住整个调用；TypeDB 的 `define::execute` 接收 `&mut impl WritableSnapshot`，锁与事务边界交给上层事务句柄，define 函数自身看不到 xid。主核在「DDL 与事务号的显式绑定」上更强，TypeDB 用快照抽象换取了统一接口。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `query/define.rs` | `execute` | define 总入口与三段分派 |
| `query/define.rs` | `process_type_definitions` | 类型声明的九遍处理 |
| `query/define.rs` | `define_types` | 类型去重与标签定义 |
| `query/define.rs` | `define_sub` | 类型层次写入 |
| `query/define.rs` | `define_owns_with_annotations` | owns 能力与注解写入 |
| `query/define.rs` | `define_relates_with_annotations` | relates 能力与注解写入 |
| `concept/type_/sub.rs` | `Sub` / `SubAnnotation` | 子类型边与注解 |
| `concept/type_/owns.rs` | `Owns` / `OwnsAnnotation` | owns 边、唯一性/正则/基数注解 |
| `concept/type_/plays.rs` | `Plays` / `PlaysAnnotation` | plays 边与基数注解 |
| `concept/type_/relates.rs` | `Relates` / `RelatesAnnotation` | relates 边、专门化与隐式角色 |

## 参考

- [TypeDB 文档：schema 与类型定义](https://typedb.com/docs/typedb/concepts/schema)
- [TypeDB 官方仓库：define 查询实现](https://github.com/typedb/typedb/blob/master/query/define.rs)

## 与主核 / AI 的关系

对 agent 工程有四点启示：把 DDL 拆成多遍固定顺序，可以让依赖（类型先于边、边先于注解）显式化；把约束编码成边属性并提供访问器，能让推断层与校验层共享同一份事实；为每条错误保留源码位置，能显著降低 schema 调试成本；默认基数按有序/无序区分，是把领域语义压进常量而不是散落在分支里。对照 `engine/db/` 的 `catalog_write_lock` + `*_locked` 内部函数，TypeDB 的 define 没有在本层显示事务号与锁语义；agent 若做类似 DDL，应显式记录「谁在哪个事务里改了 schema」，而不是依赖上层隐式保证。
