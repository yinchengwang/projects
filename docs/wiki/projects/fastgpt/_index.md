---
project: fastgpt
page_type: overview
display_name: FastGPT
repo: https://github.com/labring/FastGPT
license: NOASSERTION
language: TypeScript
stars: 30081
stars_as_of: 2026-11-22
refs:
  - path: packages/service/core/workflow/dispatch/index.ts
    symbols: [dispatchWorkFlow, runWorkflow]
  - path: packages/service/core/dataset/search/defaultRecall/index.ts
    symbols: [searchDatasetData]
  - path: packages/dal/db/container.ts
    symbols: [defineRepoToken, injectRepo]
---
## 一句话职责

FastGPT 是把知识库、可视化工作流与 Agent 装配成可编排、可计费、可停止的 AI 应用的平台；本组 10 篇机制页聚焦它的服务端运行时。

## 机制是什么

FastGPT 的价值不在单点算法，而在**把 LLM、知识库、工具装配成可编排、可回滚、可计费的服务端运行时**。源码集中在三个区：

- **`packages/service/core/`**（540 文件 / 10.03 万行）：workflow、ai、dataset、app、chat、plugin 六大业务域；
- **`packages/service/common/`**（224 文件 / 3.31 万行）：vectorDB、s3、file、mongo、system 等基础设施；
- **`packages/dal/db/`**（98 文件 / 1.23 万行）：Mongo/OceanBase 双引擎仓储与索引同步。

**第一个独有面是「有环 DAG 工作流队列」。** `WorkflowQueue` 用回调驱动、并发闸与 Tarjan SCC + DFS 边分类处理用户画出的循环；`dispatchWorkFlow` 用 `AsyncLocalStorage` 承载分层上下文，子工作流深度 >20 直接熔断。

**第二个独有面是「多后端向量库 + 多路融合检索」。** `searchDatasetData` 把文本向量、全文、图片 caption、图片向量分路召回后加权融合，rerank 只作用于文本侧；`vectorDB/controller` 在 pg/mongo/milvus/oceanbase/opengauss/seekdb 六后端间切换，并用 Redis 租约做跨实例召回限流。

**第三个独有面是「Agent Loop 与 DAL 双引擎」。** `runAgentLoopApplication` 做工具事件的可见性策略与内部目录过滤；`packages/dal` 用 `defineRepoToken`/`injectRepo` 的惰性 Proxy 在 Mongo 与 OceanBase 之间解析领域仓储。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 工作流编排（2）、B 模型与推理（2）、C 知识与检索（2）、D 会话与智能体（2）、E 平台基础（2）**。

**A 组讲「编排内核」。** `a01` 讲 `dispatchWorkFlow` 的入口职责（审核、文件限额、变量、SSE 闸门）与 `runWorkflow` 的分层预算，`AsyncLocalStorage` 的 `getChildContext` 复制运行控制；`a02` 讲 `WorkflowQueue` 的回调队列与 `checkNodeCanRun` 的预算扣减，以及 `findSCCs`/`classifyEdgesByDFS` 双算法识别环。

**B 组讲「模型接入」。** `b01` 讲 `createLLMResponse` 把流式/非流式、toolChoice/prompt tool 归一化，`createStreamResponse` 的三分支与 EOF 竞态兜底；`b02` 讲 `formatDbModelToRuntimeModel` 的 fallback 策略与 `preloadModelProviders` 的 global 缓存。

**C 组讲「知识检索」。** `c01` 讲 `defaultSearchDatasetData` 的 query 扩展与 `searchDatasetData` 五步链路（caption 兜底、权重融合、文本专属 rerank、延迟 URL 注入）；`c02` 讲 `getVectorObj` 六后端工厂、`recallFromVectorStore` 租约限流与 `getVectors` 截断纪律。

**D 组讲「会话与智能体」。** `d01` 讲 `getChatItems` 的压缩点恢复与内部字段脱敏、`getChatMessages` 的预留 token 裁剪、`dispatchChatCompletion` 的最终上下文审核；`d02` 讲 `runAgentLoopApplication` 的内部工具事件过滤、`runAgentLoopCore` 的响应标准化与 `rewriteRuntimeWorkFlow` 的执行时 MCP 展开。

**E 组讲「平台底座」。** `e01` 讲 `defineRepoToken`/`injectRepo` 的双引擎惰性解析、`defineMongoCollection` 的声明期约束与 `syncMongoCollectionIndexes` 的只增补建；`e02` 讲 `createResourcePermissions` 的父级快照继承与 `syncResourceTreePermissions` 的边界停止传播。

**盘点范围**：整仓 4296 个 ts/tsx/js 文件、72.3 万行；聚焦 `packages/service/core/`（10.03 万行）、`packages/service/common/`（3.31 万行）与 `packages/dal/`（1.95 万行，其中 db 1.23 万）。测试目录与纯前端 UI 不建页。源码锚点 `FastGPT@b19d7d6`；tarball 回退后的实际 HEAD 为 `baaa28aeb`。

## 关键取舍

**FastGPT 最重要的取舍是「编排层与执行层分离」。** 入口处理协议、鉴权、计费与审核，执行器只负责一层 DAG，副作用在收尾处统一关闭。

**第二个取舍是「能力用运行时补齐，状态用持久化保存」。** 模型文档存 DB，provider 元数据存 global 缓存；思考等级在运行期追加而不落库。

**第三个取舍是「检索多路并行，精排领域受限」。** 图片先转 caption 兜底，rerank 只作用于文本，避免跨模态误伤。

**第四个取舍是「存储抽象渐进迁移」。** DAL 用双引擎 token 与惰性 Proxy，按仓储粒度从 Mongo 迁向 OceanBase，未实现者 fail-closed。

**与主核（多模态数据库内核）的关系**：两者在「分层上下文可观测、索引状态可查询、配置来源可追溯、访问控制存储层强制、执行路径可解释」五个问题上同构，但成熟度差距明显。**PG 有 `pg_stat_activity.wait_event_type`、`pg_settings.source`、`EXPLAIN ANALYZE`、`pg_locks`、MVCC 与 RLS，FastGPT 大多只在应用层维护内存状态**——**「运行态、配置态、权限态要持续可查」是主核值得坚持的方向**。

**与 AI 工程的关系**：**十篇机制页对 agent 系统直接可用**。其一，编排与执行分离；其二，每层独立预算；其三，统一取消信号；其四，多路召回与能力降级；其五，内部工具只露状态；其六，可见性不等于访问控制；其七，usage 单点结算；其八，变更不破坏存量；其九，漂移显式化；其十，观测覆盖失败路径。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/workflow/dispatch/index.ts` | `dispatchWorkFlow` / `runWorkflow` | 入口编排与分层执行 |
| `packages/service/core/workflow/dispatch/queue.ts` | `WorkflowQueue` | 有环 DAG 队列 |
| `packages/service/core/ai/llm/request/createLLMResponse.ts` | `createLLMResponse` | LLM 统一请求 |
| `packages/service/core/ai/model/runtime.ts` | `formatDbModelToRuntimeModel` | 模型运行时转换 |
| `packages/service/core/dataset/search/defaultRecall/index.ts` | `searchDatasetData` | 多路召回与融合 |
| `packages/service/common/vectorDB/controller.ts` | `recallFromVectorStore` | 多后端向量召回与限流 |
| `packages/service/core/chat/controller.ts` | `getChatItems` | 会话历史与恢复 |
| `packages/service/core/ai/llm/agentLoop/application/run.ts` | `runAgentLoopApplication` | Agent 循环与可见性 |
| `packages/dal/db/container.ts` | `defineRepoToken` / `injectRepo` | 双引擎仓储注入 |
| `packages/service/support/permission/resourcePermissionService.ts` | `syncResourceTreePermissions` | ACL 树形传播 |

## 参考

- [FastGPT 源码仓库](https://github.com/labring/FastGPT)
- [FastGPT 官方文档](https://doc.fastgpt.cn/)
- [PostgreSQL 文档](https://www.postgresql.org/docs/current/)
- [Model Context Protocol 规范](https://modelcontextprotocol.io/introduction)

## 与主核 / AI 的关系

FastGPT 与多模态数据库内核在五个核心问题上给出同构但不完全成熟的答案。

**其一，分层上下文可观测。** `AsyncLocalStorage` 承载的运行控制出了作用域不可查；PG 用 `pg_stat_activity.wait_event_type` 暴露当前等待事件。

**其二，配置来源可追溯。** global provider 缓存没有版本与来源标记；PG 用 `pg_settings.source` / `pg_settings.context` 回答「值从哪来、在哪一层生效」。

**其三，索引状态可查询。** DAL 需要主动调用 `inspectMongoIndexes`；PG 把 `pg_index.indisvalid` / `indisready` 放进系统目录持续可查。

**其四，访问控制存储层强制。** FastGPT ACL 在应用层计算；PG 用 `ROW LEVEL SECURITY` + `GRANT` 在最靠近数据处拦截。

**其五，执行路径可解释。** 召回融合快照受环境变量开关控制；PG 用 `EXPLAIN ANALYZE` 暴露每个算子的行数与耗时。

而有一处成熟度差距值得警惕：**PG 把运行态、配置态、权限态都放进系统视图，不需要主动探测；FastGPT 的大量状态只存在于内存作用域或需要主动调用报告函数**。**「状态持续可查」是数据库内核相对应用框架的核心优势。**

对 AI 工程，十篇机制页给出十条直接可用的启示。其一，编排与执行分离。其二，每层独立预算。其三，统一取消信号。其四，多路召回与能力降级。其五，内部工具只露状态。其六，可见性不等于访问控制。其七，usage 单点结算。其八，变更不破坏存量。其九，漂移显式化。其十，观测覆盖失败路径。
