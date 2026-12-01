# -*- coding: utf-8 -*-
"""vanna 机制清单。

盘点范围：codeload tarball（375 文件），其中 `src/vanna/` 283 个 Python 文件、约 3.60 万行；
全仓 301 个 Python 文件、约 4.31 万行。主要目录：
`core/`（agent/llm/tool/workflow/lifecycle/registry/component_manager 等 v2 骨架）、
`capabilities/`（agent_memory / sql_runner / file_system 能力接口）、
`tools/`（run_sql / visualize_data / agent_memory 等工具实现）、
`integrations/`（LLM、向量库、SQL 方言、图表、本地存储实现）、
`servers/`（FastAPI/Flask/CLI 服务层）、
`components/`（rich/simple UI 组件）、`legacy/`（v1 的 `VannaBase` RAG 体系）。

项目定位：vanna 是 Text-to-SQL RAG 框架。当前版本 2.0.2 同时存在两套机制：
**v2（`core/` + `agents/` + `capabilities/` + `tools/`）** 是面向 agent 的重构，
以 `Agent` 为中心，通过工具注册表调用 `SqlRunner` / `AgentMemory` / `VisualizeDataTool`；
**legacy（`legacy/base/base.py`）** 是经典的 `VannaBase` 抽象类，`ask`/`train` 编排
`get_similar_question_sql` / `get_related_ddl` / `get_related_documentation` 的向量检索与
`get_sql_prompt` 的提示词拼装。本清单以 v2 真实机制为主，legacy 仅用于对照 RAG 源流。

三个独有机制面：
1. **`Agent` 的 7 个可扩展点 + 工具循环**：`LifecycleHook` / `LlmMiddleware` /
   `ErrorRecoveryStrategy` / `ToolContextEnricher` / `LlmContextEnhancer` /
   `ConversationFilter` / `ObservabilityProvider`，`send_message` 的 `while tool_iterations < max_tool_iterations` 循环。
2. **`ToolRegistry` 的能力铁门**：组权限交集校验、`transform_args` 的 RLS 钩子、
   `ToolRejection` 拒绝、Pydantic 参数校验与审计四连。
3. **`AgentMemory` 的「先搜后存」学习闭环**：`DefaultSystemPromptBuilder` 依据
   工具名动态注入 MEMORY SYSTEM 指令，`DefaultLlmContextEnhancer` 把向量召回的记忆
   追加到系统提示词；`save_question_tool_args` / `search_saved_correct_tool_uses` 成对。

源码锚点：vanna 2.0.2 codeload tarball（`pyproject.toml` version = 2.0.2，无 .git 目录），
路径根 `.cache/repos/vanna`，refs 前缀 `src/`。
"""

GROUP_ORDER = [
    "A-Agent 编排与扩展",
    "B-工具与能力抽象",
    "C-记忆与提示词",
    "D-执行与可视化",
    "E-Legacy RAG 源流",
]

MECHANISM_SPECS = [
    # ============ A-Agent 编排与扩展 ============
    {
        "feature_group": "A-Agent 编排与扩展",
        "feature": "agent-loop",
        "title": "Agent 消息主循环",
        "page_file": "a01-agent-loop.md",
        "boundary": "负责编排用户消息从解析、工作流短路、LLM 调用到工具循环的完整流程；"
                    "不负责单个工具的实现、不负责底层 LLM 协议适配。",
        "refs": [
            {"path": "src/vanna/core/agent/agent.py",
             "symbols": ["Agent", "send_message", "max_tool_iterations", "_build_llm_request"]},
            {"path": "src/vanna/core/agent/config.py",
             "symbols": ["AgentConfig", "UiFeatures", "AuditConfig"]},
        ],
    },
    {
        "feature_group": "A-Agent 编排与扩展",
        "feature": "extensibility",
        "title": "七个扩展点",
        "page_file": "a02-extensibility.md",
        "boundary": "负责在消息/工具/LLM 各阶段插入自定义逻辑与可观测性；"
                    "不负责默认工作流命令实现、不负责组件状态管理。",
        "refs": [
            {"path": "src/vanna/core/lifecycle/base.py",
             "symbols": ["LifecycleHook", "before_message", "after_tool"]},
            {"path": "src/vanna/core/middleware/base.py",
             "symbols": ["LlmMiddleware"]},
            {"path": "src/vanna/core/recovery/base.py",
             "symbols": ["ErrorRecoveryStrategy", "RecoveryActionType"]},
        ],
    },

    # ============ B-工具与能力抽象 ============
    {
        "feature_group": "B-工具与能力抽象",
        "feature": "tool-registry",
        "title": "工具注册表与安全校验",
        "page_file": "b01-tool-registry.md",
        "boundary": "负责工具注册、按组授权、参数校验与审计；"
                    "不负责工具具体业务逻辑、不负责 LLM 输出解析。",
        "refs": [
            {"path": "src/vanna/core/registry.py",
             "symbols": ["ToolRegistry", "register_local_tool", "transform_args", "_validate_tool_permissions"]},
            {"path": "src/vanna/core/tool/models.py",
             "symbols": ["ToolCall", "ToolContext", "ToolResult", "ToolRejection"]},
        ],
    },
    {
        "feature_group": "B-工具与能力抽象",
        "feature": "capability-interfaces",
        "title": "能力接口分层",
        "page_file": "b02-capability-interfaces.md",
        "boundary": "负责把 SQL 执行、记忆存储、文件系统定义为可替换能力接口；"
                    "不负责具体后端实现、不负责 agent 编排。",
        "refs": [
            {"path": "src/vanna/capabilities/sql_runner/base.py",
             "symbols": ["SqlRunner", "run_sql"]},
            {"path": "src/vanna/capabilities/agent_memory/base.py",
             "symbols": ["AgentMemory", "save_tool_usage", "search_similar_usage"]},
            {"path": "src/vanna/core/tool/base.py",
             "symbols": ["Tool", "get_schema"]},
        ],
    },

    # ============ C-记忆与提示词 ============
    {
        "feature_group": "C-记忆与提示词",
        "feature": "agent-memory",
        "title": "Agent 记忆学习闭环",
        "page_file": "c01-agent-memory.md",
        "boundary": "负责保存/检索「问题-工具-参数」使用模式与文本记忆；"
                    "不负责生成答案、不负责注册工具。",
        "refs": [
            {"path": "src/vanna/tools/agent_memory.py",
             "symbols": ["SaveQuestionToolArgsTool", "SearchSavedCorrectToolUsesTool", "SaveTextMemoryTool"]},
            {"path": "src/vanna/integrations/chromadb/agent_memory.py",
             "symbols": ["ChromaAgentMemory", "save_tool_usage", "search_similar_usage"]},
        ],
    },
    {
        "feature_group": "C-记忆与提示词",
        "feature": "prompt-enhancement",
        "title": "提示词与上下文增强",
        "page_file": "c02-prompt-enhancement.md",
        "boundary": "负责根据可用工具动态生成系统提示词并把召回记忆注入上下文；"
                    "不负责调用 LLM、不负责存储记忆。",
        "refs": [
            {"path": "src/vanna/core/system_prompt/default.py",
             "symbols": ["DefaultSystemPromptBuilder", "build_system_prompt"]},
            {"path": "src/vanna/core/enhancer/default.py",
             "symbols": ["DefaultLlmContextEnhancer", "enhance_system_prompt"]},
        ],
    },

    # ============ D-执行与可视化 ============
    {
        "feature_group": "D-执行与可视化",
        "feature": "sql-execution",
        "title": "SQL 执行工具",
        "page_file": "d01-sql-execution.md",
        "boundary": "负责把 LLM 的 SQL 参数交给注入的 SqlRunner 执行并整理结果；"
                    "不负责生成 SQL、不负责数据库连接细节。",
        "refs": [
            {"path": "src/vanna/tools/run_sql.py",
             "symbols": ["RunSqlTool", "RunSqlToolArgs"]},
            {"path": "src/vanna/capabilities/sql_runner/models.py",
             "symbols": ["RunSqlToolArgs"]},
            {"path": "src/vanna/integrations/sqlite/sql_runner.py",
             "symbols": ["SqliteRunner", "run_sql"]},
        ],
    },
    {
        "feature_group": "D-执行与可视化",
        "feature": "visualization",
        "title": "可视化与丰富组件",
        "page_file": "d02-visualization.md",
        "boundary": "负责把 CSV 结果自动选图并封装成 UI 组件；"
                    "不负责生成 CSV、不负责最终对话编排。",
        "refs": [
            {"path": "src/vanna/tools/visualize_data.py",
             "symbols": ["VisualizeDataTool", "VisualizeDataArgs"]},
            {"path": "src/vanna/integrations/plotly/chart_generator.py",
             "symbols": ["PlotlyChartGenerator", "generate_chart"]},
        ],
    },

    # ============ E-Legacy RAG 源流 ============
    {
        "feature_group": "E-Legacy RAG 源流",
        "feature": "legacy-rag",
        "title": "VannaBase 的 RAG 流水线",
        "page_file": "e01-legacy-rag.md",
        "boundary": "负责经典 ask/train 流程中的向量检索与提示词拼装；"
                    "不负责 v2 agent 编排、不负责具体 LLM/向量库实现。",
        "refs": [
            {"path": "src/vanna/legacy/base/base.py",
             "symbols": ["VannaBase", "ask", "train", "generate_sql", "get_sql_prompt"]},
            {"path": "src/vanna/legacy/local.py",
             "symbols": ["LocalContext_OpenAI", "ChromaDB_VectorStore", "OpenAI_Chat"]},
        ],
    },
    {
        "feature_group": "E-Legacy RAG 源流",
        "feature": "legacy-safety",
        "title": "SQL 安全与后续问题",
        "page_file": "e02-legacy-safety.md",
        "boundary": "负责 legacy 路径下 SQL 抽取、只读校验与后续问题生成；"
                    "不负责执行 SQL、不负责向量库管理。",
        "refs": [
            {"path": "src/vanna/legacy/base/base.py",
             "symbols": ["extract_sql", "is_sql_valid", "generate_followup_questions", "generate_rewritten_question"]},
        ],
    },
]
