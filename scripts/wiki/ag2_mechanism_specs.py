# -*- coding: utf-8 -*-
"""ag2 机制清单（阶段 2B 的 AI / Agent 项目，源码锚点 20a4e98）。

盘点范围：`.cache/repos/ag2` 浅克隆 1653 文件，其中 `ag2/` 包 504 个 py
文件、约 8.25 万行（`network/` 58 文件 1.34 万行、`config/` 63 文件 1.01
万行、`extensions/` 53 文件 0.92 万行、`tools/` 78 文件 0.77 万行、
`agent.py` 单文件 1775 行）。

重要事实：README 明确写着 AG2 v1.0 起顶层 `ag2` 包是「协议驱动框架」，
经典 AutoGen API（`ConversableAgent` / `GroupChat` / `UserProxyAgent` /
`register_function` / nested chat）已迁到独立仓 `ag2ai/ag2-classic`，本仓
`ag2/` 内没有任何这些符号。本清单按真实存在的机制盘点：事件流驱动的
`Agent` 循环与工具执行、结构化 HITL、Compact/Halt、模型客户端协议、
Hub/Envelope 网络路由、TransitionGraph 编排与 subagent 委派。

独有机制面：其一，**`Stream` 是 typed event pub/sub**，`ToolExecutor`
用条件订阅把「工具调用 → 结果事件」做成事件结算而不是直接回调；
其二，**HITL 是请求/回答协议**（`HumanInputRequest` / `ToolApprovalRequest`
+ `wrap_hitl`），不是简单 input()；其三，**网络层用 `Envelope` + WAL +
`ChannelAdapter.fold` 把多 agent 编排做成可重建的状态机**。

源码锚点：`ag2@20a4e983192b6c4df5ee6c619c173fbe8dba9118`（2026-12-01）。
"""

GROUP_ORDER = [
    "A-主循环与事件模型",
    "B-工具与代码执行",
    "C-人类介入与终止",
    "D-模型客户端抽象",
    "E-多智能体网络与委派",
]

MECHANISM_SPECS = [
    # ============ A 主循环与事件模型 ============
    {
        "feature_group": "A-主循环与事件模型",
        "feature": "agent-ask-run",
        "title": "Agent 的 ask/run 双入口与回合状态机",
        "page_file": "a01-agent-ask-run.md",
        "boundary": "负责 Agent 的异步主循环：ask 与 run 两种入口、_execute 逐回合推进、"
                    "_drive_scope 事件驱动流转、as_tool 的委派包装；"
                    "不负责事件总线实现（a02）、不负责工具注册（b01）。",
        "refs": [
            {"path": "ag2/agent.py",
             "symbols": ["Agent", "AgentRun", "ask", "run", "_execute", "_drive_scope", "as_tool"]},
        ],
    },
    {
        "feature_group": "A-主循环与事件模型",
        "feature": "event-stream",
        "title": "类型化事件流与条件订阅",
        "page_file": "a02-event-stream.md",
        "boundary": "负责 Stream 协议的发布/订阅、sub_scope 临时订阅、MemoryStream 事件保存、"
                    "BaseEvent 字段与序列化；不负责 Agent 回合推进（a01）、不负责工具结算（b02）。",
        "refs": [
            {"path": "ag2/stream.py",
             "symbols": ["MemoryStream", "Stream", "sub_scope", "subscribe", "send", "enqueue"]},
            {"path": "ag2/events/base.py",
             "symbols": ["BaseEvent", "Field", "to_dict", "from_dict"]},
        ],
    },

    # ============ B 工具与代码执行 ============
    {
        "feature_group": "B-工具与代码执行",
        "feature": "function-tool",
        "title": "函数工具注册与 schema 生成",
        "page_file": "b01-function-tool.md",
        "boundary": "负责把普通函数包装成 FunctionTool、用 fast_depends 反射生成 FunctionToolSchema、"
                    "with_middleware 逐工具挂中间件；不负责工具调用结算（b02）、不负责模型协议映射（d02）。",
        "refs": [
            {"path": "ag2/tools/final/function_tool.py",
             "symbols": ["FunctionTool", "FunctionToolSchema", "tool", "register", "schemas"]},
            {"path": "ag2/tools/tool.py", "symbols": ["Tool", "register"]},
        ],
    },
    {
        "feature_group": "B-工具与代码执行",
        "feature": "tool-execution",
        "title": "工具执行器与代码执行沙箱",
        "page_file": "b02-tool-execution.md",
        "boundary": "负责 ToolExecutor 并行执行工具调用、事件结算与 final 早停、LocalSandbox 代码执行；"
                    "不负责工具定义（b01）、不负责审批中间件（c01）。",
        "refs": [
            {"path": "ag2/tools/executor.py",
             "symbols": ["ToolExecutor", "execute_tools", "ToolCallsEvent", "ToolResultEvent", "ClientToolCallEvent"]},
            {"path": "ag2/tools/sandbox/local.py",
             "symbols": ["LocalSandbox", "SandboxBase", "exec"]},
            {"path": "ag2/tools/builtin/code_execution.py",
             "symbols": ["CodeExecutionTool", "CodeExecutionToolSchema"]},
        ],
    },

    # ============ C 人类介入与终止 ============
    {
        "feature_group": "C-人类介入与终止",
        "feature": "human-in-the-loop",
        "title": "人类介入协议与工具审批",
        "page_file": "c01-human-in-the-loop.md",
        "boundary": "负责 HumanInputRequest / ToolApprovalRequest 的请求-回答协议、wrap_hitl 钩子包装、"
                    "ApprovalRequired 的 always 授权；不负责事件流（a02）、不负责工具执行器（b02）。",
        "refs": [
            {"path": "ag2/hitl.py",
             "symbols": ["wrap_hitl", "default_hitl_hook", "ElicitationPolicy", "HumanHook"]},
            {"path": "ag2/middleware/builtin/tools/approval.py",
             "symbols": ["ApprovalRequired", "approval_required", "BYPASS_KEY"]},
            {"path": "ag2/events/types.py",
             "symbols": ["HumanInputRequest", "ToolApprovalRequest", "HumanMessage", "ApprovalChoice"]},
        ],
    },
    {
        "feature_group": "C-人类介入与终止",
        "feature": "compaction-halt",
        "title": "历史压缩与 Halt 终止机制",
        "page_file": "c02-compaction-halt.md",
        "boundary": "负责 CompactTrigger 触发条件、TailWindowCompact / SummarizeCompact 两种压缩策略、"
                    "HaltEvent 中断传播；不负责事件流（a02）、不负责中间件拦截框架（a01 的 middleware）。",
        "refs": [
            {"path": "ag2/compact.py",
             "symbols": ["CompactTrigger", "TailWindowCompact", "SummarizeCompact", "CompactStrategy", "CompactionSummary"]},
            {"path": "ag2/middleware/halt.py", "symbols": ["HaltCheckMiddleware", "HaltEvent"]},
            {"path": "ag2/events/alert.py", "symbols": ["ObserverAlert", "Severity"]},
        ],
    },

    # ============ D 模型客户端抽象 ============
    {
        "feature_group": "D-模型客户端抽象",
        "feature": "model-client-protocol",
        "title": "ModelConfig 与 LLMClient 双协议",
        "page_file": "d01-model-client-protocol.md",
        "boundary": "负责模型配置与客户端的结构化协议（provider/model/create/copy/create_files_client），"
                    "以及多模态输入能力声明；不负责具体供应商实现（d02）、不负责提示词组装（a01）。",
        "refs": [
            {"path": "ag2/config/config.py",
             "symbols": ["ModelConfig", "ModelProvider", "create", "create_files_client"]},
            {"path": "ag2/config/client.py", "symbols": ["LLMClient"]},
        ],
    },
    {
        "feature_group": "D-模型客户端抽象",
        "feature": "openai-client",
        "title": "OpenAI 客户端与映射层",
        "page_file": "d02-openai-client.md",
        "boundary": "负责 OpenAIClient 的非流式/流式调用、mappers 的消息/工具/schema/usage 四向转换；"
                    "不负责协议定义（d01）、不负责工具 schema 的构造（b01）。",
        "refs": [
            {"path": "ag2/config/openai/openai_client.py",
             "symbols": ["OpenAIClient", "CreateOptions", "_process_stream"]},
            {"path": "ag2/config/openai/mappers.py",
             "symbols": ["convert_messages", "tool_to_api", "normalize_usage", "response_proto_to_schema"]},
        ],
    },

    # ============ E 多智能体网络与委派 ============
    {
        "feature_group": "E-多智能体网络与委派",
        "feature": "network-envelope",
        "title": "Envelope 消息封装与 Hub 总线",
        "page_file": "e01-network-envelope.md",
        "boundary": "负责 Envelope 的信封字段与可见性判定、Hub 的频道创建/消息投递/WAL 持久化/状态恢复；"
                    "不负责发言选择（e02）、不负责 agent 内循环（a01）。",
        "refs": [
            {"path": "ag2/network/envelope.py",
             "symbols": ["Envelope", "visible_to", "EV_PACKET", "Priority"]},
            {"path": "ag2/network/hub/core.py",
             "symbols": ["Hub", "post_envelope", "create_channel", "_dispatch", "read_wal"]},
        ],
    },
    {
        "feature_group": "E-多智能体网络与委派",
        "feature": "workflow-delegation",
        "title": "TransitionGraph 编排与子智能体委派",
        "page_file": "e02-workflow-delegation.md",
        "boundary": "负责 TransitionGraph 的发言选择规则、WorkflowAdapter.fold 的状态折叠、"
                    "run_task 的子智能体执行与事件上溯；不负责消息封装（e01）、不负责工具执行（b02）。",
        "refs": [
            {"path": "ag2/network/transitions.py",
             "symbols": ["TransitionGraph", "Transition", "RoundRobinTarget", "TerminateTarget", "ToolCalled", "TransitionRegistry"]},
            {"path": "ag2/network/adapters/workflow.py",
             "symbols": ["WorkflowAdapter", "fold", "WorkflowState"]},
            {"path": "ag2/tools/subagents/run_task.py",
             "symbols": ["run_task", "TaskResult", "Forwarder"]},
        ],
    },
]
