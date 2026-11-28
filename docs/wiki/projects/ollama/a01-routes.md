---
project: ollama
feature: routes
title: HTTP 路由
page_type: feature
schema_version: 1
refs:
  - path: server/routes.go
    symbols: [GenerateHandler, ChatHandler, EmbeddingsHandler, runnerRef]
  - path: server/routes.go
    symbols: [Scheduler, modelCaches]
---
## 一句话职责

把 HTTP 请求接到推理能力上：原生接口与 OpenAI 兼容接口各一套路由，请求校验、模型解析、响应封装都在这一层。

## 机制是什么

**ollama 同时提供两套 API**：

- **原生 API**（`/api/generate`、`/api/chat`、`/api/embed`…）——**ollama 自己的协议，功能更全**；
- **OpenAI 兼容 API**（`/v1/chat/completions`、`/v1/completions`、`/v1/embeddings`、`/v1/models`…）——**为了让 OpenAI 客户端能直接用**。

**「两套协议并存」是 ollama 的产品决策**——**它不想让用户为了用 OpenAI 生态而放弃 ollama 的原生能力**。

**路由层要解决的核心问题是「同一个推理能力，两种协议形态」。**

**三种协议形态的差异**：

| | 原生 `/api/chat` | OpenAI `/v1/chat/completions` |
|---|---|---|
| 流式 | **JSON 行（NDJSON）** | **SSE** |
| 结束标记 | 显式 `done: true` | `finish_reason` |
| 工具调用 | 完整对象 | delta 增量 |
| usage | 单独字段 | 最后一帧 |

**「流式格式不同」是最麻烦的一点**——**NDJSON 与 SSE 的分帧方式完全不同**（**前者是「一行一个 JSON」，后者是「`data: ` 前缀 + 空行结束」）**。

## 怎么实现的

**`server/routes.go` 共 3727 行**，**路由表本身就很能说明 ollama 的产品面**：

```
/api/version  /api/status  /api/pull  /api/push  /api/tags  /api/show
/api/delete   /api/me      /api/balance  /api/usage  /api/signout
/api/create   /api/blobs/:digest  /api/copy
/api/experimental/web_search  /api/experimental/web_fetch
/api/experimental/model-recommendations
/api/ps  /api/generate  /api/chat  /api/embed  /api/embeddings

/v1/chat/completions  /v1/completions  /v1/embeddings  /v1/models
/v1/responses  /v1/responses/compact
/v1/audio/transcriptions  /v1/audio/translations  /v1/audio/speech
/v1/systemone
```

**几个值得注意的路由**：

- **`/api/blobs/:digest`**：**直接操作 blob**——**「层」是一等公民，可以单独推拉**（见 [c01](c01-images.md)）；
- **`/api/ps`**：**「正在运行的进程」**——**相当于 vllm / sglang 的 `/metrics` 里的运行态信息**；
- **`/api/experimental/web_search` 与 `web_fetch`**：**把 Web 搜索做成 API**——**这是 agent 能力的直接暴露**；
- **`/v1/responses`**：**OpenAI 的新 Responses API**（带状态的多轮工具调用接口）；
- **`/v1/responses/compact`**：**「压缩」一个会话**——**这正是 agent 场景的上下文压缩需求**；
- **`/v1/audio/*`**：**语音转写、翻译、合成**——**多模态的完整支持**；
- **`/v1/systemone`**：**一个特殊的内部接口**。

**三个核心 handler**：

- **`GenerateHandler`**：**`/api/generate`——单轮生成**；
- **`ChatHandler`**：**`/api/chat`——多轮对话**；
- **`EmbeddingsHandler`**：**`/api/embed` 与 `/api/embeddings`——向量化**。

**`ChatHandler` 同时出现在 `server/responses_compact.go` 与 `server/transcription.go`**——**说明 OpenAI 兼容层的 `/v1/chat/completions` 也复用了它**。**「一个 handler 服务多种协议」是减少重复的关键**。

**`runnerRef` 被路由层引用**——**它把「调度器的 runner 引用」带进了响应处理**：**流式响应要能感知「这个请求挂在哪个 runner 上」**，**以便在客户端断开时通知调度器**。

**`Scheduler` 与 `modelCaches` 也被路由层引用**——**前者是「把请求交给调度器」，后者是「查模型能力」**。

**`Server` 与 `chatExecutionMode` 是路由层的核心类型**——**`chatExecutionMode` 尤其有意思**：**它区分「chat 请求怎么执行」**（比如是走原生 chat 路径、还是走 completions 再转、还是走某个特定模型的最优路径）。

**这揭示了 ollama 的一个设计取向**：**「同一个 `/api/chat` 请求，不同模型可能有不同的最优执行路径」**——**所以「执行模式」是运行时决定的，而不是写死的**。

## 关键取舍

**源码事实：** `server/routes.go` 共 3727 行；核心 handler 含 `GenerateHandler` / `ChatHandler` / `EmbeddingsHandler`；类型含 `Server` / `chatExecutionMode`；引用 `Scheduler` / `modelCaches` / `runnerRef`；`ChatHandler` 亦出现在 `server/responses_compact.go` 与 `server/transcription.go`。

**源码事实：** 路由包含 `/api/generate` / `/api/chat` / `/api/embed` / `/api/embeddings` / `/api/ps` / `/api/blobs/:digest` / `/api/experimental/web_search` / `/api/experimental/web_fetch` / `/v1/chat/completions` / `/v1/completions` / `/v1/embeddings` / `/v1/models` / `/v1/responses` / `/v1/responses/compact` / `/v1/audio/transcriptions` / `/v1/audio/translations` / `/v1/audio/speech`。

**架构推论：** 「两套协议并存」是**「兼容性能带来生态，但不能牺牲原生能力」**的取舍。**PostgreSQL 支持多种客户端协议的同时保持 SQL 语义统一**，**ollama 支持 OpenAI 协议的同时保持原生接口的完整功能**——**两边都是「协议多样、语义统一」**。

**架构推论：** 「流式格式差异是最大的转换成本」揭示了**「协议转换的难点不在字段映射而在分帧」**。**NDJSON 与 SSE 的差异不是「加个前缀」，而是「怎么知道一段结束了」**。**这与主核的「协议层要把字节流转成查询树」是同一类问题**——**协议层的本质是「状态机」**。

**架构推论：** 「`chatExecutionMode` 运行时决定执行路径」是**「同一个外部接口可以有多种内部实现」**。**这与数据库的「同一个 SQL 可以走不同的计划」是同一形态**——**「外部接口稳定、内部实现按情况选」**。

**架构推论：** 「`/v1/responses/compact` 把上下文压缩做成 API」是**「agent 需求的直接产品化」**。**这不是「推理引擎的能力」，而是「平台意识到用户需要压缩上下文」**。**主核若面向 agent 场景，类似的「会话压缩」也该是产品能力而非用户自建**。

**架构推论：** 「`/api/blobs/:digest` 让层可单独操作」是**「内容寻址存储的 API 化」**。**这与 Docker 的 blob API 是同一设计**——**「层可以被推拉、可以被引用、可以被 GC」**。

对 agent 工程最直接的价值有五条。其一，**「协议多样、语义统一」**：agent 的 API 层可以同时暴露多种协议。其二，**「协议转换的难点在分帧」**：agent 的 SSE 与 NDJSON 转换要处理结束判定。其三，**「同一接口多种内部实现」**：agent 的请求路径可按模型与负载选择。其四，**「上下文压缩要做成产品能力」**：agent 的长会话压缩该有专门接口。其五，**「内容寻址对象可单独操作」**：agent 的技能包应能单独推拉。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/routes.go` | `GenerateHandler` | `/api/generate` 单轮生成 |
| `server/routes.go` | `ChatHandler` | `/api/chat` 多轮对话（原生与 OpenAI 兼容共用） |
| `server/routes.go` | `EmbeddingsHandler` | `/api/embed` 与 `/api/embeddings` 向量化 |
| `server/routes.go` | `Server` | 路由层持有的服务对象 |
| `server/routes.go` | `chatExecutionMode` | chat 请求的执行路径选择 |
| `server/routes.go` | `runnerRef` | 响应处理时感知 runner 归属 |
| `server/routes.go` | `modelCaches` | 查模型能力 |
| `server/routes.go` | `Scheduler` | 把请求交给调度器 |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：server/routes.go](https://github.com/ollama/ollama/blob/main/server/routes.go)
- [ollama 文档：API 参考](https://github.com/ollama/ollama/blob/main/docs/api.md)
- [OpenAI API 文档](https://platform.openai.com/docs/api-reference/chat)

## 与主核 / AI 的关系

ollama 的 HTTP 路由与主核（多模态数据库内核）的 **frontend/backend 协议层**在「**把外部协议翻译成内部可执行的东西**」这件事上完全同构——**而且两边的难度分布惊人地相似**。

**「两套协议并存」在主核里有精确对应：PostgreSQL 的三种客户端协议。** **PG 支持简单查询协议、扩展查询协议、以及二进制格式**——**每种都是「同一语义、不同编码」**。**ollama 的原生 API 与 OpenAI 兼容 API 也是同一形态**。**「协议多样、语义统一」是所有服务端的共同目标**。

**「流式格式差异是转换难点」在主核里有非常有意思的对照：PostgreSQL 的 `COPY FROM STDIN` 与扩展查询协议。** **扩展查询协议有 `Parse` / `Bind` / `Execute` / `Sync` 四个阶段**，**而简单查询协议是一来一回**——**「同一个操作、两种交互节奏」**。ollama 的 NDJSON 与 SSE 也是同一形态：**「流式响应的结束判定方式不同」**。

**「`chatExecutionMode` 运行时决定执行路径」对应数据库的「同一条 SQL 的多种计划」。** **PostgreSQL 的简单查询、prepared statement、custom plan、generic plan、并行计划——都是「同一语义、不同执行路径」**。**ollama 的「chat 请求怎么执行」是同一问题的推理版**。

**「协议层是状态机」在主核里有教科书级的对应：`postgres.c` 的协议状态机。** **PG 的 frontend 把字节流解析成消息，每种消息触发对应的后端动作**——**「消息 → 动作」正是 HTTP 路由做的事**。**ollama 的路由层与主核的协议层在职责上是对等的**。

**「`/v1/responses/compact` 把上下文压缩做成 API」在主核里有精确对应：`pg_rewind` 与时间旅行。** **PostgreSQL 的时间旅行（time travel）让用户能「回到某个时刻的状态」**——**这本质上是「历史状态的快照与恢复」**。ollama 的 `/v1/responses/compact` 是「压缩后的历史」——**「让用户能操纵会话历史」是 agent 平台的共同需求**。

**「`/api/blobs/:digest` 让层可单独操作」对应主核的「表空间文件可以被单独管理」。** **PostgreSQL 的 `pg_basebackup` 可以只备某个表空间、`pg_export_snapshot` 可以导出快照**——**「存储单元可以独立于逻辑对象被操作」**。

**而有一处主核明显更成熟：「协议层的错误语义要严格定义」。** **PostgreSQL 的协议错误有明确的错误码与状态机转移**（比如 `08P01` 协议 violation），**客户端能据此判断「连接还能不能用」**；**ollama 的错误更多是 HTTP 状态码 + JSON 消息**。**主核的协议错误分类更细，因为它要支持「连接复用」这一场景**——**「长连接上的协议错误要能区分『这次请求错了』与『连接废了』」**。

**「内容寻址对象可单独推拉」在主核里有对比：PostgreSQL 的逻辑复制。** **逻辑复制发布的是「变更流」而不是「对象」**——**内容寻址的模型分发与基于日志的数据库复制是两套不同的同步哲学**。

对 agent 工程最直接的价值有五条。其一，**「协议多样、语义统一」**：agent 的 API 层可以同时暴露多种协议。其二，**「协议转换的难点在分帧」**：agent 的 SSE 与 NDJSON 转换要处理结束判定。其三，**「同一接口多种内部实现」**：agent 的请求路径可按模型与负载选择。其四，**「上下文压缩要做成产品能力」**：agent 的长会话压缩该有专门接口。其五，**「协议错误要区分『请求错』与『连接废』」**：agent 的长连接客户端要能据此决定是否重连。
