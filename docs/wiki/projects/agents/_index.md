---
project: agents
page_type: overview
display_name: agents
repo: https://github.com/microsoft/agents
license: MIT
language: TypeScript
stars: 1113
stars_as_of: 2026-11-23
refs:
  - path: agents/samples/python/production-reference/src/issue_capture.py
    symbols: [advance_issue_capture]
  - path: agents/samples/python/production-reference/src/storage.py
    symbols: [VersionedBlobStorage]
  - path: agents/samples/python/production-reference/src/config.py
    symbols: [AppConfig]
  - path: agents/samples/python/teams/agent-targeted-messages/src/reminders.py
    symbols: [ReminderCommand]
---

# agents

## 一句话职责

agents 的机制参考页：覆盖它在 6 个机制分组里的 29 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（29 篇 / 6 组）

### A swarm 两个原语与执行循环

- [Agent 原语与 instructions/functions 字段](a01-agent-instructions.md)
- [handoff 交接与 active_agent 切换](a02-handoff-active-agent.md)
- [Result 三合一返回值](a03-result.md)
- [client.run() 主循环与工具调用往返](a04-client-run.md)
- [max_turns 与 execute_tools 终止条件](a05-max-turns-execute-tools.md)

### B swarm 上下文与函数调用

- [context_variables 从 schema 隐藏到函数注入](a06-context-variables-schema.md)
- [instructions 可调用时的上下文注入](a07-instructions.md)
- [function_to_json 签名到工具 schema](a08-function-to-json-schema.md)
- [handle_tool_calls 函数映射与参数注入](a09-handle-tool-calls.md)
- [缺失工具与非法返回的恢复](a10-topic10.md)
- [模型调用参数拼装与 model_override](a11-model-override.md)

### C swarm 流式、续跑与演进

- [run_and_stream 的增量合并与尾响应](a12-run-and-stream.md)
- [Response 状态续跑与 REPL 多轮](a13-response-r-e-p-l.md)
- [弃用演进：Swarm 到 OpenAI Agents SDK](a14-swarm-open-a-i.md)

### D agents 容器、路由与消息

- [agent 容器：AgentApplication 与 TurnState](a15-agent-agent-application.md)
- [装饰器与谓词路由注册](a16-topic16.md)
- [TurnContext 消息发送与 activity 字段](a17-turn-context-activity.md)
- [streaming_response 分块与标记](a18-streaming-response.md)
- [invoke 反馈路由与回包](a19-invoke.md)

### E agents 状态、记忆与主动触达

- [MemoryStorage 与 version-3 状态契约](a20-memory-storage-version.md)
- [VersionedBlobStorage 乐观写入](a21-versioned-blob-storage.md)
- [issue_capture 阶段状态机与保存顺序](a22-issue-capture.md)
- [ReminderScheduler 定时、取消与主动续话](a23-reminder-scheduler.md)
- [targeted messages 与定向命令](a24-targeted-messages.md)

### F agents 工具、验证与配置护栏

- [外部工具框架接入](a25-topic25.md)
- [生产配置校验与身份选择](a26-topic26.md)
- [teams-sample-sync 的计划冻结与写权限护栏](b01-teams-sample.md)
- [遥测：追踪、指标与日志](b02-topic28.md)
- [配置 schema 预览与边界](b03-schema.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/microsoft/agents`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [agents 源码仓库](https://github.com/microsoft/agents)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。agents 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
