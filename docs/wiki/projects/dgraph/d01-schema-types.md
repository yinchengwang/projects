---
project: dgraph
feature: schema-types
title: 谓词 Schema、类型与指令解析
page_type: feature
schema_version: 1
refs:
  - path: schema/parse.go
    symbols: [Parse, parseDirective, parseScalarPair]
  - path: schema/schema.go
    symbols: [State, LoadFromDb]
---
## 一句话职责

把 DDL 风格的谓词/类型声明解析成 `pb.SchemaUpdate` 与 `pb.TypeUpdate`，并维护供查询与写入使用的内存 schema 状态。

## 机制是什么

Dgraph 没有传统的关系型 DDL，而是用 `<name: string .`、`type Person { name: string }` 这样的文本声明描述谓词与类型。`schema/parse.go` 的 `Parse` 先让 `lexText` 状态机产出词法项，再逐条解析：`parseScalarPair` 处理“谓词: 类型”基本对，检查名字里不能含 `@`、必须有冒号、类型名必须能被 `types.TypeForName` 识别；列表类型用 `[...]` 表示，并禁止 password/bool 作为列表元素。`parseDirective` 处理 `@index`、`@reverse`、`@count`、`@upsert`、`@unique`、`@lang` 等指令，每个指令先做类型约束校验，例如 `@reverse` 只允许 UID 类型，`@lang` 只允许非列表 string。

类型声明由 `parseTypeDeclaration` 处理：它解析 `type Name { ... }` 中的字段，每个字段又转成一条 `pb.SchemaUpdate`，因此类型系统实际上是“谓词声明 + 类型归属”的组合，而不是独立的列定义。`parseIndexDirective` 进一步解析 tokenizer 与向量索引规格，`resolveTokenizers` 负责把 tokenizer 名字解析为实际实现。`ParseBytes` 则把解析结果整批写入 `State()`，供运行时读取。

`schema/schema.go` 的 `State()` 返回全局 `*state`，字段包括谓词 schema 表、类型表、谓词索引/反向边缓存等。`Init(ps)` 绑定 Badger 并重置状态；`Load(predicate)` 从 `x.SchemaKey(predicate)` 读取单个谓词的 `pb.SchemaUpdate` 并覆盖内存态；`LoadFromDb` 先 `State().DeleteAll()`，再分别按 schema 前缀与 type 前缀流式装载全部定义。注释说明启动时不假定状态为空，因为增量恢复可能已经在内存里放过东西。

## 怎么实现的

`parseScalarPair` 的注释记录了一个微妙边界：`name@en: string .` 与 `<name@en>: string .` 两种形态都要拒绝，因为谓词名不允许 `@`，所以直接在解析阶段按 `itemAt` 或字符串包含 `@` 判断，避免把问题留给 lexer 的 IRI 处理。类型名统一小写后查 `types.TypeForName`，因此 schema 文本大小写不敏感。

`parseDirective` 用 switch 把指令映射到 `pb.SchemaUpdate` 的不同字段：`@reverse` 写 `Directive = REVERSE`，`@index` 写 `Directive = INDEX` 并附带 tokenizer/IndexSpecs，`@count`、`@upsert`、`@unique`、`@noconflict`、`@lang` 都是布尔开关。未知指令直接报 “Invalid index specification”，保证 schema 里不会出现被静默忽略的拼写错误。

`loadFromDB` 用 `pstore.NewStreamAt(math.MaxUint64)` 以最高读时间戳流式扫描前缀，分别处理 schema 与 type，避免一次性把全部 schema 载入内存对象后再解析。`Load` 则针对单谓词走 `NewTransactionAt`，若 key 不存在或属于被禁命名空间就安静返回。

这套设计把“文本声明 → 强类型更新对象 → 内存状态 → Badger 持久化”串成闭环。写入侧再用 `schema.State()` 校验边值类型，查询侧用 `TypeOf` 决定 tokenizer 与值转换，因此 schema 是存储与查询共同的类型权威。

## 关键取舍

**源码事实：**

- `parseScalarPair` 显式拒绝谓词名中的 `@`，并禁止 password/bool 作为列表元素。
- `parseDirective` 对每条指令做类型约束，未知指令直接报错而非忽略。
- `LoadFromDb` 启动前先 `DeleteAll()`，因为增量恢复可能已填充内存状态。
- schema 与 type 分别按前缀流式装载，使用最高读时间戳。

**架构推论：**

- 类型系统采用“谓词 + 类型归属”的轻量模型，比独立列定义更易演进。
- 指令在解析期就校验类型，把错误挡在写入路径之前。
- 内存 state 作为查询/写入共同权威，避免每次操作都读盘。

**而有一处主核明显更强：** `engine/db/` 的 catalog 层（`src/catalog/catalog.c`、`catalog_load.c`）把对象、列、类型的持久化与锁分开，且由分层门禁保证 catalog 不依赖 query/模态层；Dgraph 的解析（`schema/parse.go`）、状态（`schema/schema.go`）与运行时校验（`worker/mutation.go`）虽职责分明，但全局 `State()` 使状态边界依赖调用约定。让 agent 做 schema 变更时，主核的显式 catalog 依赖边界更稳。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `schema/parse.go` | `Parse` | schema 文本到更新对象 |
| `schema/parse.go` | `parseDirective` | 指令类型约束校验 |
| `schema/parse.go` | `parseScalarPair` | 谓词/类型对解析 |
| `schema/schema.go` | `State` | 全局内存 schema 状态 |
| `schema/schema.go` | `LoadFromDb` | 启动期装载全部 schema/type |

## 参考

- [Dgraph 官方文档：Schema](https://dgraph.io/docs/dql/schema/intro/)
- [Dgraph 源码：schema 解析器](https://github.com/dgraph-io/dgraph/blob/master/schema/parse.go)
- [Dgraph 官方文档：Types](https://dgraph.io/docs/dql/schema/type-system/)

## 与主核 / AI 的关系

`engine/db/` 的 catalog 层独立持久化对象/列/类型，且分层门禁禁止 query 依赖 modalities；Dgraph 用全局 `State()` 承载 schema，查询与写入都隐式读取它。主核的显式依赖边界更利于隔离变更。

给 agent 的启示：

1. 指令/选项要在解析期做类型约束，别让拼错的指令被静默忽略。
2. 启动装载不要假设内存为空，增量恢复可能已经填过状态。
3. schema 作为查询与写入共同的类型权威，要提供单一读取入口。
4. 大批量定义用流式前缀扫描，避免一次性构造全部对象。
5. 对照主核 catalog：把类型定义的持久化、加锁、查询拆开，降低全局状态耦合。
