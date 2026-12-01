---
project: anythingllm
feature: chat-stream
title: 工作区流式聊天编排
page_type: feature
schema_version: 1
refs:
  - path: server/utils/chats/stream.js
    symbols: [streamChatWithWorkspace, VALID_CHAT_MODE, resolveLLMConnector, grepCommand, grepAgents, fillSourceWindow, compressMessages, abortConnectorOnClientDisconnect, writeResponseChunk]
---
## 一句话职责

把一条用户消息串成「指令 → agent 分流 → 向量检索 → 来源回填 → 流式回答 → 落库」的完整流水线。

## 机制是什么

`streamChatWithWorkspace`（427 行文件里的主函数）是 AnythingLLM 服务端最核心的编排函数。它不实现任何单个能力，而是决定**何时调用谁、按什么顺序、失败时怎么短路**。

主流程有五个关键分支：

1. **路由与指令前置**：`usesModelRouter(workspace)` 为真时清空 `sessionReasoningEffort`（注释：路由工作区不显示推理控制），`grepCommand(message, user)` 展开 slash 命令，命中 `VALID_COMMANDS` 就直接执行并 `writeResponseChunk` 返回；
2. **agent 分流**：`grepAgents(...)` 检查是否走 agent，若返回 true 直接结束本流程——agent 有自己的循环；
3. **模型解析与中断绑定**：`resolveLLMConnector` 解析 provider（含路由元数据与预取上下文），出错就发 `type: "abort"`；随后 `abortConnectorOnClientDisconnect(response, LLMConnector)` 把客户端断连传给 provider；
4. **上下文装配**：固定文档（受 token 上限）、解析文件、相似度检索结果、`fillSourceWindow` 的历史回填依次进入 `contextTexts`；
5. **生成与落库**：`compressMessages` 压到 token 窗口内，按 `streamingEnabled()` 分支走流式或非流式，最后 `WorkspaceChats.upsert` 保存完整回答。

`VALID_CHAT_MODE = ["automatic", "chat", "query"]`。`query` 模式有严格的「无证据不回答」纪律：没有 namespace 或 embeddings 为 0 时直接返回 `queryRefusalResponse`；即使有向量但检索后 `contextTexts.length === 0`，也拒绝生成。

## 怎么实现的

函数开头生成 `uuid`，然后按顺序调用。值得细看的实现细节：

**上下文装配的注释**（232–238 行）解释了一个关键设计：`contextTexts` 拿到所有信息（含历史回填），但 `sources` 只放当前检索结果。原话是「reduces GitHub issues for 'LLM citing document that has no answer in it' while keep answers highly accurate」——**回填的上下文用于让 LLM 理解对话，但不出现在引用列表里**，避免用户看到「引用了不相关文档」。

**两阶段落库**：在调用 LLM **之前**先 `WorkspaceChats.new({ response: { text: "" } })` 保存 prompt，注释说明「so it stays in the thread even if the response fails or the user leaves」；成功后 `WorkspaceChats.upsert(chat.id, completedChat)` 补齐回答；若早期保存失败，回退到 `WorkspaceChats.new(completedChat)`。

**流式/非流式分支**：`LLMConnector.streamingEnabled() !== true` 时打印 `[STREAMING DISABLED]` 并用 `getChatCompletion` 一次返回；否则 `streamGetChatCompletion` + `LLMConnector.handleStream(response, stream, { uuid, sources })`。两条路径都用 `addChatCostToMetrics` 叠加成本指标（含路由元数据）。

**预取上下文复用**：`prefetchedContext ?? await recentChatHistory(...)`、`prefetchedPinnedDocs ?? new DocumentManager(...).pinnedDocs()`、`prefetchedParsedFiles ?? WorkspaceParsedFiles.getContextFiles(...)`——路由阶段已经取过的上下文在这里直接复用，避免重复 DB/文件访问。

## 关键取舍

**源码事实：** `server/utils/chats/stream.js`（427 行）的 `streamChatWithWorkspace` 参数含 `chatMode = "automatic"`、`sessionReasoningEffort = null`；`VALID_CHAT_MODE = ["automatic", "chat", "query"]`；`usesModelRouter(workspace)` 时 `sessionReasoningEffort = null`（注释「Routed workspaces show no reasoning controls」）；query 模式空上下文时返回 `workspace?.queryRefusalResponse ?? "There is no relevant information in this workspace to answer your query."`；`fillSourceWindow` 注释原文「reduces GitHub issues for 'LLM citing document that has no answer in it'」；early-save 注释「Save the prompt before calling the LLM so it stays in the thread even if the response fails」；`streamingEnabled() !== true` 时日志 `[STREAMING DISABLED]`。

**架构推论：** 「编排函数不实现能力」让 provider/agent/检索器各自独立演进，但主函数内部控制流复杂，新增分支容易出错。

**架构推论：** 「query 模式拒绝幻觉」把 RAG 的「无证据不回答」做成硬规则，比提示词约束可靠。

**架构推论：** 「上下文进、来源不进」是对用户信任的精细设计——准确性与可解释性之间主动做了取舍。

**架构推论：** 「两阶段落库」保证失败也留痕，代价是两次写库与一次 upsert。

**而有一处主核明显更强：「执行路径要可观测」。** 这里有一串 `writeResponseChunk` 事件（abort/route notification/promptChatId/finalizeResponseStream），但没有像 PG `EXPLAIN ANALYZE` 那样的计划与耗时分解；`metrics` 只记录 token 成本，不记录「检索耗时 vs 压缩耗时 vs 生成耗时」的分解。

对 agent 工程最直接的价值有五条。其一，**「编排与能力分离」**：agent 主循环只做调度。其二，**「无证据不回答要硬编码」**：agent 的 query 模式要有硬短路。其三，**「上下文与引用分离」**：agent 给模型的证据和用户看到的来源可以不同。其四，**「失败也留痕」**：agent 的请求要两阶段落库。其五，**「执行路径可观测」**：agent 的阶段耗时要可分解。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/chats/stream.js` | `streamChatWithWorkspace` | 聊天主编排函数（427 行文件） |
| `server/utils/chats/stream.js` | `grepCommand` / `VALID_CHAT_MODE` | 指令展开与聊天模式 |
| `server/utils/chats/stream.js` | `resolveLLMConnector` / `grepAgents` | 模型解析与 agent 分流 |
| `server/utils/chats/stream.js` | `fillSourceWindow` / `compressMessages` | 来源回填与窗口压缩 |
| `server/utils/chats/stream.js` | `abortConnectorOnClientDisconnect` / `writeResponseChunk` | 断连传播与流式响应 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [聊天编排源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/chats/stream.js)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)
- [RAG 幻觉与引用溯源综述](https://arxiv.org/abs/2312-05698)

## 与主核 / AI 的关系

`streamChatWithWorkspace` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**一条请求如何穿过多个阶段并保证语义正确**」这个问题上同构。

**「query 模式无证据不回答」对应 PG 的空结果集处理。** SQL 查询返回 0 行时，执行器不会凭空造数据；这里 `contextTexts.length === 0` 时直接返回拒绝语，是同一纪律在 LLM 生成上的体现。

**「上下文进、来源不进」对应 `EXPLAIN` 与 `EXPLAIN ANALYZE` 的区别。** 前者给计划细节（内部视角），后者给执行统计（用户视角）；这里 LLM 看到回填历史（内部），用户只看到当前来源（外部）。

**「两阶段落库」对应 WAL 的先写日志再改数据。** prompt 先落库保证失败也留痕，与 WAL 保证崩溃可恢复同构。

**「路由通知与中断事件」对应 `pg_stat_activity.wait_event_type`。** 客户端断连要传播到 provider，与 PG 记录会话等待事件一样，是**「系统在等什么」的可观测面**。

**「阶段耗时不可分解」是差距。** PG 有 `EXPLAIN (ANALYZE, BUFFERS)` 给出每个节点的 actual time 与 loops；这里只有 token 成本指标，没有检索/压缩/生成耗时分解。

对 agent 工程的价值：其一，**「编排与能力分离」**：主循环只调度。其二，**「无证据不回答硬短路」**：query 模式要硬约束。其三，**「上下文与引用分离」**：模型证据与用户来源可不同。其四，**「失败也留痕」**：两阶段落库。其五，**「阶段耗时可分解」**：像 `EXPLAIN ANALYZE` 一样看每步。
