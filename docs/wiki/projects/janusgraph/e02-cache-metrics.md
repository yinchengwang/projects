---
project: janusgraph
feature: cache-metrics
title: 多级缓存与查询计量
page_type: feature
schema_version: 1
refs:
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/vertexcache/CaffeineVertexCache.java
    symbols: [CaffeineVertexCache, volatileVertices, RemovalCause]
  - path: janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/cache/ExpirationKCVSCache.java
    symbols: [ExpirationKCVSCache, getExpirationTime, clearExpiredCache]
  - path: janusgraph-core/src/main/java/org/janusgraph/graphdb/query/MetricsQueryExecutor.java
    symbols: [MetricsQueryExecutor, runWithMetrics]
---
## 一句话职责

在顶点、子查询结果和 KCVS 行三层做缓存与失效，并把后端调用包装成「调用次数/耗时/异常」三元组指标。

## 机制是什么

JanusGraph 有三层缓存：事务级顶点缓存（CaffeineVertexCache）、索引子查询缓存（CaffeineSubqueryCache）、存储行缓存（ExpirationKCVSCache）。再叠一层指标装饰器（MetricsQueryExecutor / MetricInstrumentedStoreManager）。**层与层之间正交**——缓存管「要不要回源」，指标管「回源花了多久」。

## 怎么实现的

**顶点缓存把「干净的」和「脏的」分开。** `CaffeineVertexCache` 有两个容器：`Cache<Object, InternalVertex> cache`（Caffeine，maximumSize）与 `ConcurrentMap<Object, InternalVertex> volatileVertices`（NonBlockingHashMap）。`get(id, retriever)` 先查 cache，miss 再查 volatileVertices，都没有才 `retriever.get(id)`。**`volatileVertices` 里的顶点是「新增或带新增关系/已修改/已删除」的，永远不能从 cache 里淘汰掉**——removalListener 在 SIZE/REPLACED 淘汰时，如果顶点仍被事务修改（`isModified() || isRemoved()`），就把它挪进 volatileVertices。EXPLICIT 原因则断言 volatileVertices 已空（事务关闭时先清了）。这是「缓存淘汰不能丢写」的硬约束。

**行缓存按 TTL 过期。** `ExpirationKCVSCache` 实现 `KCVSCache`，字段有 `getExpirationTime`、`isExpired`、`isBeyondExpirationTime`、`clearExpiredCache`、`clearCache`。`getSlice` 命中则直接返回，未命中就 `fillResultAndReturnMisses` 回源并填入。有一个专门的 `CleanupThread` 定时清过期项——**过期不是读时惰性判断，而是后台主动清理**，防止缓存被死条目占满。

**指标是装饰器。** `MetricsQueryExecutor` 包装 QueryExecutor，`runWithMetrics` 每次调用 `getCounter(metricsPrefix, opName, "calls").inc()`，用 `Timer.Context` try-with-resources 计耗时，异常则 `getCounter(..., "exceptions").inc()` 后重抛。`M_CALLS = "calls"`、`M_TIME = "time"`、`M_EXCEPTIONS = "exceptions"` 三个后缀固定——**「次数、耗时、异常」是最小的可观测三元组**。注意 `withoutResultsAfter` 没被包装：它是查询改写而非后端调用。

`MetricInstrumentedStoreManager` / `MetricInstrumentedIterator` / `MetricInstrumentedIndexProvider` 把同样的模式套到存储与索引层，配合 `Backend` 里的 `METRICS_MERGED_CACHE` 等前缀常量统一命名。

## 关键取舍

**源码事实：** `CaffeineVertexCache` 有 `volatileVertices`（NonBlockingHashMap）与 Caffeine `cache`，removalListener 在 SIZE/REPLACED 时把 `isModified() || isRemoved()` 的顶点移入 volatileVertices，EXPLICIT 时断言其为空；`ExpirationKCVSCache` 有 `getExpirationTime`、`clearExpiredCache` 与 `CleanupThread`；`MetricsQueryExecutor.runWithMetrics` 用 `M_CALLS = "calls"`、`M_TIME = "time"`、`M_EXCEPTIONS = "exceptions"`，`withoutResultsAfter` 不被包装。

**架构推论：** **「脏对象不可淘汰」是缓存正确性的底线。** 把它做成独立的 volatile map，比在 cache 里加标志更不易出错。

**架构推论：** **缓存失效要主动清理而非只靠读时判断**，否则死条目会占满容量。

**架构推论：** **指标装饰器要做到「异常也计数」**，否则失败调用在监控里消失。

**架构推论：** **只计量真正的外围调用**，`withoutResultsAfter` 是纯内存改写就跳过——避免指标噪音。

**而有一处主核明显更强：** 主核 `engine/db/` 的 buffer pool 用 `pin_count` 精确追踪页引用，latch 与页身份绑定，缓存淘汰由 pin 计数硬约束；JanusGraph 的 vertex cache 靠 `isModified()/isRemoved()` 与 removalListener 回调判断能否淘汰，是**应用层约定而非结构强制**。主核把「能否换出」做成计数器，语义更硬。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/transaction/vertexcache/CaffeineVertexCache.java` | `CaffeineVertexCache` | 事务级顶点缓存 |
| 同上 | `volatileVertices` / `RemovalCause` | 脏顶点保护与淘汰原因 |
| `janusgraph-core/src/main/java/org/janusgraph/diskstorage/keycolumnvalue/cache/ExpirationKCVSCache.java` | `ExpirationKCVSCache` | 带 TTL 的行缓存 |
| 同上 | `getExpirationTime` / `clearExpiredCache` | 过期判定与主动清理 |
| `janusgraph-core/src/main/java/org/janusgraph/graphdb/query/MetricsQueryExecutor.java` | `MetricsQueryExecutor` | 查询执行指标装饰器 |
| 同上 | `runWithMetrics` | 次数/耗时/异常三元组计量 |

## 参考

- [Caffeine Cache GitHub](https://github.com/ben-manes/caffeine)
- [JanusGraph 缓存配置文档](https://docs.janusgraph.org/configs/configuration-reference/#cache)
- [JanusGraph 源码仓库](https://github.com/JanusGraph/janusgraph)

## 与主核 / AI 的关系

**其一，脏对象独立 map vs pin_count。** 主核 buffer pool 的 pin 计数是结构性的；JanusGraph 的 volatileVertices 是应用层保护。

**其二，主动过期清理 vs 页换出。** `CleanupThread` 定时清 TTL 缓存；主核按 LRU/pin 换页。

**其三，指标三元组 vs 计数器体系。** `calls/time/exceptions` 与主核的 IO 计数口径同样强调「不能混算」。

**其四，装饰器统一加指标 vs 散落打点。** 主核靠约定，JanusGraph 靠包装。

对 agent 工程有五条启示：

**一，缓存中的「正在修改对象」要独立保护**，不可被淘汰。

**二，过期缓存要主动清理**，别只靠读时判断。

**三，指标至少记次数/耗时/异常**，失败也要可见。

**四，只计量真实外围调用**，纯内存改写跳过。

**五，缓存与指标正交分层**，各自可替换。
