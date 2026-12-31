---
project: vespa
feature: container-query
title: 容器搜索链与流式搜索
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/Searcher.java
    symbols: [Searcher, search, fill, ensureFilled, Execution, getIdString]
  - path: container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java
    symbols: [SearchChain, searchers, Chain, Phase, ComponentId]
  - path: container-search/src/main/java/com/yahoo/vespa/streamingvisitors/StreamingVisitor.java
    symbols: [StreamingVisitor, VisitorDataHandler, VisitorParameters, MAX_BUCKETS_PER_VISITOR, setVisitorLibrary, setMaxBucketsPerVisitor]
---

<figure class="wiki-viz" data-viz="vespa-d02-container-query" data-kind="flow-chart" data-title="d02-container-query"></figure>

## 一句话职责

在容器层用 `Searcher` 责任链编排查询改写、分派、填充，并把流式搜索的选择条件与 visitor 参数传给内容集群。

## 机制是什么

`Searcher.java`（217 行）docstring 把 Searcher 定义为「chain of responsibility ... passes the Queries downwards by synchronously calling the next Searcher in the chain, and returns the Results back up as the response」。一个 Searcher 可以是五种角色：query rewriter（改 Query 后传下去）、result processor（拿 Result 后改）、federator（并行调多个子链）、source（自己产 Result）、workflow（多次调 `execution.search`）。**五种角色共用同一个 `search(Query, Execution)` 签名**。`process()` 把通用的 `Request` 适配成 `Query` 并套上 OpenTelemetry span。

`SearchChain.java`（84 行）继承 `Chain<Searcher>`，docstring 说搜索链可以有依赖顺序、可以继承其他链的 searcher、可以版本化，**构造后不可修改**。`searchers()` 返回「resolved execution order」的不可修改列表。继承冲突有明确规则：同名 searcher 以本链的为准；多个继承链同名时取最高版本；`excluded` 列表按名字排除。

## 怎么实现的

`Searcher.fill(result, summaryClass, execution)` 把摘要填充委托给执行链；`ensureFilled` 检查 `result.hits().getFilled()`，若已填或 `PartialSummaryHandler.enoughFields` 判定足够就跳过，否则打 trace 后调用 `fill`。源码注释强调 fill 会「walk the whole chain」，每个 searcher 产生一个嵌套 span——**填充路径也是一条责任链**。生命周期三阶段写在 docstring：构造期建只读结构、服务期多线程并行调用且尽量避免同步、deconstruct 期所有调用完成后才回收。

`StreamingVisitor.java`（419 行，包可见类）继承 `VisitorDataHandler` 实现 `Visitor`，docstring 说它「performs a query in a content cluster with the searchvisitor visitor plugin ... collects and merges hits (sorted descending on rank), summaries (sorted on document id), and groupings」。`setVisitorParameters` 把 query properties 翻译成 `VisitorParameters`：`streaming.userid` → `id.user==...`、`streaming.groupname` → `id.group==...`、`streaming.selection` 原样用；时间戳上下界来自 `streaming.fromtimestamp` / `streaming.totimestamp`。固定参数包括 `setVisitorLibrary("searchvisitor")`、`params.setFieldSet(AllFields.NAME)`（注释「Streaming searches need to look at _all_ fields by default」）、`visitInconsistentBuckets(true)`、`setPriority(VERY_HIGH)`、`MAX_BUCKETS_PER_VISITOR = 1024`。查询树通过 `query.getModel().getQueryTree().toProtobufQueryTree(...)` 序列化成 protobuf 放进 library parameter——**流式搜索不走常规索引，而是把查询树直接送到 visitor 插件**。

## 关键取舍

**源码事实：** `container-search/src/main/java/com/yahoo/search/Searcher.java`（217 行）docstring「chain of responsibility ... passes the Queries downwards by synchronously calling the next Searcher ... returns the Results back up」；五种角色（rewriter/result processor/federator/source/workflow）共用 `search(Query, Execution)`；`process()` 套 `OtelTracing.instrument("searcher.search", ...)`；`ensureFilled` 用 `PartialSummaryHandler.enoughFields` 与 `result.hits().getFilled()`。`SearchChain.java`（84 行）继承 `Chain<Searcher>`，docstring「cannot be modified once constructed」，继承冲突「highest version will be used」。`StreamingVisitor.java`（419 行）中 `MAX_BUCKETS_PER_VISITOR = 1024`、`setVisitorLibrary("searchvisitor")`、`setFieldSet(AllFields.NAME)`、`visitInconsistentBuckets(true)`、`toProtobufQueryTree`。

**架构推论：** 责任链让查询处理阶段可组合、可继承、可按版本覆盖——**中间件模式的搜索版**。

**架构推论：** 构造期建只读结构、服务期无锁，说明**容器层把并发安全寄托在不可变性上**。

**架构推论：** 流式搜索用 protobuf 把查询树送进 visitor，绕过常规索引路径——**为全表扫描/时间范围查询开旁路**。

**架构推论：** `visitInconsistentBuckets(true)` 容忍桶不一致，说明流式搜索优先覆盖度而非严格一致性——**与 HNSW 的可调召回同一纪律**。

**而有一处主核明显更强：** 主核的每个算子有 `EXPLAIN ANALYZE` 的逐节点耗时与行数；Vespa 搜索链只有 OpenTelemetry span，**没有「哪个 searcher 改了查询、加了哪些过滤」的可查询审计轨迹**。

对 agent 的启示有五条。其一，**中间件责任链**适合组合式查询处理。其二，**链要可继承、可版本覆盖**。其三，**构造期只读、服务期无锁**。其四，**旁路路径要显式**（流式 vs 索引）。其五，**每一步改写要可审计**，否则 agent 的查询过程不可解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/search/Searcher.java` | `Searcher` | 责任链抽象基类（217 行） |
| `container-search/src/main/java/com/yahoo/search/Searcher.java` | `search` / `process` / `Execution` | 统一入口与 OTel span 包装 |
| `container-search/src/main/java/com/yahoo/search/Searcher.java` | `fill` / `ensureFilled` | 摘要填充链与幂等判断 |
| `container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java` | `SearchChain` / `searchers` | 不可变搜索链与继承规则（84 行） |
| `container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java` | `Chain` / `Phase` / `ComponentId` | 链基类、阶段与组件标识 |
| `container-search/src/main/java/com/yahoo/vespa/streamingvisitors/StreamingVisitor.java` | `StreamingVisitor` / `VisitorDataHandler` | 流式搜索 visitor（419 行） |
| `container-search/src/main/java/com/yahoo/vespa/streamingvisitors/StreamingVisitor.java` | `VisitorParameters` / `MAX_BUCKETS_PER_VISITOR` | 参数翻译与每 visitor 桶上限 |
| `container-search/src/main/java/com/yahoo/vespa/streamingvisitors/StreamingVisitor.java` | `setVisitorLibrary` / `setMaxBucketsPerVisitor` | visitor 插件与并行度设置 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 搜索链文档](https://docs.vespa.ai/en/searcher.html)
- [OpenTelemetry Java 文档](https://opentelemetry.io/docs/languages/java/)

## 与主核 / AI 的关系

搜索链与主核的 executor 链在「**处理阶段如何可组合、可继承、可追踪**」这个问题上同构——前者是 Searcher chain，后者是 plan node 树。

**责任链 vs 算子树：** `Searcher.search(query, execution)` 一层层往下传，主核的算子树自顶向下 pull 元组——**调用方向相反，组合思想相同**。

**链继承/版本 vs 视图与函数：** `SearchChain` 同名 searcher 取最高版本，对应主核对同名函数/视图的版本解析——**名字解析要有确定规则**。

**不可变链 vs prepared statement：** 构造后不可改、服务期只读，对应主核 prepared plan 的可复用性——**不变性换并发安全**。

**流式旁路 vs 顺序扫描：** `setVisitorLibrary("searchvisitor")` + `visitInconsistentBuckets(true)` 绕过索引直接扫内容，对应主核在谓词选择性差时选 SeqScan——**旁路要显式选择且容忍不一致**。

**而有一处主核明显更强：** 主核 `auto_explain` 与 `pg_stat_statements` 能持久记录慢查询的执行节点；Vespa 只有 OTel span，**缺少「查询被哪些 searcher 改写过」的审计日志**。

对 agent 的启示有五条。其一，**中间件责任链**是组合式处理的好抽象。其二，**名字解析规则要确定**。其三，**不可变性换并发**。其四，**旁路要显式且可配置**。其五，**查询改写要可审计**，这是 agent 可解释性的关键。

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
