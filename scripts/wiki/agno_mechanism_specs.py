# -*- coding: utf-8 -*-
"""agno 机制清单（agno 3.3，多 agent 框架）。

盘点范围：`.cache/repos/agno`（codeload tarball，6697 文件），全部 py 文件 5659 个、
约 141.5 万行；核心包 `libs/agno/agno/` 下 1232 个 py 文件、约 56 万行
（tools/199、os/197、models/134、knowledge/104、db/99、agents/25、team/23、
agent/20、run/18、workflow/17、reasoning/14、memory/6、session/6）。
`cookbook/`（2504 个 py 文件）是示例，不建页。源码前缀为 `libs/agno/agno`。

agno 的定位是「agentic software 的编程语言」：把 Agent 主循环、Team 协作、Workflow
编排做成同构的 dataclass 组件，全部提供 sync/async 双接口，共享 BaseDb 持久化。

**独有机制面之一：主循环与多 agent 编排的三层同构。** `Agent._run` 的 16 步
（读 session → 依赖 → pre-hooks → tools → messages → 后台记忆/学习 → 推理 →
模型调用 → 结构化转换 → post-hooks → 持久化 → telemetry）在 Team 与 Workflow 里
各有一份对偶实现（`team/_run.py` 9377 行、`workflow/workflow.py` 10715 行）。

**独有机制面之二：工具系统把 Python callable 提升为协议。** `Function` 从入口函数
的签名/docstring/类型注解派生 JSON Schema，缓存派生结果、注入框架参数、支持
confirmation / user-input / HITL pause，`Toolkit` 负责注册与 instructions 去重。

**独有机制面之三：可观测性内建且永不失败。** `log_agent_telemetry` 用 try 包裹
整段（含 import），失败只写 debug 日志；`get_telemetry_data` 输出能力位图
（has_tools/has_memory/has_reasoning/has_knowledge/...）。

源码锚点：`agno@3.3`（`.cache/repos/agno`，codeload tarball）。
"""

GROUP_ORDER = [
    "A-核心执行",
    "B-模型与工具",
    "C-协作与状态",
    "D-知识与编排",
    "E-输出与可观测",
]

MECHANISM_SPECS = [
    # ============ A-核心执行 ============
    {
        "feature_group": "A-核心执行",
        "feature": "agent-loop",
        "title": "Agent 主循环与运行器",
        "page_file": "a01-agent-loop.md",
        "boundary": "负责编排单次 Agent 运行的十六个阶段；"
                    "不负责具体模型请求、不负责工具函数体。",
        "refs": [
            {"path": "libs/agno/agno/agent/_run.py",
             "symbols": ["_run", "run_dispatch", "_arun", "register_run", "checkpoint_run"]},
            {"path": "libs/agno/agno/run/base.py", "symbols": ["RunContext", "RunStatus"]},
        ],
    },
    {
        "feature_group": "A-核心执行",
        "feature": "reasoning",
        "title": "原生推理编排",
        "page_file": "a02-reasoning.md",
        "boundary": "负责识别原生推理模型并编排推理步骤；"
                    "不负责模型 API 调用、不负责主循环状态。",
        "refs": [
            {"path": "libs/agno/agno/reasoning/manager.py",
             "symbols": ["ReasoningManager", "ReasoningConfig", "ReasoningEvent", "ReasoningResult"]},
            {"path": "libs/agno/agno/agent/_response.py", "symbols": ["handle_reasoning"]},
        ],
    },

    # ============ B-模型与工具 ============
    {
        "feature_group": "B-模型与工具",
        "feature": "model-adapter",
        "title": "模型适配与重试层",
        "page_file": "b01-model-adapter.md",
        "boundary": "负责把各 provider 的响应归一为模型中立事件；"
                    "不负责 Agent 状态、不负责业务编排。",
        "refs": [
            {"path": "libs/agno/agno/models/base.py",
             "symbols": ["Model", "response", "_is_retryable_error", "_format_tools", "_invoke_with_retry"]},
            {"path": "libs/agno/agno/models/response.py", "symbols": ["ModelResponse", "ToolExecution"]},
        ],
    },
    {
        "feature_group": "B-模型与工具",
        "feature": "tools",
        "title": "工具注册与调用",
        "page_file": "b02-tools.md",
        "boundary": "负责把 Python callable 变成带 schema 的 Function 并执行；"
                    "不负责模型选择、不负责持久层。",
        "refs": [
            {"path": "libs/agno/agno/tools/toolkit.py", "symbols": ["Toolkit", "_emits_toolkit_instructions"]},
            {"path": "libs/agno/agno/tools/function.py",
             "symbols": ["Function", "FunctionCall", "ToolResult", "execute"]},
        ],
    },

    # ============ C-协作与状态 ============
    {
        "feature_group": "C-协作与状态",
        "feature": "team",
        "title": "Team 多 Agent 协作",
        "page_file": "c01-team.md",
        "boundary": "负责多成员调度模式与共享任务列表；"
                    "不负责单个 Agent 内部主循环、不负责模型 API。",
        "refs": [
            {"path": "libs/agno/agno/team/team.py", "symbols": ["Team", "respond_directly", "determine_input_for_members"]},
            {"path": "libs/agno/agno/team/mode.py", "symbols": ["TeamMode"]},
            {"path": "libs/agno/agno/team/task.py", "symbols": ["TaskList", "Task", "TaskStatus"]},
        ],
    },
    {
        "feature_group": "C-协作与状态",
        "feature": "session-memory",
        "title": "会话状态与记忆",
        "page_file": "c02-session-memory.md",
        "boundary": "负责会话快照与用户记忆的抽取/检索；"
                    "不负责消息生成、不负责向量索引。",
        "refs": [
            {"path": "libs/agno/agno/session/agent.py", "symbols": ["AgentSession", "upsert_run"]},
            {"path": "libs/agno/agno/memory/manager.py", "symbols": ["MemoryManager", "MemorySearchResponse"]},
        ],
    },

    # ============ D-知识与编排 ============
    {
        "feature_group": "D-知识与编排",
        "feature": "knowledge",
        "title": "知识检索接口",
        "page_file": "d01-knowledge.md",
        "boundary": "负责内容摄取、向量检索与重排的编排；"
                    "不负责向量索引实现、不负责响应生成。",
        "refs": [
            {"path": "libs/agno/agno/knowledge/knowledge.py", "symbols": ["Knowledge", "search", "asearch", "insert"]},
            {"path": "libs/agno/agno/vectordb/base.py", "symbols": ["VectorDb"]},
        ],
    },
    {
        "feature_group": "D-知识与编排",
        "feature": "workflow",
        "title": "工作流编排",
        "page_file": "d02-workflow.md",
        "boundary": "负责步骤链的执行、暂停与状态持久化；"
                    "不负责单步内部实现、不负责模型调用。",
        "refs": [
            {"path": "libs/agno/agno/workflow/workflow.py", "symbols": ["Workflow", "_execute"]},
            {"path": "libs/agno/agno/workflow/step.py", "symbols": ["Step", "execute"]},
        ],
    },

    # ============ E-输出与可观测 ============
    {
        "feature_group": "E-输出与可观测",
        "feature": "structured-output",
        "title": "结构化输出与响应模型",
        "page_file": "e01-structured-output.md",
        "boundary": "负责按模型能力选择结构化输出路径并解析响应；"
                    "不负责提示词构造、不负责业务校验。",
        "refs": [
            {"path": "libs/agno/agno/agent/_response.py",
             "symbols": ["get_response_format", "convert_response_to_structured_format",
                         "model_should_return_structured_output"]},
            {"path": "libs/agno/agno/models/response.py", "symbols": ["ModelResponse"]},
        ],
    },
    {
        "feature_group": "E-输出与可观测",
        "feature": "telemetry",
        "title": "遥测与能力画像",
        "page_file": "e02-telemetry.md",
        "boundary": "负责上报运行能力位图且不干扰运行；"
                    "不负责指标计算、不负责日志落盘。",
        "refs": [
            {"path": "libs/agno/agno/agent/_telemetry.py", "symbols": ["get_telemetry_data", "log_agent_telemetry"]},
            {"path": "libs/agno/agno/agent/_run.py", "symbols": ["log_agent_telemetry"]},
        ],
    },
]
