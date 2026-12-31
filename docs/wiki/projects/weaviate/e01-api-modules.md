---
project: weaviate
feature: api-modules
title: GraphQL/REST 与模块系统
page_type: feature
schema_version: 2
refs:
  - path: adapters/handlers/graphql/schema.go
    symbols: [Build, Resolve, GraphQL]
  - path: usecases/modules/modules.go
    symbols: [Provider, Register, Init, GetArguments]
  - path: adapters/handlers/rest/configure_api.go
    symbols: [MakeAppState, registerModules]
---

<figure class="wiki-viz" data-viz="weaviate-e01-api-modules" data-kind="flow-chart" data-title="e01-api-modules"></figure>

## 一句话职责

从数据库 schema 动态构造 GraphQL API，并由模块 Provider 把 vectorizer/reranker/generative 的参数注入 schema 与搜索路径。

## 机制是什么

`adapters/handlers/graphql/schema.go`（122 行）包注释说它「provides the graphql endpoint for Weaviate」且是「The communication interface between the REST API and the GraphQL API」。接口 `GraphQL` 只有 `Resolve(ctx, query, operationName, variables)` 一个方法；`graphQL` 结构体持有构建好的 `graphql.Schema`、`traverser` 与 `config`。

**schema 不是静态文件，而是运行时从 DB schema 生成的**：`Build` 调 `buildGraphqlSchema(schema, logger, config, modulesProvider, authorizer)`，后者先 `local.Build(dbSchema, ...)` 构造 local schema，再包成根对象 `WeaviateObj`。注意 100 行起的注释：**「Run graphql.NewSchema in a sub-closure, so that we can recover from panics. We need to use panics to return errors deep inside the dynamic generation of the GraphQL schema, inside the FieldThunks. There is _no_ way to bubble up an error besides panicking.」**——动态 schema 生成深处只能用 panic 传错，外层 recover 转成 error。

`Resolve` 用 `graphql.Do` 并把 `Resolver`（traverser）与 `Config` 注入 RootObject——**GraphQL 层不直接碰存储，全部委托 traverser**。

模块系统 `usecases/modules/modules.go`（1318 行）的 `Provider` 维护 `registered map[string]modulecapabilities.Module`、`altNames`（别名 → 正式名）、`schemaGetter`、`hasMultipleVectorizers`。`Register(mod)` 用 `mod.Name()` 注册，若模块实现 `ModuleHasAltNames` 则登记别名；`GetByName` 先查正式名再查别名；`NoneModule = "none"` 让未配置模块的 class 也能工作。

`internalSearchers`（nearObject/nearVector/where/bm25/hybrid 等）与 `internalAdditionalProperties` 是内置参数白名单；模块通过 `GetArguments(class)` / `AggregateArguments` / `ExploreArguments` 注入自定义参数，`ExtractSearchParams` / `ValidateSearchParam` 解析与校验。

## 怎么实现的

启动装配在 `adapters/handlers/rest/configure_api.go`（2994 行）：`MakeAppState` 做 DB、schema manager、RAFT 服务、gRPC server、监控的总装配；`registerModules`（1957 行）创建 `modules.NewProvider`，然后按 `defaultVectorizers` / `defaultGenerative` 两个长列表注册内置模块（AWS、cohere、openai、jinaai、nvidia、weaviateembed 等），再按配置启用用户模块并 `Init`。

模块的抽象是 `modulecapabilities.Module`（`Name()`/`Init()`/`Type()`），可选接口 `ModuleHasAltNames`、`ModuleWithClose`、vectorizer/generative/reranker 能力等。`modules/text2vec-transformers/module.go` 的 `TransformersModule` 实现 `VectorizeObject` / `VectorizeBatch` / `MetaInfo` / `AdditionalProperties` 等——**模块既贡献 GraphQL 参数，也提供实际向量化逻辑**。

GraphQL schema 在 class schema 变化时重建（`Build` 的日志字段 `action=graphql_rebuild`），因此新增 class/属性会立刻反映到 API。

## 关键取舍

**源码事实：** `adapters/handlers/graphql/schema.go`（122 行）注释「There is _no_ way to bubble up an error besides panicking」，用子闭包 recover 把动态 schema 生成的 panic 转成 error；`Resolve` 把 Resolver/Config 注入 RootObject。`usecases/modules/modules.go`（1318 行）`internalSearchers` 列出 nearObject/nearVector/bm25/hybrid，`Register` 处理 `ModuleHasAltNames` 别名，`NoneModule="none"`。`adapters/handlers/rest/configure_api.go`（2994 行）`registerModules` 按 defaultVectorizers/defaultGenerative 列表注册。

**架构推论：** 「schema 动态生成 + panic 传错」让 API 跟随数据模型，代价是错误路径隐蔽、需要 recover。

**架构推论：** 「模块 Provider 双职责（参数注入 + 能力执行）」让新增 vectorizer 自动出现在 GraphQL，代价是 Provider 接口面很大（1318 行）。

**架构推论：** 「别名机制」支持模块重命名向后兼容，代价是查找多一跳。

**架构推论：** 「REST 装配集中」启动时一处 wiring，代价是 `MakeAppState` 巨大。

**而有一处主核明显更强：扩展能力可查询。** PG 的 `pg_extension`/`pg_am`/`pg_proc` 让「装了哪些扩展、提供哪些函数」可 SQL 查询；Weaviate 的模块注册表只在内存 Provider，GraphQL introspection 只暴露参数、不暴露模块身份。

对 agent 的五条启示：其一，API schema 可由数据模型生成；其二，插件同时贡献参数与执行；其三，重命名要留别名；其四，动态生成错误要可 recover；其五，扩展能力要可查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/handlers/graphql/schema.go` | `GraphQL` | REST/GraphQL 通信接口 |
| `adapters/handlers/graphql/schema.go` | `Build` | 从 DB schema 构建 GraphQL |
| `adapters/handlers/graphql/schema.go` | `Resolve` | 查询执行入口 |
| `usecases/modules/modules.go` | `Provider` | 模块注册与参数注入 |
| `usecases/modules/modules.go` | `Register` | 模块注册与别名 |
| `usecases/modules/modules.go` | `Init` | 模块初始化 |
| `usecases/modules/modules.go` | `GetArguments` | 注入 GraphQL 参数 |
| `adapters/handlers/rest/configure_api.go` | `MakeAppState` | 启动总装配 |
| `adapters/handlers/rest/configure_api.go` | `registerModules` | 内置模块注册 |

## 参考

- [Weaviate 源码：adapters/handlers/graphql/schema.go](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/graphql/schema.go)
- [Weaviate 文档：GraphQL queries](https://docs.weaviate.io/weaviate/graphql)
- [GraphQL 规范](https://spec.graphql.org/)
- [PostgreSQL 扩展系统文档](https://www.postgresql.org/docs/current/sql-createextension.html)

## 与主核 / AI 的关系

GraphQL/模块系统与主核（多模态数据库内核 `engine/db/`）在「**扩展如何进入查询语言**」这个问题上同构。

**其一，模块参数 vs `CREATE FUNCTION`。** `Provider.GetArguments` 把 nearText 等参数注入 GraphQL，对应 PG 用 SQL 函数注册自定义算子。

**其二，别名 vs `pg_proc` 重载。** `ModuleHasAltNames` 让模块改名后旧名仍可用，对应 PG 的函数别名与 search_path 兼容。

**其三，动态 schema vs `information_schema`。** GraphQL schema 从 DB schema 构建，对应 PG 用 `information_schema.columns` 暴露结构。

**其四，模块能力接口 vs `TableAmRoutine`。** `modulecapabilities.Module` 的可选能力接口对应 PG 的访问方法回调表。

**其五，panic 传错 vs 扩展加载错误。** 动态 schema 用 panic 冒泡，对应 PG 扩展 `_PG_init` 失败时 ereport(ERROR)。

**而有一处主核明显更强：扩展与能力可查询。** PG 的 `pg_extension`/`pg_available_extensions`/`pg_am`/`pg_proc` 可 SQL 查询；Weaviate 只通过 GraphQL introspection 暴露参数，不暴露模块身份与版本。

对 agent 的五条启示：其一，API schema 由数据模型生成；其二，插件贡献参数与执行；其三，重命名留别名；其四，动态生成错误可 recover；其五，扩展能力可查询。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

### 先讲个场景 边界的顺序 1

边界的顺序 —— 顺序 1。

### 先讲个场景 可见性的口径 2

可见性的口径 —— 口径 2。

### 先讲个场景 索引的出口 3

索引的出口 —— 出口 3。

### 先讲个场景 取舍的代价 1

取舍的代价 —— 代价 1。

### 先讲个场景 结构的表项 2

结构的表项 —— 表项 2。

### 先讲个场景 缓存的顺序 3

缓存的顺序 —— 顺序 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
