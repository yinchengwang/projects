---
project: fastgpt
feature: agent-loop
title: Agent 循环与工具可见性
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/ai/llm/agentLoop/application/run.ts
    symbols: [runAgentLoopApplication]
  - path: packages/service/core/workflow/dispatch/ai/agentLoopCore/application/run.ts
    symbols: [runAgentLoopCore]
  - path: packages/service/core/workflow/dispatch/utils/index.ts
    symbols: [rewriteRuntimeWorkFlow, getInlineMcpToolSetRuntimeNodes]
---
## 一句话职责

运行模型-工具循环，按内部目录策略过滤工具事件与消息，并在工作流侧把 ToolSet/MCP 展开成可执行节点。

## 机制是什么

Agent 分两层：底层 `runAgentLoopApplication` 负责「循环语义 + 事件可见性」，workflow 侧 `runAgentLoopCore` 负责「把结果转成 workflow/chat 需要的稳定字段」。docstring 写得很清楚：「底层 `runAgentLoop` 只负责模型循环语义；core 在这一层统一补齐 workflow/chat 需要的稳定字段，并从标准事件维护可持久化的 assistantResponses」。

**可见性策略是 `runAgentLoopApplication` 最独特的部分。** 调用方可以配置 `systemTools.sandbox.internalReadDirectories`（只接受绝对路径，用 `posix.normalize` 去掉尾部 `/`）。当工具调用是 `sandbox_read_file` 且解析后的路径落在这些内部目录下时，它被视为「内部调用」：事件里只发 `tool_activity`（白名单工具名 + running/done 状态），不发参数、错误或 content；assistant/tool 消息中的对应调用成对移除。注释称「配置目录过滤的文件读取等待完整参数，其他工具完整透传」——因为工具调用先发 `tool_call` 事件、随后 `tool_params` 事件才带完整参数，必须缓冲到 `llm_request_end` 才能判断路径是否命中内部目录。

usage 处理也有纪律：docstring 说「loop 产生 usage 时仍只调用一次 `runtime.usagePush`。这里在转发账单回调的同时收集同一批 usage，并将其作为只读 result 返回，避免底层另行拼装汇总后遗漏工具/压缩用量，或由业务层为了补汇总再次触发计费」。

`runAgentLoopCore` 用 `createAgentLoopCoreAssistantEventCollector` 把标准事件转成可持久化的 `assistantResponses`：拦截 `recordEvent`（标记 `hasRecordedEvents`）与 `emitEvent`（记录 `firstTokenTime`、兼容直接发事件的适配器）。`status === 'paused'` 映射为 `interactive`。`compactAgentLoopCorePlanSnapshots` 压缩计划快照，`persistInputContext` 只记录本轮改写后的用户输入（注释「历史 messages 和 Ask 回答均不重复保存」）。

## 怎么实现的

`isInternalFileRead(call)` 用 `parseJsonArgs(call.function.arguments ?? '{}')` 取 `path`，再 `sandbox.client.resolveRuntimePath(params.path, { allowAbsolutePath: true, allowOutsideWorkspace: true })` 解析；注释解释「与 sandbox_read_file 工具保持一致，允许解析工作区外目录（如 `$HOME/.fastgpt`）以识别内部只读路径」。命中判断用 `filePath === directory || filePath.startsWith(`${directory}/`)`，避免同名前缀目录误匹配。结果按 `call.id` 缓存在 `internalToolCallIds`，`isInternalToolCall` 复用同一次决定。`emitEvent` 是事件路由器：`tool_call` 命中内部目录时先缓冲，未命中则发 `tool_activity(running)`；`tool_params` 内部调用直接丢弃；`llm_request_end` 过滤 `toolCalls` 并重写 `assistantMessage`；`tool_run_start/end` 内部调用只发状态。`filterMessages` 对 assistant/tool 消息做同样成对移除，返回副本避免污染 provider 原始上下文。

`rewriteRuntimeWorkFlow` 是工作流侧的「运行前改写」：docstring 列出四项——合并工具输入与最新 MCP/HTTP resource schema 并保留 `selectedType`；把 ToolSet 节点展开为具体 Tool 节点并改接边；为 MCP/HTTP Tool 节点补 jsonSchema 与描述供 tool call 生成参数；保留内联 MCP 聚合连接供 ToolCall 延迟展开。它**原地修改 nodes 和 edges**，注释直言。展开 ToolSet 时把入口边复制到每个工具节点（`pushEdges`）；对内联 MCP（`!pluginId && toolConfig.mcpToolSet`），先把指向不存在子节点的旧边还原为指向 ToolSet 的聚合边，然后 `continue` 不在启动期展开——「待 ToolCall 执行前再读取当前鉴权」。

`getInlineMcpToolSetRuntimeNodes` 按执行时鉴权发现工具：用 `MCPClient({ url, headers: getSecretValue({ storeSecret: mcpToolSet.headerSecret, resolveReference }) }).getTools()` 拉远程工具列表，`mergeToolSetChildDescriptions` 合并摘要，再为每个工具 `initToolSetChildNode(getMCPToolRuntimeNode(...))` 生成临时子节点。摘要只覆盖描述，完整定义仅用于本轮临时子节点。

## 关键取舍

**源码事实：** `packages/service/core/ai/llm/agentLoop/application/run.ts`（242 行）docstring「loop 产生 usage 时仍只调用一次 `runtime.usagePush`」；`isInternalFileRead` 用 `posix.normalize` + `startsWith(`${directory}/`)` 判断；`emitToolActivity` 只发 `{ type: 'tool_activity', callId, toolName, status }`；`filterMessages`「返回副本，保留 provider 的原始上下文」。`packages/service/core/workflow/dispatch/ai/agentLoopCore/application/run.ts`（127 行）docstring「底层只负责模型循环语义；core 补齐 workflow/chat 需要的稳定字段」；`status === 'paused'` → `'interactive'`。`packages/service/core/workflow/dispatch/utils/index.ts` 第 398 行注释「按执行时鉴权发现内联 MCP 工具」；第 435 行 docstring「该函数会原地修改 nodes 和 edges」。

**架构推论：** 「内部调用只暴露状态」把工具副作用与用户可见事件解耦，但需要复杂的事件缓冲与消息配对。

**架构推论：** 「执行时展开内联 MCP」让鉴权在真正调用时生效，避免启动阶段消费尚未产生的上游输出。

**架构推论：** 「usage 只推一次」把计费责任放在一个明确边界，防止重复扣费。

**架构推论：** 原地改写 nodes/edges 省去复制开销，但调用方必须接受输入被修改。

而有一处主核明显更强：**权限边界的执行期强制**。`internalReadDirectories` 是事件可见性策略，不阻止工具真正读取；PG 通过 `ROW LEVEL SECURITY` 与 `GRANT` 在存储层强制访问边界。**「可见性过滤不能替代访问控制」是主核更强的纪律。**

对 agent 工程最直接的价值有五条。其一，**「内部工具只露状态」**：敏感工具不暴露参数与结果。其二，**「执行时鉴权展开」**：MCP 工具在调用前按最新凭据发现。其三，**「usage 单点结算」**：避免重复计费。其四，**「事件到响应的标准化」**：core 层统一转换字段。其五，**「可见性与访问控制分离」**：展示层过滤不等于安全边界。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/ai/llm/agentLoop/application/run.ts` | `runAgentLoopApplication` | Agent 循环与事件可见性（242 行） |
| `packages/service/core/workflow/dispatch/ai/agentLoopCore/application/run.ts` | `runAgentLoopCore` | workflow 侧结果标准化（127 行） |
| `packages/service/core/workflow/dispatch/utils/index.ts` | `rewriteRuntimeWorkFlow` | 运行前 ToolSet/MCP 展开与边改写 |
| `packages/service/core/workflow/dispatch/utils/index.ts` | `getInlineMcpToolSetRuntimeNodes` | 执行时鉴权的 MCP 工具发现 |

## 参考

- [FastGPT Agent Loop 源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/ai/llm/agentLoop/application/run.ts)
- [FastGPT AgentLoopCore 源码](https://github.com/labring/FastGPT/blob/main/packages/service/core/workflow/dispatch/ai/agentLoopCore/application/run.ts)
- [Model Context Protocol 规范](https://modelcontextprotocol.io/introduction)
- [PostgreSQL 行级安全文档](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)

## 与主核 / AI 的关系

FastGPT 的 Agent 循环与主核（多模态数据库内核）在「**谁可以看到什么、什么时候生效**」这个问题上同构——PG 的视图、RLS 与权限检查时机就是答案。

**「内部工具只发 tool_activity」在主核里有精确对应：PG 的列级权限与视图。** 用户可以看到表的存在与自己的列，但敏感列不可见；FastGPT 用户看到工具名与状态，但看不到参数与结果。

**「执行时展开 MCP」在主核里有对应：PG 的 `search_path` 在运行期解析。** 对象在实际使用时按当前会话的配置解析，而不是在查询编译期固定。

**「usage 单点结算」在主核里有对照：PG 的 `EXPLAIN ANALYZE` 只在实际执行时统计一次。** 统计责任集中在执行器，避免多处累加。

**「事件缓冲等待完整参数」在主核里有对照：PG 的延迟约束检查（deferrable constraints）。** 判断条件需要完整信息时才做决定，先暂存事件。

**「paused → interactive」在主核里有对照：PG 的游标 `FETCH` 暂停点。** 执行状态可以被挂起并在后续恢复。

而有一处成熟度差距值得警惕：**FastGPT 的内部目录只是「显示过滤」，工具本身仍可读取；PG 的 `ROW LEVEL SECURITY` + `GRANT` 在存储层强制访问边界**。**「展示层过滤不能替代访问控制」是 agent 工具系统必须记住的纪律。**

对 agent 工程最直接的价值有五条。其一，**「内部工具只露状态」**：敏感工具不暴露参数与结果。其二，**「执行时鉴权展开」**：MCP 工具按最新凭据发现。其三，**「usage 单点结算」**：避免重复计费。其四，**「事件到响应的标准化」**：core 层统一字段。其五，**「可见性不等于安全」**：访问控制必须在执行层强制。
