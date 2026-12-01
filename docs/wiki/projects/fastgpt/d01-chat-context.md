---
project: fastgpt
feature: chat-context
title: 会话历史与上下文裁剪
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/chat/controller.ts
    symbols: [getChatItems]
  - path: packages/service/core/workflow/dispatch/ai/chat/chatMessages.ts
    symbols: [getChatMessages]
  - path: packages/service/core/workflow/dispatch/ai/chat/dispatchChatCompletion.ts
    symbols: [dispatchChatCompletion]
---
## 一句话职责

从 Mongo 读取会话历史并按恢复/分页模式归一化，把内部字段脱敏后与系统提示、引用、文件一起裁剪成模型可消费的消息。

## 机制是什么

`getChatItems` 的 docstring 把职责写得很清楚：「在完整会话和删除状态范围内读取消息。完整轮次模式按方向选择锚点角色并补齐页首、页尾；恢复模式读取压缩点之后的完整历史，普通分页始终按消息 _id 排序。」它有三个特殊路径：

1. **恢复模式（Agent `offset === 0 && limit === 0`）**：读取最新压缩点 `contextCheckpoint` 之后的连续历史，并保留最新 plan（含 null）；没有压缩点时读完整会话。注释强调「不能用分页窗口替代已移除的 Ask 消息快照」。
2. **`completeRound` 分页**：按方向选择角色锚点（Human/AI），避免同轮 Human/AI 被不同页截断；`findAnchor` 支持 `allowUnpaired`，单侧消息删除后回退到仍可见的记录。
3. **普通分页**：按 `_id` 排序，`skip(offset).limit(limit)`。

**读取时归一化是安全边界。** `normalizePersistedAgentData` 用 `persistedUserChatSelectSchema = UserChatSelectSchema.optional().catch(undefined)` 容错读取历史（注释「仅持久化历史允许无效交互回复降级为未识别，新请求仍使用严格的 UserChatSelectSchema」）。对 AI 消息：`includeInternalContext` 为 false 时删 `inputContext`、把 `internalOnly` 工具的 `content/params/response` 清空并设 `hideDetails: true`、剥掉 `toolResponses` 的 content；无效的 `agentAsk`/`interactive`/`plan` 用 Zod safeParse 校验后丢弃，失败只记 warn。

`getChatMessages` 负责把历史变成 LLM 消息：系统提示由 `model.config.defaultSystemChatPrompt`、`systemPrompt`、`datasetCiteSystemPrompt` 三段用 `\n\n===---===---===\n\n` 拼接；再追加历史与当前 Human 消息；`rewriteChatMessagesWithFileContext` 解析文件引用，`parseFileContentFromUrls` 在 `fileContext` 中按去重 URL 集合解析；最后 `chats2GPTMessages({ reserveId: false })` 转换后 `filterGPTMessageByMaxContext({ maxContext: model.config.maxContext - maxTokens })`——注释明确「filter token. not response maxToken」，即为回答预留的空间不参与裁剪。

`dispatchChatCompletion` 是 AI Chat 节点调度器：先 `loadWorkflowModelResource` 按 teamId/modelId 取模型，按模型能力短路 vision/audio/video（`modelConstantsData.config.vision && aiChatVision`），`getHistories(history, histories)` 取最近 N 轮，`getDatasetCiteData` 生成引用系统提示，`getInputFiles` 解析文件。若 `!userChatInput && userFiles.length === 0` 直接返回「AI_input_is_empty」。随后 `checkModelContextModeration`（注释称「锚点 2」，对最终发给 AI 的本轮上下文统一拦截），命中则返回节点错误；否则 `createLLMResponse` 并用 `onStreaming`/`onReasoning` 写 SSE delta，记录 `firstTokenTime`。

## 怎么实现的

`getChatItems` 的查询条件是 `{ ...buildChatSourceQuery(chatSource), chatId, deleteTime: null }`（`includeDeleted` 时去掉 deleted 过滤）。恢复模式下并行查 checkpoint、plan、count：checkpoint 用 `$elemMatch: { contextCheckpoint: { $type: 'string' }, displayOnly: { $ne: true } }` 按 `_id: -1` 取最新；plan 用 `value: { $elemMatch: { plan: { $exists: true }, displayOnly: { $ne: true } } }`。tail 查询从 checkpoint 的 `_id` 开始 `$gte`，按 `_id: 1` 升序；若 plan 在 checkpoint 之前则 `unshift` 补回。

`defaultNodeResponsePreviewProjection` 定义了节点响应预览字段白名单（`data.id`/`parentId`/`moduleType`/`quoteList.*`/`toolRes.citeLinks`/`errorText` 等），`nodeResponseMode` 支持 `none`/`preview`/`full`，避免把完整节点响应塞进历史读取。

`normalizePersistedAgentData` 对旧记录采取「只移除无效信息、保留正文且不写回数据库」的策略；`logger.warn('Failed to parse persisted agent plan', { planId, issues })` 保留诊断信息但让页面可读。`findAnchor` 在 `completeRound` 模式下先按角色查，找不到且 `allowUnpaired` 时再按 dataId 查。

`dispatchChatCompletion` 的 `getChatMessages` 调用传入 `maxFileAmount: fileContext.limits.maxFileAmount`、`customPdfParse` 与 `stopSignal`；`filterMessages` 后先过审核，再构造 `createLLMResponse` 的 body（含 `response_format`、`retainDatasetCite`、`useVision` 等）。流式回调里 `if (isWorkflowStopping(workflowContext)) return`——停止后不再写流。`firstTokenTime ??= Date.now()` 记录含思考的首 token 时刻，用于延迟统计。

## 关键取舍

**源码事实：** `packages/service/core/chat/controller.ts`（616 行）docstring 区分「完整轮次模式」「恢复模式」「普通分页」；第 22 行 `persistedUserChatSelectSchema = UserChatSelectSchema.optional().catch(undefined)` 仅用于历史；第 126-148 行用 Zod safeParse 校验 `agentAsk`/`interactive`/`plan`，失败只 `logger.warn` 并丢弃；第 191 行恢复模式读取压缩点后连续历史。`packages/service/core/workflow/dispatch/ai/chat/chatMessages.ts`（107 行）第 105 行 `maxContext: model.config.maxContext - maxTokens`，注释「filter token. not response maxToken」。`dispatchChatCompletion.ts` 第 134 行注释「锚点 2：对最终发给 AI 的本轮上下文……统一拦截」。

**架构推论：** 「历史读取时容错、新请求严格」是兼容性策略：旧数据不能阻断整页历史，但新写入必须合规。

**架构推论：** 「恢复模式读压缩点之后」把长会话成本从 O(全部历史) 降到 O(窗口)，但依赖压缩点存在。

**架构推论：** 「内部工具字段脱敏」让同一份持久化历史同时服务内部恢复与外部展示。

**架构推论：** 「裁剪时预留回答 token」避免上下文刚好填满导致模型无空间生成。

而有一处主核明显更强：**历史版本与可见性控制**。FastGPT 的历史读取会就地修改返回对象但不写库，也没有 MVCC 式的「读到哪个一致性快照」概念；PG 用 MVCC 可见性规则与 `pg_locks` 保证并发读写一致性，TOAST 处理大字段延迟读取。**「大字段与历史版本要有一致读」是主核更强的能力。**

对 agent 工程最直接的价值有五条。其一，**「历史读取容错」**：旧数据不阻断读取，新数据严格校验。其二，**「恢复窗口」**：用压缩点限制长会话成本。其三，**「内部字段脱敏」**：同一份数据分内外两种视图。其四，**「预留回答预算」**：裁剪时给生成留空间。其五，**「最终上下文统一审核」**：在发给模型前做最后一道拦截。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/chat/controller.ts` | `getChatItems` | 历史分页/恢复读取与脱敏（616 行） |
| `packages/service/core/workflow/dispatch/ai/chat/chatMessages.ts` | `getChatMessages` | 消息组装与上下文裁剪（107 行） |
| `packages/service/core/workflow/dispatch/ai/chat/dispatchChatCompletion.ts` | `dispatchChatCompletion` | AI Chat 节点调度（292 行） |

## 参考

- [FastGPT 会话历史控制器](https://github.com/labring/FastGPT/blob/main/packages/service/core/chat/controller.ts)
- [FastGPT 聊天消息组装](https://github.com/labring/FastGPT/blob/main/packages/service/core/workflow/dispatch/ai/chat/chatMessages.ts)
- [PostgreSQL MVCC 可见性文档](https://www.postgresql.org/docs/current/mvcc.html)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

FastGPT 的会话上下文管理与主核（多模态数据库内核）在「**同一份历史如何服务不同消费者**」这个问题上同构——PG 的 MVCC 快照与 TOAST 就是答案。

**「内部字段脱敏」在主核里有精确对应：PG 的视图（VIEW）与列权限。** 同一张基表通过视图只暴露允许的列；FastGPT 在读取时把 `internalOnly` 工具字段清空，形成内外两种视图。

**「恢复模式读压缩点之后」在主核里有对照：PG 的增量检查点（checkpoint）与 WAL 重放。** 从最近检查点恢复，而不是从头扫描全部日志。

**「历史读取容错」在主核里有对应：PG 的 `pg_dump` 对损坏元数据的处理策略**——尽量保留可读内容，同时记录警告。

**「裁剪预留回答 token」在主核里有对照：PG 的 `work_mem` 与 `maintenance_work_mem` 分离。** 为不同用途预留独立预算，避免相互挤占。

**「最终上下文统一审核」在主核里有对照：PG 的约束检查时机。** 约束在写入前统一检查，而不是在每个中间步骤检查。

而有一处成熟度差距值得警惕：**FastGPT 的历史读取会就地修改返回对象，没有 MVCC 式的一致性快照；PG 的可见性规则保证并发读写下每个事务看到一致的视图**。**「历史多视图 + 一致读」是主核更强的能力。**

对 agent 工程最直接的价值有五条。其一，**「历史容错读」**：旧数据不阻断新功能。其二，**「压缩点恢复」**：长会话按窗口加载。其三，**「内外视图分离」**：内部状态不直接暴露给用户。其四，**「预留生成预算」**：裁剪时给回答留空间。其五，**「最后一道审核」**：统一在进入模型前拦截。
