---
project: fastgpt
feature: workflow-dispatch
title: 工作流调度与分层上下文
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/workflow/dispatch/index.ts
    symbols: [dispatchWorkFlow, runWorkflow]
  - path: packages/service/core/workflow/dispatch/context/index.ts
    symbols: [WorkflowContext, runWithContext, getWorkflowContext]
---
## 一句话职责

把一次应用运行包装成有独立预算、停止信号、变量/文件/记忆上下文的分层工作流调用，并统一收口入口副作用。

## 机制是什么

FastGPT 的工作流不是简单的「节点列表顺序执行」：入口 `dispatchWorkFlow` 与每层执行器 `runWorkflow` 分工明确。**入口只做编排与副作用收口**：签权、审核、文件限额、变量初始化、SSE 闸门与 usage 记录都在这一层；`runWorkflow` 只负责一层 DAG 的执行、深度记账与追踪。两者通过 `AsyncLocalStorage` 承载的 `WorkflowContext` 连接——节点函数不需要在参数里传递 `stopSignal`、`fileContext`、`variableContext`，直接 `getWorkflowContext()` 取当前作用域。

**这个设计的关键是「子工作流隔离」。** 注释写得很直白：「本层运行控制；派生 Context 时复制，不能与父层共享可变预算和深度」。子流程通过 `getChildContext()` 派生时，`runtimeControl` 用 `{ ...this.runtimeControl, ...overrides.runtimeControl }` 复制一份，而文件、记忆、资源等能力仍共享引用，由调用方决定是否克隆。这样「最大运行次数扣减」不会跨层串账，深度也能在进入子流程时递增、退出时恢复。

第二个关键是「入口协议与节点执行解耦」。`dispatchWorkFlow` 的注释明确：`req/res` 只用于 HTTP 协议校验和取消检测，「提前从参数中取出，避免通过 data 透传给 runWorkflow、子工作流或节点。节点只通过流式输出和停止检查接口访问这些能力」。同一个 `checkIsStopping` 既覆盖 v1 的 HTTP 断连追踪，也覆盖非 v1 的 Redis 停止控制器——MCP、定时触发等无 SSE 入口也能停止工作流。

## 怎么实现的

`dispatchWorkFlow` 第一步校验入口协议：`if (stream && res && !isWorkflowSseResponseInitialized(res))` 直接 reject「Workflow SSE response must be initialized before dispatchWorkFlow」，即 dispatch 不隐式管理响应协议。随后按 `apiVersion` 选择停止能力：v1 走 `createClientAbortTracker({ req, res })`，其余走 `createChatStopController({ ...chatSource, chatId })`，`stopSignal` 优先取前者。

入口守卫（注释称「锚点 1：信息接入平台（Entry Guard）」）用 `consumeEntryModerationChecked` 检查 query/变量是否已在上游审过，未审过则 `checkEntryModeration` 并附带 `nodeId`、`requestId`。之后是 `checkTeamAIPoints`、`prepareWorkflowFileContext`（带 `maxFileAmount`/`maxBytesPerFile`）、`getUserChatInfo` 或外部 provider 的 `timezone ?? 'Asia/Shanghai'`、`createChatUsageRecord` 复用 `lastInteractive.usageId`、`addPreviewUrlToChatItems` 刷新历史文件引用。历史预览 URL 失败时只跳过：`catch` 中仅允许 `UserError`，其余重抛。

变量层用 `WorkflowVariableState.create`，把 `getEntryPointRuntimeVariables` 产生的运行时变量与文件注册回调 `resolveInputFile` 一起注入。SSE 用 `gatedWorkflowStreamResponse` 包一层：`workflowStreamClosed` 一旦为真，后续事件全部丢弃，防止孤儿节点在收尾后继续写流。`createWorkflowEntryNodeResponseSink` 建立节点响应 Scope 后，`runWithContext` 注入完整 Context：`runtimeControl`（`mode`、`maxRunTimes: getWorkflowMaxRunTimes()`、`workflowDispatchDeep: 0`、`isToolCall: false`）、`checkIsStopping`、`stopSignal`、`variableContext`、`memoryContext: WorkflowMemoryContext.fromHistories(...)`、`nodeResponseSink`、`mcpClientMemory: {}`、`fileContext`、`resourceContext`、`sandboxContext`。收尾时 `variableState.close()` + `nodeResponseSink.close()`，并根据 `workflowRuntimeSummary.errorText/errorCount` 标记 profile 错误；`finally` 里遍历 `mcpClientMemory` 逐个 `closeConnection()`。

`runWorkflow` 用 `createPollingAbortSignal` 把 `checkIsStopping` 桥接为可监听信号，深度 `previous + 1`，`> 20` 直接返回空结果（runTimes 记为 1）；深度 1 视为根运行。它调用 `rewriteRuntimeWorkFlow` 与 `filterOrphanEdges`，重置非交互节点的 `isEntry`（排除 `userSelect`/`formInput`/`toolCall`），再用 Promise 包装 `new WorkflowQueue({ resolve, ..., stopSignal: bridgedSignal })`。追踪层记录 `fastgpt.workflow.mode/depth/is_root/app_version/is_tool_call/node_count/edge_count`，输出记忆区分 `memoryContext.isForked ? getDelta() : toRecord()`。

`WorkflowContext` 本身是 `new AsyncLocalStorage<ContextType>()`。`createWorkflowContext` 对 file/variable/memory/nodeResponse/runtimeControl 逐项做强校验，缺一项就抛错——「无文件也必须传入空文件 Context，禁止带缺失依赖启动节点」。`isWorkflowStopping`、`createWorkflowToolSchedulerScope`、`getWorkflowSandboxContext` 都从这个作用域读取。

## 关键取舍

**源码事实：** `packages/service/core/workflow/dispatch/index.ts`（602 行）定义 `dispatchWorkFlow`（第 103 行）与 `runWorkflow`（第 387 行）。前者注释明确 req/res「只用于入口的 HTTP 协议校验和取消检测……不传入 runtime 或节点执行上下文」；SSE 未初始化时 reject「Workflow SSE response must be initialized before dispatchWorkFlow」；`workflowStreamClosed` 闸门阻断孤儿节点写 SSE；`mcpClientMemory` 在 `finally` 中逐个 `closeConnection()`。`runWorkflow` 中 `if (currentWorkflowDispatchDeep > 20)` 返回空结果，`isRootRuntime = currentWorkflowDispatchDeep === 1`，并调用 `rewriteRuntimeWorkFlow` / `filterOrphanEdges`。`packages/service/core/workflow/dispatch/context/index.ts` 第 73 行 `WorkflowContext = new AsyncLocalStorage<ContextType>()`，第 91 行 `getChildContext` 用 `{ ...this.runtimeControl, ...overrides.runtimeControl }` 复制控制状态，第 106 行 `runWithContext` 激活作用域。

**架构推论：** 「入口负责副作用、层负责执行」让 SSE/MQ/定时触发共用一套调度核心，协议差异被挡在入口之外。

**架构推论：** `AsyncLocalStorage` 让节点签名保持业务化，但代价是「隐式依赖」——`getWorkflowContext()` 的强校验是必要的防御。

**架构推论：** 深度 20 熔断与运行时余额扣减是两层不同保护：前者防结构递归失控，后者防计算预算耗尽。

**架构推论：** 停止信号统一桥接为 `AbortSignal`，同一取消语义覆盖 HTTP 断连与显式停止，避免两套取消逻辑漂移。

而有一处主核明显更强：**上下文状态的可见性与持久性**。`WorkflowContext` 只存在于当前异步作用域，出了作用域无法查询「这次运行当时的预算、深度、停止原因」；PG 可以通过 `pg_stat_activity.wait_event_type` 看当前等待事件、`pg_settings.source` 看参数来源、`EXPLAIN ANALYZE` 看真实执行路径。**「运行态要可观测、可回放」是主核值得坚持的方向。**

对 agent 工程最直接的价值有五条。其一，**「编排层与执行层分离」**：agent 入口只做鉴权/计费/协议，执行器保持纯粹。其二，**「每层独立预算」**：子 agent 不共享父层余额。其三，**「停止信号广播」**：所有异步工具监听同一个 `AbortSignal`。其四，**「隐式上下文要强校验」**：`getWorkflowContext` 的缺口即抛错是可复制的模式。其五，**「收尾闸门」**：响应关闭后阻断迟到输出，防止孤儿事件污染用户流。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/workflow/dispatch/index.ts` | `dispatchWorkFlow` | 入口编排（602 行） |
| `packages/service/core/workflow/dispatch/index.ts` | `runWorkflow` | 每层 DAG 执行与深度记账 |
| `packages/service/core/workflow/dispatch/context/index.ts` | `WorkflowContext` | `AsyncLocalStorage` 作用域 |
| `packages/service/core/workflow/dispatch/context/index.ts` | `runWithContext` | 激活完整上下文 |
| `packages/service/core/workflow/dispatch/context/index.ts` | `getWorkflowContext` | 节点取作用域并强校验 |

## 参考

- [FastGPT 源码仓库](https://github.com/labring/FastGPT)
- [FastGPT 工作流调度源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/workflow/dispatch/index.ts)
- [Node.js AsyncLocalStorage 文档](https://nodejs.org/api/async_context.html)
- [PostgreSQL pg_stat_activity 文档](https://www.postgresql.org/docs/current/monitoring-stats.html)

## 与主核 / AI 的关系

FastGPT 的分层上下文与主核（多模态数据库内核）在「**运行态状态该放在哪里、谁能看到**」这个问题上形成对照——PG 把状态放进系统视图，FastGPT 放进异步作用域。

**「入口层与执行层分离」在主核里有精确对应：PG 的 `postgres.conf` 与 `pg_settings.source`。** 配置来源在系统视图里可查，而 `WorkflowContext` 的来源只能靠阅读调用链推断。

**「每层独立预算」在主核里有对应：PG 的 `statement_timeout` 按会话/语句生效。** 子事务不会继承父会话已消耗的 CPU 时间；FastGPT 用 `runtimeControl` 复制实现同样的隔离。

**「AsyncLocalStorage 隐式依赖」在主核里有对照：PG 的 `SET LOCAL` 与事务级 GUC。** 两者都是「在当前执行作用域内可见的配置」，但 PG 可以通过 `SHOW` 查询，FastGPT 的 Context 没有对外查询接口。

**「深度 20 熔断」在主核里有对照：PG 的 `max_stack_depth` 与递归 CTE 的 `SEARCH`/`CYCLE` 检测。** 都是对无界递归的结构性防护。

**「停止信号广播」在主核里有对照：PG 的 `pg_cancel_backend()` / `pg_terminate_backend()`。** 一个会话级取消信号会中断该 backend 内的所有执行。

**而有一处成熟度差距值得警惕：** PG 有 `pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`pg_locks` 三件套回答「现在卡在哪、为什么、谁在等」；FastGPT 的 `WorkflowContext` 只在作用域内可访问，运行结束后不可查询，也没有执行路径视图。**「可观测性」是 agent 系统相对数据库内核的普遍短板。**

对 agent 工程最直接的价值有五条。其一，**「编排层与执行层分离」**：入口处理协议、计费与鉴权，执行器保持纯粹。其二，**「每层独立预算」**：子 agent 不共享父层余额。其三，**「统一取消信号」**：所有异步工具监听同一个 `AbortSignal`。其四，**「隐式上下文强校验」**：缺少必需依赖就立刻抛错。其五，**「收尾闸门」**：响应关闭后阻断迟到输出，避免孤儿事件污染用户流。
