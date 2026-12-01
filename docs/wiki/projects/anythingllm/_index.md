---
project: anythingllm
page_type: overview
display_name: AnythingLLM
repo: https://github.com/Mintplex-Labs/anything-llm
license: MIT
language: JavaScript
stars: 68500
stars_as_of: 2026-11-22
refs:
  - path: server/utils/TextSplitter/index.js
    symbols: [TextSplitter, RecursiveSplitter]
  - path: server/utils/vectorDbProviders/base.js
    symbols: [VectorDatabase]
  - path: server/utils/chats/stream.js
    symbols: [streamChatWithWorkspace]
  - path: server/utils/router/index.js
    symbols: [ModelRouterService]
  - path: server/utils/agents/index.js
    symbols: [AgentHandler]
  - path: server/utils/MCP/index.js
    symbols: [MCPCompatibilityLayer]
---
## 一句话职责

开源可自托管的私有知识聊天应用：把文档摄取、向量检索、模型路由、Agent 工具与多用户工作区装成一套 Node.js 服务端。

## 机制是什么

**AnythingLLM 的服务端是「Express + Prisma + 可插拔向量库 Provider」的 Node.js 架构。** 它把一条用户消息的处理拆成几个可以独立替换的层：

- **`server/utils/TextSplitter/` 与 `DocumentManager/`**：摄取侧，负责切块与固定文档预置；
- **`server/utils/vectorDbProviders/`**：存储侧，一个抽象基类 + 十余家向量库实现；
- **`server/utils/chats/` 与 `router/`**：编排侧，流式聊天主流程与粘性模型路由；
- **`server/utils/agents/` 与 `MCP/`**：智能体侧，Agent 调用处理器与 MCP 工具兼容层；
- **`server/utils/BackgroundWorkers/` 与 `models/`**：运行时侧，后台定时任务与多用户鉴权。

**有三个独有机制面值得注意。** 其一，**`TextSplitter` 把元数据头注入每个切块**——检索文本紧凑、生成上下文带出处，是「索引键 vs 用户可见内容」的分离。其二，**`ModelRouterService` 的双层缓存 + 粘性路由**——LLM 分类结果缓存在整个粘性窗口，no-match 只缓存 30 秒，让同话题保持同模型。其三，**`MCPCompatibilityLayer` 把外部 MCP server 的工具转换成 agent 可调用的函数**——并明确承认「MCP is basically arbitrary code execution」。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 文档摄取与切分（2 篇）**、**B 向量存储与检索（2 篇）**、**C 聊天与模型编排（2 篇）**、**D 智能体与工具（2 篇）**、**E 运行时与多用户（2 篇）**。

**A 组讲「文档进入」。** 切块器那一篇讲 **`determineMaxChunkSize` 夹逼嵌入模型上限**、`PLUCK_MAP` 只认 `link://`/`youtube://` 前缀的 `chunkSource`、`<document_metadata>` 头在切分后附加。固定文档那一篇讲 **`pinnedDocs()` 的三道防线**（路径 containment、字段完整、token 预算），*空 catch 吞掉单文件错误*，*先判后加的严格小于预算语义*。

**B 组讲「向量存储」。** 接口那一篇讲 **`VectorDatabase` 抽象基类**用抛错方法定义契约，*高低层检索分离*、*统一默认阈值 0.25/topN 4*。PGVector 那一篇讲 **表结构最小列集校验**、**JSONB 控制字符清洗**、*cosine distance 归零*、*BEGIN/COMMIT/ROLLBACK 批量写入*。

**C 组讲「聊天编排」。** 流式聊天那一篇讲 **`streamChatWithWorkspace` 的五段短路**（指令/agent/检索/回填/生成），*query 模式无证据不回答*、*上下文进但来源不进*、*两阶段落库*。路由那一篇讲 **`getStickyRoute` 命中刷新 TTL**、*no-match 30 秒短 TTL*、*版本号 stale 检查*、*消息数真实计数 +1*。

**D 组讲「智能体与工具」。** Agent 那一篇讲 **`isAgentInvocation` 的显式 @agent 与自动模式双路径**、*近 30 种 provider 的 checkSetup*、*四类插件前缀命名空间*。MCP 那一篇讲 **`listAllMCPTools` 分页完整加载**、`-32601` 视为可达、*工具错误作为观察返回模型*、*权限边界缺失*。

**E 组讲「运行时与身份」。** 后台任务那一篇讲 **调度与执行解耦**、*PQueue 全局并发*、*数据库单飞去重*、*版本号失效在途 worker*。鉴权那一篇讲 **模型层脱敏与白名单**、*bcrypt + 密码复杂度*、*删用户保留聊天但 include=false*、*API Key 无细粒度 scope*。

**盘点范围**：全仓 1301 个 JS/TS 文件、约 30.5 万行（*frontend 644 文件/15.14 万行、server 577 文件/13.74 万行、collector 76 文件/1.56 万行*）。*本次只建 `server/` 前缀下的页；前端与 collector 不建页。*server 内 `utils/` 391 文件/8.97 万行、`endpoints/` 48 文件/1.45 万行、`models/` 35 文件/0.92 万行、`jobs/` 11 文件/0.19 万行。

## 关键取舍

**AnythingLLM 最重要的取舍是「编排集中、能力可插拔」。** 主流程 `streamChatWithWorkspace` 决定何时调用谁，而 provider、agent 工具、向量库都通过统一契约接入——**换实现不改主流程**。

**第二个取舍是「用缓存换成本」。** `ModelRouterService` 把 LLM 分类摊薄到整个粘性窗口，代价是话题切换后 30 秒内仍可能用旧模型——**成本与精度的折中**。

**第三个取舍是「显式意图优先」。** 固定文档无条件前置到上下文，用户 @agent 显式触发 agent，都是**把用户明确信号置于算法排序之上**。

**第四个取舍是「失败降级而非致命」。** MCP 工具加载失败只记日志、单个固定文件坏掉静默跳过、工具错误作为字符串返回模型——**可用性优先，但牺牲可观测性**。

**与主核（多模态数据库内核）的关系**：**两者在「抽象契约」「状态缓存与失效」「命名空间隔离」「单飞去重」「脱敏与授权」五个问题上同构，但成熟度差距明显**。**PG 有 `pg_settings.source` 的配置来源、`EXPLAIN ANALYZE` 的执行路径、`pg_locks`/`pg_stat_activity` 的运行态、`GRANT`/RLS 的细粒度权限，AnythingLLM 都缺**——**「状态、来源、执行路径、权限要能查询」是主核值得坚持的方向**。

**与 AI 工程的关系**：**十篇机制对 agent 系统直接有用**。其一，**「抽象基类统一工具接口」**；其二，**「无证据不回答硬短路」**；其三，**「上下文与引用分离」**；其四，**「双层缓存摊薄意图识别成本」**；其五，**「工具错误作为观察返回」**；其六，**「调度与执行解耦」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/TextSplitter/index.js` | `TextSplitter` | 元数据头切块器 |
| `server/utils/DocumentManager/index.js` | `DocumentManager` | 固定文档 token 预置 |
| `server/utils/vectorDbProviders/base.js` | `VectorDatabase` | 向量库统一契约 |
| `server/utils/vectorDbProviders/pgvector/index.js` | `PGVector` | PGVector 后端 |
| `server/utils/chats/stream.js` | `streamChatWithWorkspace` | 流式聊天主编排 |
| `server/utils/router/index.js` | `ModelRouterService` | 粘性模型路由 |
| `server/utils/agents/index.js` | `AgentHandler` | Agent 调用处理器 |
| `server/utils/MCP/index.js` | `MCPCompatibilityLayer` | MCP 工具兼容层 |
| `server/utils/BackgroundWorkers/index.js` | `BackgroundService` | 后台任务与定时执行 |
| `server/models/user.js` | `User` | 多用户与脱敏 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [AnythingLLM 官方文档](https://docs.anythingllm.com/)
- [RAG 综述（arXiv:2005.11401）](https://arxiv.org/abs/2005.11401)
- [PostgreSQL 监控文档](https://www.postgresql.org/docs/current/monitoring.html)

## 与主核 / AI 的关系

AnythingLLM 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，抽象契约。** `VectorDatabase` 用抛错方法定义 provider 必须实现的函数集，与 PG 的 `TableAmRoutine` 函数指针表同构——**「接口即函数集合」**。

**其二，状态缓存与失效。** `ModelRouterService` 的双层缓存与 `invalidateRouter`，与 PG 的 plan cache 与 cache invalidation 消息同构——**「昂贵决策可复用且可失效」**。

**其三，命名空间隔离。** `@@mcp_` / `@@flow_` 前缀把工具按来源分开，与 PG 的 schema / `search_path` 同构。

**其四，单飞去重。** `ScheduledJobRun.start()` 原子占位等价于 `pg_try_advisory_lock`——**「单飞要落在共享状态上」**。

**其五，脱敏与授权。** `User.filterFields` 对应 PG 的列权限与视图，但 API Key 无 scope、role 只有三档，粒度明显低于 PG 的 `GRANT`/RLS。

**但有一处成熟度差距值得主核与 agent 特别警惕：「状态、来源、执行路径、权限要能查询」。** PG 有 `pg_settings.source`、`EXPLAIN ANALYZE`、`pg_locks`、`pg_stat_activity.wait_event_type`，AnythingLLM 的缓存、路由决策、后台任务状态都只存在于进程内存或日志里——**「系统当前处于什么状态、为什么这样、跑了什么、谁能做」必须能回答**。

**对 AI 工程，十篇机制直接可用。** 其一，**「抽象基类统一工具接口」**：工具后端可插拔。其二，**「无证据不回答硬短路」**：query 模式要硬约束。其三，**「上下文与引用分离」**：模型证据与用户来源可不同。其四，**「双层缓存摊薄意图识别」**：同话题不重复分类。其五，**「工具错误作为观察返回」**：让模型自我修正。其六，**「调度与执行解耦」**：后台任务排队可控。
