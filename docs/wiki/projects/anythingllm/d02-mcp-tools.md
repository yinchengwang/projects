---
project: anythingllm
feature: mcp-tools
title: MCP 工具兼容层
page_type: feature
schema_version: 1
refs:
  - path: server/utils/MCP/index.js
    symbols: [MCPCompatibilityLayer, convertServerToolsToPlugins, isMCPServerReachable, listAllMCPTools, JSONRPC_METHOD_NOT_FOUND, activeMCPServers]
  - path: server/utils/MCP/hypervisor/index.js
    symbols: [MCPHypervisor, mcpServerConfigs, bootMCPServers, StdioClientTransport, SSEClientTransport, StreamableHTTPClientTransport]
---
## 一句话职责

把外部 MCP server 的工具转成 agent 可直接调用的函数，并管理这些 server 的启动、探活与工具列表分页。

## 机制是什么

MCP（Model Context Protocol）是外部工具的标准协议。AnythingLLM 用两个类分层处理：

- `MCPHypervisor`（645 行）管理 server 生命周期：从 `storage/plugins/anythingllm_mcp_servers.json` 读配置、支持 stdio/SSE/StreamableHTTP 三种 transport、启动/停止/重载 server；
- `MCPCompatibilityLayer extends MCPHypervisor`（456 行）做兼容转换：`convertServerToolsToPlugins(name, aibitat)` 把 MCP server 的 tools/list 结果变成 AIbitat 插件。

`MCPHypervisor` 的 class 注释非常直白：「since MCP is basically arbitrary code execution」——明确承认这是任意代码执行，安全责任在用户。它是单例，`mcps` 字典保存运行中的 client，`mcpLoadingResults` 记录加载结果。

`MCPCompatibilityLayer` 的工具转换有三道纪律：
1. `listAllMCPTools` 处理分页，用 `seenCursors` 检测重复 cursor（防止无限循环），注释「Only expose the list once every page has loaded, so a later-page error cannot silently hide tools」；
2. `isMCPServerReachable` 把 JSON-RPC `-32601`（Method not found）视为「活着但不支持 ping」，仍认为可达；
3. `convertServerToolsToPlugins` 按 `getSuppressedTools(name)` 过滤被禁用的工具，并输出 suppressedCount 日志。

## 怎么实现的

`convertServerToolsToPlugins` 对每个 tool 构造一个插件对象。`setup(aibitat)` 里调用 `aibitat.function(...)`，关键字段有：`name` 为 `${name}-${tool.name}`、`isMCPTool: true`、`examples: []`、`parameters` 以 `$schema: ""` 打头并展开 `...tool.inputSchema`。`handler(args)` 里有四个动作：

- 每次调用都 `new MCPCompatibilityLayer()` 取当前实例，再 `mcpLayer.mcps[name]` 检查 server 是否仍在运行，否则抛「not currently running」；
- 用 `withMCPIdentity(identity, () => currentMcp.callTool({ name, arguments: args, ...(identity && { _meta: identity._meta }) }, undefined, { timeout: mcpLayer.getToolCallTimeout(name) }))` 调用，带身份转发与超时；
- 成功/失败都写 `aibitat.handlerProps.log` 与 `aibitat.introspect`（可观测性）；
- 失败时返回字符串「The tool X failed with error: Y」，不抛异常给模型。

`MCPHypervisor` 的 transport 分派：构造 config 时 `#parseServerType(server)` 判断是 `command`（stdio）还是 `url`（SSE/StreamableHTTP），分别用 `StdioClientTransport` / `SSEClientTransport` / `StreamableHTTPClientTransport`。`#setupConfigFile` 在文件不存在时创建 `{ mcpServers: {} }`，路径区分开发/生产环境。`activeMCPServers()` 先 `bootMCPServers()` 再返回 `@@mcp_${name}` 形式的插件标识符，供 `AgentHandler` 装配。

## 关键取舍

**源码事实：** `server/utils/MCP/index.js` 定义 `JSONRPC_METHOD_NOT_FOUND = -32601`，`isMCPServerReachable` 注释「A server that answers ping with JSON-RPC -32601 ('Method not found') is alive but does not implement ping - treat it as reachable」；`listAllMCPTools` 用 `seenCursors` 检测「repeated pagination cursor」；`convertServerToolsToPlugins` 构造 `aibitat.function` 时 `parameters: { $schema: 'http://json-schema.org/draft-07/schema#', ...tool.inputSchema }`，handler 里 `isMCPTool: true`；`MCPHypervisor` class 注释「since MCP is basically arbitrary code execution」与「@notice This class is a singleton」；transport 用 `StdioClientTransport` / `SSEClientTransport` / `StreamableHTTPClientTransport`。

**架构推论：** 「-32601 视为可达」是对协议实现差异的宽容处理——探活不能要求所有 server 实现可选方法。

**架构推论：** 「分页一次性加载完」保证工具列表完整，代价是启动/枚举时可能较慢且有重复 cursor 防护。

**架构推论：** 「每次调用重新取实例」让 server 重启后工具仍可用，但引入「server 中途挂掉」的运行时检查。

**架构推论：** 「失败返回字符串而非抛异常」把工具错误作为观察结果喂给模型，让 LLM 能自我修正。

**而有一处主核明显更强：「外部工具调用要有事务与权限边界」。** MCP 工具是任意代码执行，这里只靠 `getSuppressedTools` 白名单与超时；PG 对外部函数（`CREATE FUNCTION ... LANGUAGE C`）有 `SECURITY DEFINER`/`INVOKER` 与权限模型——**agent 的工具权限隔离明显弱于数据库的函数权限体系**。

对 agent 工程最直接的价值有五条。其一，**「工具探活宽容可选方法」**：agent 探测工具不要过严。其二，**「分页要完整加载」**：agent 的工具枚举不能漏。其三，**「每次调用重新解析实例」**：agent 工具要容忍后端重启。其四，**「错误作为观察返回」**：agent 工具错误喂给模型自我修正。其五，**「工具权限要隔离」**：agent 调用外部代码要有边界。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/MCP/index.js` | `MCPCompatibilityLayer` | MCP 工具转 agent 插件（456 行） |
| `server/utils/MCP/index.js` | `listAllMCPTools` / `isMCPServerReachable` | 分页枚举与宽容探活 |
| `server/utils/MCP/index.js` | `convertServerToolsToPlugins` | 工具到 aibitat.function 转换 |
| `server/utils/MCP/hypervisor/index.js` | `MCPHypervisor` | server 生命周期管理（645 行） |
| `server/utils/MCP/hypervisor/index.js` | `StdioClientTransport` / `SSEClientTransport` / `StreamableHTTPClientTransport` | 三种传输 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [MCP 兼容层源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/MCP/index.js)
- [MCP 协议规范](https://modelcontextprotocol.io/introduction)
- [PostgreSQL 函数安全属性文档](https://www.postgresql.org/docs/current/sql-createfunction.html)

## 与主核 / AI 的关系

`MCPCompatibilityLayer` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**外部代码作为可调用能力如何被安全地接入**」这个问题上同构，但权限模型差距明显。

**「工具转函数」对应 PG 的 `CREATE FUNCTION`。** `aibitat.function` 注册一个带 JSON Schema 参数的可调用单元，与 PG 注册函数声明参数类型同构。

**「命名空间前缀 `@@mcp_`」对应 PG 的 schema 隔离。** 不同 MCP server 的工具名前加 server 名，与 PG 用 schema 区分同名函数一致。

**「探活宽容 -32601」对应 PG 的连接探活。** PG 客户端连上后不需要服务端支持所有可选特性；这里把「不支持 ping」视为活着，是同一宽容原则。

**「分页完整加载」对应 PG 的游标全量读取。** `listAllMCPTools` 必须读完所有页才返回，类似 PG 游标要 fetch 到结束才保证结果完整。

**「权限边界弱」是差距。** PG 的 `SECURITY DEFINER`/`INVOKER`、`GRANT EXECUTE` 能精确控制谁能调用哪个函数；MCP 工具只有 suppressed 名单与超时，缺少按用户/角色的调用授权。

对 agent 工程的价值：其一，**「工具探活要宽容」**：不要求可选方法。其二，**「分页完整加载」**：枚举不漏工具。其三，**「重新解析实例」**：容忍后端重启。其四，**「错误作为观察」**：让模型自我修正。其五，**「工具权限隔离」**：外部代码调用要有边界。
