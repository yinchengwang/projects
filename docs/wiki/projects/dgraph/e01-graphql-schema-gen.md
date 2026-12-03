---
project: dgraph
feature: graphql-schema-gen
title: GraphQL 模式生成与校验
page_type: feature
schema_version: 1
refs:
  - path: graphql/schema/schemagen.go
    symbols: [FromString, NewHandler, genDgSchema]
---
## 一句话职责

把用户写的 GraphQL SDL 扩展成完整可执行的 GraphQL 模式，同时生成对应的 Dgraph 谓词 schema，并在多阶段校验后产出 handler。

## 机制是什么

Dgraph 的 GraphQL 层不是把用户 SDL 原样执行，而是“补全 + 校验 + 派生”。`graphql/schema/schemagen.go` 的 `FromString` 是最简入口：把 `validator.Prelude` 与用户 schema 一起交给 `parser.ParseSchemas`，再做 `ValidateSchemaDocument`，最后通过 `AsSchema` 转成内部 `Schema` 抽象。这个入口适合测试和小规模使用，因为它不做生成式字段扩展。

`NewHandler` 走完整链路，注释把设计意图写得很清楚：用户输入只描述类型、关系与可搜索性，缺乏标量/指令定义，因此不能直接作为合法 GraphQL；系统会先解析原输入并做 pre-GQL 校验，补上所需定义，再做标准 GraphQL 校验，再做“对我们这层是否有意义”的 post-GQL 校验，最后才追加查询与变更字段。具体步骤包括：解析 `# Dgraph.Authorization` 元信息；把 type extension 统一转成带 `@extends` 的 definition；`preGQLValidation` 只允许用户该写的东西；`expandSchema` 把 `@search`、`@withSubscription` 等展开；`ValidateSchemaDocument` 做标准 GraphQL 合法性检查；`postGQLValidation` 检查 Dgraph 特有约束（ID 数量、`@auth` 规则、inverse 关系等）。

完成校验后，`genDgSchema` 生成 Dgraph 谓词 schema（把 GraphQL 字段映射为谓词与 tokenizer），`completeSchema` 追加 get/query/add/update/delete/aggregate 等生成式字段，`cleanSchema` 清理内部辅助类型。若最终没有 query 与 mutation 字段就报错。若 Authorization 元信息带 JWKUrls，还会初始化 HTTP client 并预取 JWK。`handler` 同时持有 `input`、`dgraphSchema`、`completeSchema`、`originalDefs` 与 `schemaMeta`，供后续执行与 introspection 使用。

## 怎么实现的

`NewHandler` 开头就拒绝空 schema；`parseMetaInfo` 从注释里抽出鉴权配置。type extension 的处理有一个细节：`Query` 与 `Mutation` 的 extension 不加 `@extends`，因为 `extend type Query` 与直接声明 `type Query` 等价；其他类型的 extension 则加 `@extends` 并合并进 definitions。Apollo federation 的 `@provides` 会收集到 `providesFieldsMap`，后续 `completeSchema` 用它决定是否生成相应字段。

校验分三层是关键：`preGQLValidation` 防止用户定义不该定义的标量/指令；标准 `ValidateSchemaDocument` 保证 GraphQL 语法合法；`postGQLValidation` 检查 Dgraph 语义约束（例如 ID 字段数量、inverse 关系一致性）。这三层从“用户能写什么”到“GraphQL 能不能解析”再到“我们能不能执行”，逐层收紧。

`genDgSchema` 与 `completeSchema` 是同一份输入的两种输出：前者给 Dgraph 谓词层使用，后者给 GraphQL 执行层使用。这样 GraphQL 字段与底层谓词由同一 AST 派生，不会因手工维护两份定义而漂移。`GQLSchemaWithoutApolloExtras` 还会为 Apollo Gateway 去掉不兼容的 `@custom`/`@generate`/`@auth` 与 `_Entity` union，注释直接引用了 Apollo Server 的 issue。

## 关键取舍

**源码事实：**

- `NewHandler` 明确采用“pre-GQL → 标准 GraphQL → post-GQL”三层校验。
- type extension 统一转成 definition，但 Query/Mutation 例外。
- `genDgSchema` 与 `completeSchema` 从同一 AST 派生两种输出。
- Apollo 兼容模式会去掉 `_Entity`、`@custom`、`@generate`、`@auth` 等定义。

**架构推论：**

- 用户提供最小声明、系统补全剩余部分，降低用户出错面，但把复杂度转到生成期。
- 三层校验让错误消息更精确：是用户写错、GraphQL 不合法，还是 Dgraph 不支持。
- 双输出同源，避免 GraphQL 字段与底层谓词定义漂移。

**而有一处主核明显更强：** `engine/db/` 的 catalog 层把对象定义持久化为结构化元数据（`src/catalog/catalog.c`），加载与写入分离；Dgraph 的 GraphQL schema 每次启动都要从文本重新解析、扩展并校验，虽然同源但生成链较长。若 agent 需要“定义一次、长期稳定”的模式模型，主核的 catalog 持久化更直接。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphql/schema/schemagen.go` | `FromString` | 简化入口：解析并转内部 Schema |
| `graphql/schema/schemagen.go` | `NewHandler` | 完整生成链与三层校验 |
| `graphql/schema/schemagen.go` | `genDgSchema` | 从 GraphQL AST 派生谓词 schema |

## 参考

- [Dgraph 官方文档：GraphQL 概览](https://dgraph.io/docs/graphql/)
- [Dgraph 源码：GraphQL schema 生成](https://github.com/dgraph-io/dgraph/blob/master/graphql/schema/schemagen.go)
- [GraphQL 规范：Schema 与类型系统](https://spec.graphql.org/October2021/#sec-Type-System)

## 与主核 / AI 的关系

`engine/db/` 把定义持久化为 catalog 元数据，Dgraph 的 GraphQL 生成链则在启动期从文本重建。主核的“定义持久化 + 加载分离”更适合长期稳定的模式模型。

给 agent 的启示：

1. 让用户只写最小声明，系统补全标准定义，但要给补全过程分层校验。
2. 三层错误定位（用户写法 / 标准合法性 / 框架语义）比单一校验更可诊断。
3. 上层 API 与底层存储定义从同一 AST 派生，避免双份定义漂移。
4. 兼容网关时显式剥离不兼容定义，并把原因写进注释/issue 链接。
5. 对照主核 catalog：若模式稳定，持久化结构化定义比每次从文本重建更直接。
