---
project: terminusdb
feature: schema-modeling
title: 类、属性键与类型描述符建模
page_type: feature
schema_version: 1
refs:
  - path: src/core/document/schema.pl
    symbols: [class_predicate_type, type_descriptor, is_key, is_schemaless, concrete_subclass, schema_property_is_mandatory, is_schema_enum]
---
## 一句话职责

`src/core/document/schema.pl` 把 schema 本身当作一张 RDF 图来读：类、属性、键、基数都是图中的节点与三元组，`class_predicate_type/4` 与 `type_descriptor/3` 把属性名解析成 Prolog 类型描述符。

## 机制是什么

TerminusDB 没有独立的 DDL 解析器，**schema 是一张存在三层图里的文档图**。`schema_read_layer/2` 从 `read_write_obj` 取出 `Layer`，随后大量谓词都走「有层则 tabled、无层则直接 xrdf」的双路径。例如 `is_schema_enum/2` 在有层时调用 `:- table is_schema_enum_tabled/2 as private` 声明的 `is_schema_enum_tabled/2`，否则直接 `xrdf(Schema, Class, rdf:type, sys:'Enum')`；`is_schema_choice`、`is_schema_foreign`、`is_schema_tagged_union` 完全同构。把 schema 判定做成可 tabled 的谓词，是因为一次文档校验会反复问同一个类是不是枚举——**tabling 把 O(文档数) 的重复图查询压成一次**。

属性类型解析由 `class_predicate_type/4` 承担：先 `database_schema(Validation_Object, Schema)` 拿到 schema 图，再 `schema_class_predicate_type/4`。后者按四个分支依次尝试：本类的 `schema_class_predicate_oneof_step`、`schema_class_predicate_conjunctive_type_step`、沿 `schema_class_super/3` 递归到父类；有层时对应的是 `schema_class_predicate_type_tabled/4` 的三条文子句。**这是典型的「属性按继承链解析」语义**：子类不必重复声明属性，父类上的定义会被继承。

类型描述符是解析结果的具体形态。`schema_type_descriptor_compute/3` 把图中的 `sys:'Set'`、`sys:'List'`、`sys:'Table'`、`sys:'Array'`、`sys:'Cardinality'`、`sys:'Optional'` 分别映射为 `set(Class,N,M)`、`list(Class)`、`table(Class)`、`array(Class,Dimensions)`、`cardinality(Class,N,M)`、`optional(Class)`。集合与基数的上下界读 `sys:min_cardinality` / `sys:max_cardinality`，缺省分别是 `0` 与 `inf`；数组维度缺省为 `1`。`unit`、`foreign(Class)`、`enum(Class,List)`、`base_class(Class)`、`class(Class)` 则分别来自 `sys:'Unit'`、`is_schema_foreign/2`、`is_schema_enum/2`（枚举值用 `schema_rdf_list/3` 从 `sys:value` 的 RDF 链表读出）、`is_base_type/1`、`is_schema_simple_class/2`。

键类型由 `is_key/1` 枚举：`sys:'Lexical'`、`sys:'Hash'`、`sys:'ValueHash'`、`sys:'Random'`、`sys:'UuidV7'` 五种。`refute_class_key/2` 用 `xrdf_added(Schema, Class, sys:key, Key_Obj)` 只检查本次新增的键对象——**schema 校验只针对变更多的部分**，而非全量重扫。`schema_property_is_mandatory/4` 判定属性是否必填时，沿 `schema_class_subsumed/3` 找祖先并读 `sys:mandatory` 指向 `rdf:nil`，命中即 true，否则 false。

## 怎么实现的

**图读取双路径。** `database_schema(Validation_Object, Schema)` 取到 schema 描述符后，`schema_read_layer/2` 尝试从 `read_write_obj` 里拿 `Layer`。拿到就走 tabled 版本（如 `is_schema_enum_tabled/2`、`schema_class_predicate_type_tabled/4`、`schema_type_descriptor_tabled/3`），这些谓词都声明为 `:- table ... as private`；拿不到就直接在原始描述符上 `xrdf/4`。两条路径的语义相同，差别只在是否记忆化。

**属性解析的四个分支。** `schema_class_predicate_type/4` 依次尝试 `schema_class_predicate_oneof_step/4`（简单类上的 `oneOf` 定义）、`schema_class_predicate_conjunctive_type_step/4`（组合类型）、`schema_class_super/3` 递归父类。所有分支都在 tabled 版本里各有一条对应子句，且递归调用 `schema_class_predicate_type_tabled/4` 本身——**继承链上的解析结果也被缓存**。

**约束校验的 witness 化。** 文件里有大量 `refute_*` 谓词，它们不抛异常而是产出 `witness{ '@type': ... }` 字典。例如 `refute_schema_context_documentation/3` 分别检查 `sys:'SchemaDocumentation'` 类型、`sys:authors` 的 xsd:string 列表、`sys:title` 与 `sys:description` 的 xsd:string 字面量，每条失败给出一个带 reason 的 witness。`refute_class_key/2` 用 `xrdf_added` 只看本次新增键；`refute_key_obj/3` 之类则检查 `is_key/1` 是否是五种合法键类型之一。

**抽象与具体子类。** `concrete_subclass/3` 与 `is_abstract/2`、`is_subdocument/2` 配合，允许 schema 声明抽象父类与可展开的子文档。`is_schemaless/1` 则给出逃生舱：当数据库被标为 schemaless，后续 `needs_schema_validation/2` 会跳过 schema 检查（见 b02）。类型描述符的 `tagged_union(B,_)`、`set(B,_,_)`、`cardinality(B,_,_)` 等形态由 `type_descriptor_class/2` 统一取回内部基类 B，供推理阶段做包含判定。

## 关键取舍

**源码事实：** `schema_class_predicate_type/4` 的四条子句依次是 oneof step、conjunctive step、`schema_class_super(Schema,Class,Super)` 递归；`is_schema_enum/2` 在有 `schema_read_layer` 时改走 `is_schema_enum_tabled/2`；`set(Class,N,M)` 的 `N` 缺省 `0`、`M` 缺省 `inf`，`array` 的 `Dimensions` 缺省 `1`；`is_key/1` 列出五种键类型含 `sys:'UuidV7'`；`schema_property_is_mandatory` 检查 `xrdf(Schema, TypeNode, sys:mandatory, rdf:nil)`。

**架构推论：** 「schema 即图」让 schema 变更复用同一套三元组事务与版本图，不需要单独的 DDL 提交路径。

**架构推论：** 「tabled 判定」把高频的类型判别从重复图扫描变成记忆化查找，代价是必须小心表与事务层的生命周期。

**架构推论：** 「继承链解析属性」使 schema 声明可以复用，但解析路径变长，需要 tabled 版本兜住性能。

**架构推论：** 「缺省基数 0..inf」让未声明约束的集合保持宽松，符合 schema 逐步收紧的演化路径。

而有一处主核明显更强：**主核 `engine/db/` 的 catalog 是结构化关系表**，可直接 `SELECT ... FROM pg_attribute WHERE attnotnull` 查询列、类型、非空约束，约束以系统目录形式可被 SQL 检查；TerminusDB 的 schema 是 RDF 图，属性类型要靠 Prolog 谓词沿继承链解析，没有等价的声明式查询接口——想回答「哪些类用了某个属性」必须写 WOQL 或读 Prolog 源码，而不是查一张表。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/core/document/schema.pl` | `class_predicate_type` | 沿继承链解析属性类型 |
| `src/core/document/schema.pl` | `type_descriptor` | 属性类型映射为 Prolog 描述符 |
| `src/core/document/schema.pl` | `is_key` / `is_schema_enum` | 键类型集合与枚举类型判定 |
| `src/core/document/schema.pl` | `is_schemaless` / `concrete_subclass` | 无模式模式与具体子类解析 |
| `src/core/document/schema.pl` | `schema_property_is_mandatory` | 必填属性判定 |

## 参考

- [TerminusDB 源码仓库](https://github.com/terminusdb/terminusdb)
- [TerminusDB Schema 文档](https://terminusdb.com/docs/schema)
- [W3C RDF 11.2 RDF Semantics](https://www.w3.org/TR/rdf11-mt/)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的关系型 catalog，schema 建模给 agent 工程的启示有五条。

其一，**元数据与业务数据同构**。schema 也是一张图，复用同一套事务与版本机制；agent 的提示词模板、工具描述也应与业务数据共用一套存储，避免双轨漂移。

其二，**高频判定做记忆化**。类型是否枚举用 tabled 谓词缓存，agent 反复查询的路由规则也应缓存判定结果。

其三，**继承解析要显式列出分支**。`schema_class_predicate_type/4` 的四个分支就是四个 fallback，agent 的多级配置解析也应逐层显式查找，而非隐式合并。

其四，**缺省值要宽松可演进**。`set` 的 0..inf 给 schema 演化留出空间，agent 的约束初值不宜过紧，先宽后紧更稳。

其五，**只校验变更部分**。`refute_class_key` 用 `xrdf_added` 限定在本次增加，agent 的增量校验也应对 diff 而非全量输入。
