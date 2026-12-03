---
project: dgraph
feature: graphql-rewrite
title: GraphQL 到 DQL 的查询与变更重写
page_type: feature
schema_version: 1
refs:
  - path: graphql/resolve/query_rewriter.go
    symbols: [NewQueryRewriter, rewriteAsGet]
  - path: graphql/resolve/mutation_rewriter.go
    symbols: [NewAddRewriter, NewUpdateRewriter]
---
## 一句话职责

把类型化的 GraphQL 查询/变更翻译成 DQL 查询树与 upsert mutation，并把鉴权规则、过滤、类型约束与 inverse 边一并编织进生成结果。

## 机制是什么

GraphQL 层最终要落到 Dgraph 的 DQL 执行器上，这层翻译由 `graphql/resolve/` 的 rewriter 完成。`NewQueryRewriter` 返回查询重写器；`rewriteAsGet` 处理 `getX(id/xid)` 这类查询：先做静态 RBAC 判断，若为 `Negative` 就返回一个空壳查询；对 interface 还要逐个实现类型判断；无 XID 参数时按 UID 查询并加顶层类型过滤；有 XID 时按参数名排序后生成 `eq` 过滤树，最后统一加 UID、类型过滤、`@cascade` 与鉴权查询。`rewriteAsQuery`/`entitiesQuery` 处理列表查询，`rewriteAsSimilarByIdQuery`/`rewriteAsSimilarByEmbeddingQuery` 处理向量相似查询。

变更重写由 `NewAddRewriter`、`NewUpdateRewriter`、`NewDeleteRewriter` 三种 rewriter 提供。`mutationFromFragment` 把内部 mutation fragment 转成 `dgoapi.Mutation`：条件拼接成 `@if(a AND b)`，`setBuilder`/`delBuilder` 生成 `SetJson`/`DeleteJson`。XID 与 UID 引用要先做存在性检查：`checkXIDExistsQuery` 构造 `eq(xidPred, value)` 查询并查询 `uid` 与 `dgraph.type`；`checkUIDExistsQuery` 则按 UID 构造查询。`asIDReference` 处理“引用另一个节点”的场景：注释举例说明 add Post 时若 author 是已有节点且存在 inverse 关系，就必须在 mutation 里补上反向边。

`rewriteObject` 的注释记录了重要边界：GraphQL 校验只保证参数类型正确、非空值不为 null；深层变更还需对引用类型做额外检查。注释明确“当前 add 会强制 schema 的 `!` 约束，但 update 不会”，并说明这是有意接受的折中——update 把非 null 字段设为 null 会在查询结果里触发 GraphQL error propagation。

## 怎么实现的

`rewriteAsGet` 里 XID 参数先按名字排序再构造过滤，注释写明“iterate over map in sorted order to ensure consistency”，说明生成结果是确定性字符串，这对测试快照与缓存很关键。RBAC 判断分为静态规则与选择集规则：`auth.evaluateStaticRules` 先决定整个查询能否执行；`selectionAuth` 再把字段级规则追加为额外 DQL 查询；最后 `auth.addAuthQueries` 把规则编织进主查询。这样鉴权不是事后过滤，而是查询结构的一部分。

`checkXIDExistsQuery` 的输出始终是 `dql.GraphQuery`：属性名用变量名，函数 `eq` 的参数是 Dgraph 谓词名与经 `maybeQuoteArg` 处理的值，子节点固定为 `uid` 与 `dgraph.type`。这说明 GraphQL 层并不直接生成最终 DQL 文本，而是生成 DQL AST，由下游 `query.ToSubGraph` 消费。

变更侧的 `mutationFromFragment` 把 conditions 拼成 `@if`，这意味着 upsert 的条件执行语义由 DQL 层承担。inverse 边通过 `addInverseLink`/`addAdditionalDeletes` 维护，且删除旧边只在非 remove 操作时发生。注释里那段完整示例解释了为什么这些补充 mutation 不可省略：否则 inverse 关系会单边悬挂。

## 关键取舍

**源码事实：**

- `rewriteAsGet` 对 XID 参数排序后生成过滤，保证输出确定。
- 鉴权分为静态规则、选择集规则与主查询编织三步。
- 存在性检查生成 DQL AST 而非最终文本，子节点固定含 `uid` 与 `dgraph.type`。
- 深层变更中 add 强制非空约束，update 不强制，注释明确这一折中。

**架构推论：**

- 生成 DQL AST 而非字符串，让 GraphQL 层与 DQL 解析器解耦。
- 鉴权内联进查询，避免事后过滤带来的数据泄露窗口。
- 确定性输出便于测试与缓存，代价是每次都要排序参数。

**而有一处主核明显更强：** `engine/db/` 的查询层（`src/query/exec_group.c`）直接消费 catalog 中的列/类型定义，没有“上层语言再重写一遍”的环节；Dgraph 的 GraphQL 重写器要把类型、鉴权、inverse 边重新编码成 DQL AST，链路更长且要维护两份语义的一致性。让 agent 做查询语义变更时，主核的单层执行路径更短。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphql/resolve/query_rewriter.go` | `NewQueryRewriter` | 查询重写器构造 |
| `graphql/resolve/query_rewriter.go` | `rewriteAsGet` | get 查询到 DQL AST |
| `graphql/resolve/mutation_rewriter.go` | `NewAddRewriter` | add 变更重写 |
| `graphql/resolve/mutation_rewriter.go` | `NewUpdateRewriter` | update 变更重写 |

## 参考

- [Dgraph 官方文档：GraphQL 查询](https://dgraph.io/docs/graphql/queries/)
- [Dgraph 源码：GraphQL 查询重写](https://github.com/dgraph-io/dgraph/blob/master/graphql/resolve/query_rewriter.go)
- [GraphQL 规范：变量与输入值](https://spec.graphql.org/October2021/#sec-Values-of-Correct-Type)

## 与主核 / AI 的关系

`engine/db/` 的查询层直接消费 catalog 定义，无二次重写；Dgraph 的 GraphQL → DQL AST 链路更长，需要同步维护类型、鉴权与 inverse 边语义。主核的短链路更利于语义一致性。

给 agent 的启示：

1. 生成中间 AST 而非字符串，能让上层语言与底层执行器解耦。
2. 鉴权要内联进查询结构，别在结果返回后再过滤。
3. 输出要确定性：对 map 迭代排序，便于快照测试与缓存。
4. 关系型变更要显式补 inverse 边，否则会留下单边悬挂。
5. 对照主核：能直接消费 catalog 时，避免再加一层语言重写。
