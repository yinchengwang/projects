---
project: fastgpt
feature: llm-request
title: LLM 统一请求与流式解析
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/ai/llm/request/createLLMResponse.ts
    symbols: [createLLMResponse]
  - path: packages/service/core/ai/llm/request/response/stream.ts
    symbols: [createStreamResponse]
---
## 一句话职责

把 FastGPT 内部 LLM 请求归一化成上游模型调用，统一流式/非流式、tool call/继续生成/审核/取消分支，返回结构化 `LLMResponse`。

## 机制是什么

`createLLMResponse` 的 docstring 直接列出它刻意屏蔽的三类差异：「1. stream 与非 stream 最终都会返回统一的 LLMResponse。2. toolChoice 与 prompt tool 最终都会归一成 OpenAI tool_calls 格式。3. finish_reason 缺失时会在这里补齐，避免上层节点拿到不完整状态。」换言之，上层 AI Chat 节点只面对一个函数和一个响应结构，不必关心上游是 SSE 还是 JSON。

**归一化分三段。** 第一段把消息里 FastGPT 扩展的文件结构展开：`loadRequestMessages({ messages, useVision: useVision && model.config.vision, ... })`——**模型不支持的模态直接短路**。若 `toolCallMode === 'prompt'` 且有 tools，`promptToolCallMessageRewrite` 给每条 assistant 消息加 `0:`/`1:` 前缀；非 prompt 模式用 `mergeAssistantFieldMessages` 合并字段。第二段 `llmCompletionsBodyFormat` 处理模型别名、默认配置、参数裁剪与字段映射。第三段是响应解析：流式走 `createStreamResponse`，非流式走 `createCompleteResponse`，最后 `normalizeCompletionFinishReason`、`reconcileFinalToolCalls`、`redactToolCalls` 统一状态。

第二个机制是「自带继续循环」。注释写「自带『继续』的循环：finish_reason=length 时追加已生成内容后继续请求」。循环条件是 `continuationCount < maxContinuations`，每轮先用 `isStopRequested` 检查用户中断，首轮未开始就被停止时返回 `buildUnstartedAbortedResponse()`（`finish_reason: 'close'`、token 为 0、不写请求详情），后续轮次则 `accumulator.appendResponse({ finish_reason: 'close' })` 保留已生成内容。

第三个机制是「流式审核缓冲」。`createStreamModerationBuffer` 对正文与 reasoning 各开一个缓冲区，`onApprovedText` 才真正回调 `onStreaming`/`onReasoning`，命中违规时 `response.controller?.abort()` 并设置 `blockedReason`。当审核启用时 `onToolCall`/`onToolParam` 被置为 `undefined`——**审核开启期间不让工具参数流出**，这是安全侧的保守取舍。

## 怎么实现的

`createLLMResponse` 先生成 `requestId`（`createLLMRequestId()`），从 `body` 解出 `messages/useVision/useAudio/useVideo/extractFiles/tools/toolCallMode`，并用 `usePromptToolCall = toolCallMode === 'prompt' && !!tools?.length` 决定消息改写策略。`accumulator = useLLMResponseAccumulator({ supportReason: model.config.reasoning })` 负责聚合 delta；`initialRequestMessages = normalizeRequestMessages(requestBody.messages)`，`currentMessages = [...initialRequestMessages]`。每轮请求调用 `createChatCompletion({ body: { ...requestBody, messages: currentMessages }, modelData, userKey, timeout, options: { signal, maxRetries } })`；捕获异常时若用户已中断走 `resolveLoopAborted()`，否则重抛。

流式分支先建 `streamModerationBuffer`，其 `onBlocked` 回调 `response.controller?.abort()`；reasoning 缓冲仅在启用审核且调用方提供 `onReasoning` 时创建。随后 `createStreamResponse({ response, requestMeta, body, isAborted, signal, onStreaming, onReasoning, onToolCall, onToolParam })`。`createStreamResponse` 的 docstring 列出三分支：「toolChoice：按身份聚合原生 tool_calls delta，同时保留过滤前的工具输出」「prompt tool：模型把工具协议输出在文本里，需要先控制可见流式输出，再在结束后解析 tool_calls」「普通文本：只转发 reasoning 与正文 delta」。

`createStreamResponse` 的核心是 `consumeStream(onPart)`：它包装上游迭代器 `readStream()`（把上游异常在用户自带 Key 时转成 `createUserKeyError`），监听 `signal` 的 abort 事件调用 `abortResponseController()`，每读到一个 chunk 前/后各检查一次 `isUserAborted()`，`finally` 里再做一次兜底判定——注释解释「若停止信号在最后一个 chunk 回调内转真且上游紧接着 EOF，循环不会再进入下一轮检查，必须在此兜底判定 close」。用户中断走 `markAborted()`：`aborted = true`、abort controller、`updateFinishReason('close')`，不视为错误。非用户中断的解析/回调异常经 `unwrapStreamError` 解包后 `updateError`，留待外层按系统异常处理。

请求详情持久化通过 `saveLLMRequestRecord`/`saveLLMResponseRecord`（别名 `persistLLMErrorRecord`/`persistLLMResponseRecord`）与 `hasSavedLLMRequestRecord` 防重复。`aiRequestMeta.usedUserOpenAIKey` 决定错误归类与响应中的计费标记。

## 关键取舍

**源码事实：** `packages/service/core/ai/llm/request/createLLMResponse.ts`（643 行）docstring 列出「刻意屏蔽」的三类差异；第 69 行 `usePromptToolCall = toolCallMode === 'prompt' && !!tools?.length`；第 141 行 `while (continuationCount < maxContinuations)` 实现继续生成；`buildUnstartedAbortedResponse()` 返回 `finish_reason: 'close'`；审核启用时 `onToolCall: isOutputModerationEnabled ? undefined : args.onToolCall`。`packages/service/core/ai/llm/request/response/stream.ts`（304 行）docstring 列出三分支；`consumeStream` 的 `finally` 注释明确「停止信号在最后一个 chunk 回调内转真且上游紧接着 EOF……必须在此兜底判定 close」。

**架构推论：** 「一个入口归一化所有响应形态」让上层节点无需分支处理，代价是这个函数自身承担了大量正交关注点（审核、计费、取消、继续）。

**架构推论：** 「审核期间禁工具回调」是安全优先的取舍——宁可牺牲工具流式体验，也不让未审核的工具参数外泄。

**架构推论：** 「中断不记请求详情」避免把未实际发生的调用计入账单与统计。

**架构推论：** `finally` 兜底停止检查说明流式取消存在 EOF 竞态，作者选择保守补判而非信任循环条件。

而有一处主核明显更强：**请求的审计与回放**。`saveLLMRequestRecord` 会落请求详情，但流式中断时不写；PG 的 `pg_stat_statements` 与 `EXPLAIN ANALYZE` 能持续记录执行统计与真实计划，且不受「请求是否完成」影响。**「观测不应依赖业务成功路径」是主核更强的纪律。**

对 agent 工程最直接的价值有五条。其一，**「统一响应结构」**：agent 的模型层对外只暴露一种结果类型。其二，**「取消即正常关闭」**：中断返回 `close` 而非抛错。其三，**「流式审核缓冲」**：先审后放，违规即 abort。其四，**「继续生成循环」**：`length` 截断自动续写。其五，**「EOF 竞态兜底」**：流末尾复查停止状态，避免孤儿输出。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/ai/llm/request/createLLMResponse.ts` | `createLLMResponse` | LLM 统一请求入口（643 行） |
| `packages/service/core/ai/llm/request/response/stream.ts` | `createStreamResponse` | 流式/tool call/prompt tool 三分支解析 |

## 参考

- [FastGPT LLM 请求源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/ai/llm/request/createLLMResponse.ts)
- [OpenAI Chat Completions 流式协议](https://platform.openai.com/docs/api-reference/chat/create)
- [PostgreSQL pg_stat_statements](https://www.postgresql.org/docs/current/pgstatstatements.html)
- [PostgreSQL EXPLAIN](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

FastGPT 的 LLM 请求归一化与主核（多模态数据库内核）在「**如何把多种执行形态收敛成一个稳定契约**」这个问题上同构——PG 的执行器把顺序扫描、索引扫描、并行扫描都收敛成同一个 `Executor` 接口。

**「stream/非 stream 统一 LLMResponse」在主核里有精确对应：PG 的 `Executor`。** 无论底层是 Seq Scan 还是 Index Scan，执行器返回统一的 tuple slot；FastGPT 把 SSE 与 JSON 都收敛成 `{ answerText, reasoningText, finish_reason, usage }`。

**「toolChoice 与 prompt tool 归一」在主核里有对应：PG 的 `SPI` 接口。** 不同 SQL 语句形态通过 SPI 得到一致的结果集抽象。

**「继续生成循环」在主核里有对照：PG 的 `cursor` 分批读取。** 结果超长时按批取，不一次性把全部内容塞给客户端。

**「审核期间禁工具回调」在主核里有对应：PG 的 `READ ONLY` 事务。** 在特定模式下禁止特定副作用，换取安全保证。

**「EOF 竞态兜底」在主核里有对照：PG 的 `CHECK_FOR_INTERRUPTS()`。** 长时间操作在多个点位检查取消信号，而不是只在循环入口检查。

而有一处成熟度差距值得警惕：**FastGPT 的 `saveLLMRequestRecord` 在首轮中断时不写记录，观测依赖成功路径；PG 的 `pg_stat_statements` 与 `EXPLAIN ANALYZE` 无论语句是否成功都累计统计**。**「可观测性要覆盖失败与取消」是主核值得坚持的方向。**

对 agent 工程最直接的价值有五条。其一，**「统一响应结构」**：模型层对外只暴露一种结果类型。其二，**「取消即正常关闭」**：中断返回 `close` 而非异常。其三，**「先审后放」**：流式输出经缓冲审核后再放行。其四，**「截断自动续写」**：`length` 结束自动继续。其五，**「边界竞态兜底」**：EOF 前复查停止状态，避免孤儿输出。
