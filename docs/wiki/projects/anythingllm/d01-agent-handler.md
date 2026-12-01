---
project: anythingllm
feature: agent-handler
title: Agent 调用处理器
page_type: feature
schema_version: 1
refs:
  - path: server/utils/agents/index.js
    symbols: [AgentHandler, isAgentInvocation, checkSetup, WorkspaceAgentInvocation, parseAgents, supportsNativeToolCalling, aibitat]
---
## 一句话职责

判定一条消息是否要走 agent，并装配好 provider、插件工具与历史上下文后交给 AIbitat 运行时执行。

## 机制是什么

`AgentHandler`（1049 行文件）是 AnythingLLM 的 agent 入口。它**不实现推理循环**，而是做三件准备工作：

1. **判定**：`isAgentInvocation({ message, workspace, chatMode })` 决定消息是否进 agent 分支——用户用 `@agent` 显式调用（`#isAgentCommandInvocation` 用 `WorkspaceAgentInvocation.parseAgents(message)`）时 true；或 `chatMode === "automatic"` 且 `Workspace.supportsNativeToolCalling(workspace)` 支持原生工具调用时 true；
2. **环境校验**：`checkSetup()` 是一个巨大的 switch，按 provider（openai/anthropic/ollama/groq/azure/… 近 30 种）检查对应的 API Key 或 base path 环境变量，缺失就抛错；
3. **装配**：`#attachPlugins` / `#attachPluginByName` 把工具挂到 `aibitat` 实例上，插件标识符有多种前缀语法：`parent#child`、`@@flow_<uuid>`、`@@mcp_<server>`、`@@<hubId>`、普通单阶段插件。

这四种前缀体现了 AnythingLLM 工具生态的分层：内置子插件、自定义 Flow、MCP 服务器工具、社区 Hub 导入插件。`#toggleAgentTool` 还支持会话中动态开关工具（由 websocket 插件调用）。

## 怎么实现的

`#isAgentCommandInvocation` 是私有静态方法，靠 `WorkspaceAgentInvocation.parseAgents(message)` 解析出 agent handle 数组——非空即视为显式调用。

`#chatHistory(limit = 10)` 查 `WorkspaceChats.where({ workspaceId, user_id, thread_id, api_session_id: null, include: true }, limit, { id: "desc" })` 后 `.reverse()` 还原时间顺序。它把每条日志转成 AIbitat 的 `from/to/content/state` 消息对；**空回答的 prompt 被跳过**，注释原话「some providers (ex: Bedrock) reject a blank assistant message」。

`checkSetup()` 的 switch 覆盖到 `zai`（检查 `ZAI_API_KEY`）、`deepseek`（`DEEPSEEK_API_KEY`）等，`bedrock` 是唯一「No validations since there are many possible authentication methods」的例外。

`#attachPluginByName(name, args)` 的前缀分派值得细看：
- `name.includes("#")` 拆分 parent/child，检查 `AgentPlugins[parent]`，`parseCallOptions(args, childPlugin?.startupConfig?.params, name)` 后 `this.aibitat.use(childPlugin.plugin(callOpts))`；
- `@@flow_` 走 `AgentFlows.loadFlowPlugin(uuid, this.aibitat)`，并把 agent 的 `functions` 数组里旧的占位符替换为真实工具名；
- `@@mcp_` 走 `new MCPCompatibilityLayer().convertServerToolsToPlugins(mcpPluginName, this.aibitat)`，把 MCP server 父插件替换为各子工具；
- `@@` 走 `ImportedPlugin.validateImportedPluginHandler(hubId)` + `loadPluginByHubId`；
- 普通名字直接查 `AgentPlugins[name]`。

每个分支在找不到目标时都只 `this.log(...)` 并 return，不抛错——**工具加载失败是降级而非致命**。`#toggleAgentTool` 的注释说明「Changes apply on the agent's next turn」，启用时 push 并去重（`new Set`），禁用时 `aibitat.removeFunction(name)`。

## 关键取舍

**源码事实：** `server/utils/agents/index.js` 定义 `class AgentHandler`；`isAgentInvocation` 的 docstring 原文「true when the user explicitly invokes an agent (via @agent prefix) or when the workspace is in automatic mode **and** the provider supports native tool calling」；`#chatHistory` 注释「A prompt that never got a response is left out of the agent history - some providers (ex: Bedrock) reject a blank assistant message」；`checkSetup` 的 bedrock 分支注释「No validations since there are many possible authentication methods」；`#attachPluginByName` 的四种前缀 `parent#child` / `@@flow_` / `@@mcp_` / `@@`；`#toggleAgentTool` 注释「Changes apply on the agent's next turn」与去重 `[...new Set(agent().functions)]`。

**架构推论：** 「前缀命名空间」把不同来源的工具统一进一个函数列表，`@@mcp_` 与 `@@flow_` 的占位符替换是「注册时展开」的典型手法。

**架构推论：** 「工具加载失败只记日志」保证一个坏插件不会拖垮整个 agent 会话，但用户可能不知道工具其实没挂上。

**架构推论：** 「空回答不入历史」是对 provider 兼容性的迁就——代理层要适配下游的怪癖。

**架构推论：** 「会话中开关工具」让 agent 能力可动态调整，但「下个 turn 生效」意味着状态更新是异步的。

**而有一处主核明显更强：「工具注册状态要可查询」。** 这里插件加载结果只有 console 日志，没有像 PG `pg_proc` / `pg_extension` 那样的系统表记录「当前装了哪些工具、版本、是否可用」——**agent 的工具清单不可查询、不可审计**。

对 agent 工程最直接的价值有五条。其一，**「显式调用与自动模式分离」**：agent 触发条件要清晰。其二，**「provider 环境前置校验」**：agent 启动前验凭证。其三，**「命名空间前缀隔离工具来源」**：agent 工具要可区分。其四，**「失败降级不致命」**：单个工具坏掉不拖垮会话。其五，**「工具注册可查询」**：agent 能力清单要可审计。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/agents/index.js` | `AgentHandler` | Agent 入口处理器（1049 行文件） |
| `server/utils/agents/index.js` | `isAgentInvocation` / `parseAgents` | 显式与自动 agent 判定 |
| `server/utils/agents/index.js` | `checkSetup` | 按 provider 校验凭证 |
| `server/utils/agents/index.js` | `supportsNativeToolCalling` | 自动模式能力判定 |
| `server/utils/agents/index.js` | `aibitat` / `WorkspaceAgentInvocation` | 运行时与调用记录 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [AgentHandler 源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/agents/index.js)
- [OpenAI Function Calling 文档](https://platform.openai.com/docs/guides/function-calling)
- [PostgreSQL pg_extension 文档](https://www.postgresql.org/docs/current/catalog-pg-extension.html)

## 与主核 / AI 的关系

`AgentHandler` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**外部能力如何注册、分派、并可查询**」这个问题上同构。

**「前缀命名空间」对应 PG 的 schema 与 `search_path`。** `@@mcp_` / `@@flow_` / `@@` 把不同来源的工具放进不同命名空间，与 PG 用 schema 隔离对象同构——**「同名对象要能区分来源」**。

**「工具注册时展开」对应 PG 的宏展开与 `CREATE EXTENSION`。** `@@mcp_` 占位符在 `#attachPluginByName` 里被替换成多个子工具，类似扩展安装时把对象注册进系统目录。

**「环境前置校验」对应 PG 的 `shared_preload_libraries` 启动检查。** provider 缺 key 就抛错，与 PG 启动时校验扩展可加载同构——**「依赖不满足就在启动期失败」**。

**「失败降级」对应 PG 的 lazy load 失败处理。** 单个插件坏掉只跳过，类似 PG 某个扩展加载失败不影响其他后端，但 PG 会记录到日志与视图。

**「工具状态不可查询」是差距。** PG 有 `pg_extension` / `pg_proc` 可查询已安装扩展与函数；这里插件是否挂上只有 console 日志。

对 agent 工程的价值：其一，**「触发条件清晰」**：显式与自动分离。其二，**「凭证前置校验」**：启动前验环境。其三，**「工具命名空间」**：来源可区分。其四，**「失败降级」**：单工具不拖垮会话。其五，**「工具清单可查询」**：能力可审计。
