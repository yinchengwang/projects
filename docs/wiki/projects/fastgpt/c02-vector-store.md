---
project: fastgpt
feature: vector-store
title: 多后端向量库适配
page_type: feature
schema_version: 1
refs:
  - path: packages/service/common/vectorDB/controller.ts
    symbols: [getVectorObj, recallFromVectorStore, insertDatasetDataVector]
  - path: packages/service/core/ai/embedding/index.ts
    symbols: [getVectors]
---
## 一句话职责

在 pg/mongo/milvus/oceanbase/opengauss/seekdb 六种向量后端上提供统一写入、删除、召回与计数接口，并用 Redis 租约做跨实例并发限流。

## 机制是什么

`getVectorObj()` 是一个工厂：`switch (getVectorType())` 根据系统配置返回 `MongoVectorCtrl` / `SeekVectorCtrl` / `ObVectorCtrl` / `MilvusCtrl` / `OpenGaussVectorCtrl` / `PgVectorCtrl`（默认）。模块加载时 `const Vector = getVectorObj()` 固定单例，意味着**后端类型在进程启动后不动态切换**。六种后端都实现 `VectorControllerType`，上层只面对统一接口。

**向量写入与文本解耦。** `insertDatasetDataVector` 的 docstring 说明「`inputs` 的 text/image 类型只用于告诉 embedding 模型如何生成向量；进入向量库时已经统一成 number[][]，向量库本身不区分文本向量或图片向量」。传入 string 时保持旧行为按文本生成。该函数的顺序是：`getVectors({ model, inputs: embeddingInputs, type: 'db' })` → `retryFn(() => Vector.insert(...))` → `invalidateVectorCounts(...)`。**先 embedding、再重试写入、最后失效缓存**，三步失败都会抛错。

第二个机制是「跨实例召回额度」。`recallFromVectorStore` 注释「所有向量库召回共用跨实例并发额度；每次数据库重试都重新获取额度并读取最新配置。未配置并发上限时直接召回；lease 协调错误直接上抛，避免重复排队加重过载」。实现上用 `retryFn(() => trackVectorRecallLease({ runWithLease: (fn) => recallLease.withConcurrency({ key: 'vector:recall', concurrency: () => getSystemInstanceConfig().vector.vectorRecallConcurrency ?? 0, ttlMs: 30000, renewIntervalMs: 10000, fn }), runRecall: () => Vector.embRecall(props) }))`。租约每 10 秒续期，失败后 30 秒过期——**额度过期时间大于续期间隔，容忍短暂协调故障**。

第三个机制是「计数缓存与并发合并」。`getCachedVectorCount` 先查 `VectorCountCache`，命中直接返回；未命中时按 `JSON.stringify(scope)` 把并发 miss 合并成一个 Promise（`pendingVectorCounts`），避免检索高峰放大 COUNT 开销。异步回填 Redis 并通过 `Symbol.for('fastgpt.vectorStore.hooks')` 上的 `onDatasetCounted` 通知业务层——用 `Symbol.for` 是因为「启动入口和 API 可能属于不同 Next bundle，回调不能保存在各自的模块副本中」。通知失败只记日志、不改变计数结果；下一次真实统计仍会通知，缓存命中不重复投递。

## 怎么实现的

`invalidateVectorCounts` 同时失效团队总数与各 dataset 计数：`Promise.all([vectorCountCache.invalidate({ teamId }), ...new Set(datasetIds).map(...)])`。`deleteDatasetDataVector` 兼容新旧签名（`'datasetIds' in props` 判断批量或单库），删除成功后同样失效计数。`refreshDatasetDataVectorCreateTime` 按 100 一批刷新旧向量时间，任一批重试耗尽则中止，注释明确「调用方不能继续生成或提交新索引」。

`embedding/index.ts` 的 `getVectors` 是所有 embedding 请求的最后入口，包一层 `trackDatasetEmbeddingPerf`。`executeGetVectors` 用 Zod `InputItemSchema`（`type: 'text' | 'image'`）校验输入，空输入抛 `createEmptyInputEmbeddingError()`；文本输入批量 `countPromptTokensBatch` 后逐条 `truncateTextByFormattedTokenLimit`（注释「仅对 text 做单条截断兜底，不做拆分；知识库入库这类需要保留完整内容的场景，应在上游先拆成多条 index」）。图片输入转成 `{ type: 'image_url', image_url: { url } }`，图片 token 固定按 1 计。响应经 `unwrapEmbeddingResponse` 兼容带 `withResponse()` 的客户端，`decodeEmbedding` 支持 base64 IEEE 754 float32 解码，`formatVectors` 把向量补齐/截断到 1536 维并可做 L2 归一化。错误分类由 `classifyEmbeddingError`/`inspectEmbeddingFailure`/`normalizeEmbeddingFailure` 与 `pickEmbeddingRetryHeaders` 处理——**retry 指令从响应头提取**，而不是硬编码规则。

## 关键取舍

**源码事实：** `packages/service/common/vectorDB/controller.ts`（246 行）`getVectorObj` 的 switch 覆盖 mongo/seekdb/oceanbase/milvus/opengauss/pg（默认）；`insertDatasetDataVector` docstring「向量库本身不区分文本向量或图片向量」；`recallFromVectorStore` 的 `withConcurrency` 参数 `ttlMs: RECALL_LEASE_TTL_MS`（30000）、`renewIntervalMs: 10000`；`vectorStoreHooksKey = Symbol.for('fastgpt.vectorStore.hooks')` 注释「启动入口和 API 可能属于不同 Next bundle」。第 191 行注释「同一节点的并发 miss 合并为一次 COUNT」。`packages/service/core/ai/embedding/index.ts`（341 行）第 107 行注释「仅对 text 做单条截断兜底，不做拆分」。

**架构推论：** 「进程启动时固定后端」简化运行期分支，但切换后端必须重启，不适合多租户按租户选后端。

**架构推论：** 「租约 TTL > 续期间隔」是容错窗口设计：短暂协调故障不会立即释放额度。

**架构推论：** 「计数缓存异步回填 + 并发合并」把热点 COUNT 变成一次查询，代价是计数短暂不精确。

**架构推论：** `Symbol.for` 解决多 bundle 单例问题，是用全局符号命名空间换跨 bundle 一致性。

而有一处主核明显更强：**存储后端的可观测性与一致性视图**。`getVectorType()` 的后端选择没有对外暴露「当前用的是哪种、为什么」；PG 的 `pg_settings` 与 `pg_stat_user_tables` 能回答配置来源与实际存储统计，MVCC 快照给出一致读视图。**「配置可见 + 一致读」是主核更强的纪律。**

对 agent 工程最直接的价值有五条。其一，**「统一存储接口 + 工厂选择」**：agent 的记忆后端可替换。其二，**「跨实例租约限流」**：共享外部资源要有分布式额度。其三，**「异步计数缓存 + miss 合并」**：热点统计不要每次打库。其四，**「错误分类与 retry 头」**：上游故障按响应指令重试。其五，**「截断不拆分」**：明确上游职责边界，避免静默丢失内容。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/common/vectorDB/controller.ts` | `getVectorObj` | 六后端工厂（启动期固定） |
| `packages/service/common/vectorDB/controller.ts` | `recallFromVectorStore` | 跨实例租约限流召回 |
| `packages/service/common/vectorDB/controller.ts` | `insertDatasetDataVector` | embedding + 写入 + 计数失效 |
| `packages/service/core/ai/embedding/index.ts` | `getVectors` | embedding 统一入口与截断 |

## 参考

- [FastGPT 向量库控制器](https://github.com/labring/FastGPT/blob/main/packages/service/common/vectorDB/controller.ts)
- [FastGPT embedding 实现](https://github.com/labring/FastGPT/blob/main/packages/service/core/ai/embedding/index.ts)
- [PostgreSQL MVCC 文档](https://www.postgresql.org/docs/current/mvcc.html)
- [Redis 分布式锁模式](https://redis.io/docs/latest/develop/use-patterns/distributed-locks/)

## 与主核 / AI 的关系

FastGPT 的向量库适配与主核（多模态数据库内核）在「**同一逻辑接口后面切换物理存储**」这个问题上同构——PG 的 `TableAm` 与 `IndexAm` 就是这种抽象。

**「六后端统一 VectorControllerType」在主核里有精确对应：PG 的表访问方法（heap/amd）。** `SeqScan` 节点不关心底层是堆表还是列存；FastGPT 的 `recallFromVectorStore` 不关心底层是 pgvector 还是 Milvus。但 PG 通过 `pg_class.relam` 暴露当前访问方法，FastGPT 的 `getVectorType()` 选择不可查询。

**「租约限流」在主核里有对照：PG 的 `max_connections` 与连接池。** 两者都限制并发访问共享资源的客户端数；租约的 TTL/续期对应连接的 idle timeout。

**「计数缓存」在主核里有对应：PG 的 relcache `reltuples` 估算。** `pg_class.reltuples` 也是异步更新的统计近似值，`ANALYZE` 对应这里的真实 COUNT 回填。

**「Symbol.for 跨 bundle 单例」在主核里有对照：PG 的共享内存（`shared_buffers`）。** 多个 backend 通过共享内存共享同一份状态，避免各自副本不一致。

而有一处成熟度差距值得警惕：**FastGPT 的计数是近似值且没有「何时过期、上次统计时间」视图；PG 的 `pg_stat_user_tables.last_analyze` 与 `n_live_tup` 把统计时间与实际估计一起暴露**。**「近似值要带时间戳与来源」是主核更强的观测纪律。**

对 agent 工程最直接的价值有五条。其一，**「统一接口 + 工厂」**：记忆后端可替换。其二，**「跨实例租约」**：共享资源需分布式额度。其三，**「并发 miss 合并」**：热点统计合并成一次查询。其四，**「retry 指令从响应头取」**：按上游反馈重试。其五，**「近似值要可解释」**：缓存统计要带来源与时效。
