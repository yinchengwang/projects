# -*- coding: utf-8 -*-
"""camel 机制清单：10 篇机制页，按 A/B/C/D/E 五组、每组两篇组织。

盘点范围：`camel/` 包下 500 个 py 文件、156934 行
（`toolkits/` 59196、`models/` 17895、`societies/` 13423、`agents/` 9465、
`storages/` 8138、`datagen/` 4249、`prompts/` 1314、`memories/` 1585 行）。
仓库全局 2243 文件，浅克隆 HEAD `89b2949`，camel 版本 `0.2.91a7`。

项目定位：CAMEL 是「多智能体角色扮演框架」，核心价值有三：
1. **RolePlaying + ChatAgent 的双角色对话引擎**——`RolePlaying` 用两个 `ChatAgent`
   做 assistant/user 轮转，`SystemMessageGenerator` 从 prompt 模板生成系统消息，
   `step()` 把一轮对话拆成 user→assistant 两次 `ChatAgent.step()`。
2. **消息/记忆/上下文的分层**——`BaseMessage`/`FunctionCallingMessage` 统一消息，
   `ChatHistoryMemory`/`VectorDBMemory`/`LongtermAgentMemory` 分层记忆，
   `ScoreBasedContextCreator` 负责按 token 预算裁剪上下文。
3. **工具与协作**——`FunctionTool`/`BaseToolkit` 把 Python 函数转成 OpenAI
   function schema，`Workforce` + `TaskChannel` + `Task` 做多 agent 任务分工，
   `CoTDataGenerator` 用双 agent + 二分错误定位生成推理数据。

源码锚点：`camel@89b2949`（`.cache/repos/camel`），refs 前缀 `camel/`。
"""

GROUP_ORDER = [
    "A-对话引擎",
    "B-消息与提示词",
    "C-记忆与上下文",
    "D-模型与工具",
    "E-协作与任务",
]

MECHANISM_SPECS = [
    # ============ A-对话引擎 ============
    {
        "feature_group": "A-对话引擎",
        "feature": "chat-agent",
        "title": "对话智能体主循环",
        "page_file": "a01-chat-agent.md",
        "boundary": "负责单 agent 的消息处理、记忆更新、工具调用与终止判断；"
                    "不负责角色分配、不负责多 agent 编排。",
        "refs": [
            {"path": "camel/agents/chat_agent.py",
             "symbols": ["ChatAgent", "step", "_step_impl", "_execute_tool",
                         "update_memory", "add_tool"]},
        ],
    },
    {
        "feature_group": "A-对话引擎",
        "feature": "role-playing",
        "title": "双角色扮演会话",
        "page_file": "a02-role-playing.md",
        "boundary": "负责两个 ChatAgent 之间的轮转与系统消息初始化；"
                    "不负责单 agent 内部循环、不负责模型后端调用。",
        "refs": [
            {"path": "camel/societies/role_playing.py",
             "symbols": ["RolePlaying", "step", "_reduce_message_options",
                         "_init_agents", "_init_critic"]},
            {"path": "camel/generators.py",
             "symbols": ["SystemMessageGenerator", "from_dict"]},
        ],
    },

    # ============ B-消息与提示词 ============
    {
        "feature_group": "B-消息与提示词",
        "feature": "message",
        "title": "统一消息与函数调用消息",
        "page_file": "b01-message.md",
        "boundary": "负责定义跨平台的消息数据模型与后端消息转换；"
                    "不负责记忆存储、不负责提示词生成。",
        "refs": [
            {"path": "camel/messages/base.py",
             "symbols": ["BaseMessage", "make_user_message", "to_openai_message",
                         "extract_text_and_code_prompts"]},
            {"path": "camel/messages/func_message.py",
             "symbols": ["FunctionCallingMessage", "to_openai_message"]},
        ],
    },
    {
        "feature_group": "B-消息与提示词",
        "feature": "prompt-template",
        "title": "提示词模板体系",
        "page_file": "b02-prompt-template.md",
        "boundary": "负责用可格式化的 str 子类构造提示词并生成系统消息；"
                    "不负责消息序列化、不负责模型调用。",
        "refs": [
            {"path": "camel/prompts/base.py",
             "symbols": ["TextPrompt", "key_words", "format"]},
            {"path": "camel/prompts/role_description_prompt_template.py",
             "symbols": ["RoleDescriptionPromptTemplateDict",
                         "AISocietyPromptTemplateDict"]},
            {"path": "camel/generators.py",
             "symbols": ["SystemMessageGenerator", "from_dicts"]},
        ],
    },

    # ============ C-记忆与上下文 ============
    {
        "feature_group": "C-记忆与上下文",
        "feature": "memory-architecture",
        "title": "分层记忆架构",
        "page_file": "c01-memory-architecture.md",
        "boundary": "负责短期聊天记录与长期向量记忆的分离与组合；"
                    "不负责 token 裁剪、不负责消息序列化。",
        "refs": [
            {"path": "camel/memories/base.py",
             "symbols": ["AgentMemory", "MemoryBlock", "BaseContextCreator"]},
            {"path": "camel/memories/agent_memories.py",
             "symbols": ["ChatHistoryMemory", "VectorDBMemory",
                         "LongtermAgentMemory"]},
            {"path": "camel/memories/blocks/vectordb_block.py",
             "symbols": ["VectorDBBlock", "write_records"]},
        ],
    },
    {
        "feature_group": "C-记忆与上下文",
        "feature": "context-creator",
        "title": "上下文构建与 token 记账",
        "page_file": "c02-context-creator.md",
        "boundary": "负责把记忆记录转成带 token 计数的 OpenAI 消息列表；"
                    "不负责记忆写入、不负责模型调用。",
        "refs": [
            {"path": "camel/memories/context_creators/score_based.py",
             "symbols": ["ScoreBasedContextCreator", "create_context",
                         "set_cached_token_count"]},
            {"path": "camel/memories/records.py",
             "symbols": ["MemoryRecord", "ContextRecord", "from_dict"]},
        ],
    },

    # ============ D-模型与工具 ============
    {
        "feature_group": "D-模型与工具",
        "feature": "model-layer",
        "title": "模型适配与调度层",
        "page_file": "d01-model-layer.md",
        "boundary": "负责把不同厂商模型统一为 BaseModelBackend 并支持多模型调度；"
                    "不负责 agent 循环、不负责提示词生成。",
        "refs": [
            {"path": "camel/models/base_model.py",
             "symbols": ["BaseModelBackend", "run", "preprocess_messages",
                         "postprocess_response"]},
            {"path": "camel/models/model_factory.py",
             "symbols": ["ModelFactory", "create"]},
            {"path": "camel/models/model_manager.py",
             "symbols": ["ModelManager", "round_robin"]},
            {"path": "camel/models/openai_model.py",
             "symbols": ["OpenAIModel", "_run"]},
        ],
    },
    {
        "feature_group": "D-模型与工具",
        "feature": "tool-calling",
        "title": "函数工具与 Function Calling",
        "page_file": "d02-tool-calling.md",
        "boundary": "负责把 Python 函数包装成 FunctionTool/schema 并管理工具执行结果；"
                    "不负责 agent 调度、不负责模型调用。",
        "refs": [
            {"path": "camel/toolkits/function_tool.py",
             "symbols": ["FunctionTool", "get_openai_tool_schema",
                         "synthesize_openai_tool_schema",
                         "validate_openai_tool_schema"]},
            {"path": "camel/toolkits/base.py",
             "symbols": ["BaseToolkit", "get_tools", "RegisteredAgentToolkit"]},
            {"path": "camel/messages/func_message.py",
             "symbols": ["FunctionCallingMessage", "to_openai_message"]},
        ],
    },

    # ============ E-协作与任务 ============
    {
        "feature_group": "E-协作与任务",
        "feature": "society-workforce",
        "title": "多智能体协作与 Workforce",
        "page_file": "e01-society-workforce.md",
        "boundary": "负责多 worker 的任务分发、通道与流水线编排；"
                    "不负责单 agent 推理、不负责工具 schema 生成。",
        "refs": [
            {"path": "camel/societies/workforce/workforce.py",
             "symbols": ["Workforce", "process_task", "pipeline_build",
                         "add_single_agent_worker", "add_role_playing_worker"]},
            {"path": "camel/societies/workforce/task_channel.py",
             "symbols": ["TaskChannel", "Packet", "PacketStatus"]},
            {"path": "camel/societies/workforce/single_agent_worker.py",
             "symbols": ["SingleAgentWorker", "AgentPool"]},
        ],
    },
    {
        "feature_group": "E-协作与任务",
        "feature": "task-datagen",
        "title": "任务分解与推理数据生成",
        "page_file": "e02-task-datagen.md",
        "boundary": "负责任务树分解/组合与基于双 agent 验证的 CoT 数据生成；"
                    "不负责 worker 调度、不负责消息序列化。",
        "refs": [
            {"path": "camel/tasks/task.py",
             "symbols": ["Task", "TaskManager", "decompose", "compose",
                         "topological_sort"]},
            {"path": "camel/tasks/task_prompt.py",
             "symbols": ["TASK_DECOMPOSE_PROMPT", "TASK_COMPOSE_PROMPT",
                         "TASK_EVOLVE_PROMPT"]},
            {"path": "camel/datagen/cot_datagen.py",
             "symbols": ["CoTDataGenerator", "get_answer", "verify_answer",
                         "binary_search_error"]},
        ],
    },
]
