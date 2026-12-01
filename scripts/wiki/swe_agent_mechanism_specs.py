# -*- coding: utf-8 -*-
"""swe-agent 机制清单（软件工程 agent，Python）。

盘点范围：`sweagent/` 下 60 个 py 文件、约 9567 行
（agent/ 3490 行 11 文件、run/ 3168 行 22 文件、tools/ 1202 行 6 文件、
environment/ 510 行、inspector/ 451 行、utils/ 541 行）。
源码为 codeload tarball（无 .git），版本锚点 `swe-agent@1.1.0`
（`sweagent/__init__.py` 的 `__version__`）。

swe-agent 是「把语言模型当作软件工程师」的 Agent Computer Interface：
核心不是 RAG，而是**让模型在真实 shell 环境里反复「提出动作—观察结果」**。

独有机制面：
1. **ACInterface 动作/观察主循环**：`DefaultAgent.step/forward/handle_action`
   把模型输出解析成 bash 命令、在 SWE-ReX 会话里执行、把观察写回 history；
   格式错误/封禁命令/bash 语法错误走 `forward_with_handling` 重查询，
   致命错误走 `attempt_autosubmission_after_error` 兜底提交补丁。
2. **命令即工具**：`ToolConfig.commands` 把 YAML/bundle 里的命令定义编译成
   `Command`，既能渲染成 function-calling schema，也能用 `invoke_format` 把
   结构化参数还原成 shell 字符串；`ToolHandler.should_block_action` 是 shell 拦截层。
3. **重试与评审循环**：`RetryAgent` + `ScoreRetryLoop`/`ChooserRetryLoop`
   多次求解后用另一个模型评分/优选最佳补丁，按成本/次数预算停机。

源码锚点：`swe-agent@1.1.0`（`.cache/repos/swe-agent`，codeload tarball）。
"""

GROUP_ORDER = [
    "A-主循环与运行编排",
    "B-命令解析与工具",
    "C-环境与模型抽象",
    "D-历史与上下文",
    "E-配置与批处理",
]

MECHANISM_SPECS = [
    # ============ A-主循环与运行编排 ============
    {
        "feature_group": "A-主循环与运行编排",
        "feature": "agent-loop",
        "title": "动作观察主循环",
        "page_file": "a01-agent-loop.md",
        "boundary": "负责单实例内的模型查询、动作执行、异常重查与提交；"
                    "不负责多实例调度、不负责工具 bundle 定义。",
        "refs": [
            {"path": "sweagent/agent/agents.py",
             "symbols": ["DefaultAgent", "step", "forward", "forward_with_handling",
                         "handle_action", "handle_submission", "max_requeries"]},
        ],
    },
    {
        "feature_group": "A-主循环与运行编排",
        "feature": "retry-review",
        "title": "重试与评审循环",
        "page_file": "a02-retry-review.md",
        "boundary": "负责多次尝试的调度与最佳补丁选择；"
                    "不负责单次动作执行、不负责环境启停。",
        "refs": [
            {"path": "sweagent/agent/agents.py", "symbols": ["RetryAgent", "get_trajectory_data"]},
            {"path": "sweagent/agent/reviewer.py",
             "symbols": ["ScoreRetryLoop", "ChooserRetryLoop", "Reviewer", "retry", "get_best"]},
        ],
    },

    # ============ B-命令解析与工具 ============
    {
        "feature_group": "B-命令解析与工具",
        "feature": "command-parsing",
        "title": "模型输出解析家族",
        "page_file": "b01-command-parsing.md",
        "boundary": "负责把模型文本/tool call 解析成 thought + action；"
                    "不负责执行命令、不负责命令物料定义。",
        "refs": [
            {"path": "sweagent/tools/parsing.py",
             "symbols": ["AbstractParseFunction", "ThoughtActionParser", "FunctionCallingParser",
                         "JsonParser", "ParseFunction", "FormatError"]},
        ],
    },
    {
        "feature_group": "B-命令解析与工具",
        "feature": "tool-handler",
        "title": "工具装配与命令拦截",
        "page_file": "b02-tool-handler.md",
        "boundary": "负责 bundle 校验、命令去重、shell 拦截与多行命令保护；"
                    "不负责解析模型输出、不负责环境部署。",
        "refs": [
            {"path": "sweagent/tools/tools.py",
             "symbols": ["ToolConfig", "ToolHandler", "should_block_action", "state_commands", "get_state"]},
            {"path": "sweagent/tools/bundle.py", "symbols": ["Bundle", "validate_tools", "hidden_tools"]},
            {"path": "sweagent/tools/commands.py", "symbols": ["Command", "invoke_format", "BASH_COMMAND"]},
        ],
    },

    # ============ C-环境与模型抽象 ============
    {
        "feature_group": "C-环境与模型抽象",
        "feature": "swe-env",
        "title": "沙箱环境与仓库复位",
        "page_file": "c01-swe-env.md",
        "boundary": "负责 deployment/runtime 抽象、仓库复制与基线复位；"
                    "不负责 agent 决策、不负责模型调用。",
        "refs": [
            {"path": "sweagent/environment/swe_env.py",
             "symbols": ["SWEEnv", "EnvironmentConfig", "communicate", "reset", "hard_reset"]},
            {"path": "sweagent/environment/repo.py",
             "symbols": ["Repo", "GithubRepoConfig", "LocalRepoConfig", "_get_git_reset_commands"]},
        ],
    },
    {
        "feature_group": "C-环境与模型抽象",
        "feature": "model-abstraction",
        "title": "模型网关与成本闸门",
        "page_file": "c02-model-abstraction.md",
        "boundary": "负责 LiteLLM 网关、重试、token 计数与成本/调用次数限制；"
                    "不负责提示词模板、不负责历史压缩。",
        "refs": [
            {"path": "sweagent/agent/models.py",
             "symbols": ["AbstractModel", "LiteLLMModel", "InstanceStats", "GLOBAL_STATS_LOCK",
                         "_single_query", "_history_to_messages", "per_instance_cost_limit"]},
        ],
    },

    # ============ D-历史与上下文 ============
    {
        "feature_group": "D-历史与上下文",
        "feature": "history-processors",
        "title": "历史处理器与上下文压缩",
        "page_file": "d01-history-processors.md",
        "boundary": "负责对 history 做有损压缩与缓存标记；"
                    "不负责生成观察、不负责模型网关。",
        "refs": [
            {"path": "sweagent/agent/history_processors.py",
             "symbols": ["AbstractHistoryProcessor", "LastNObservations", "ClosedWindowHistoryProcessor",
                         "CacheControlHistoryProcessor", "HistoryProcessor", "_get_omit_indices"]},
        ],
    },
    {
        "feature_group": "D-历史与上下文",
        "feature": "templates-context",
        "title": "模板驱动与观察截断",
        "page_file": "d02-templates-context.md",
        "boundary": "负责 Jinja 模板渲染、观察截断与重查询模板；"
                    "不负责压缩历史、不负责模型调用。",
        "refs": [
            {"path": "sweagent/agent/agents.py",
             "symbols": ["TemplateConfig", "add_system_message_to_history", "add_step_to_history",
                         "get_model_requery_history", "max_observation_length"]},
        ],
    },

    # ============ E-配置与批处理 ============
    {
        "feature_group": "E-配置与批处理",
        "feature": "config-cli",
        "title": "YAML 配置与命令行合并",
        "page_file": "e01-config-cli.md",
        "boundary": "负责 yaml/CLI/env 配置合并与路径解析；"
                    "不负责运行实例、不负责解析模型输出。",
        "refs": [
            {"path": "sweagent/run/common.py",
             "symbols": ["BasicCLI", "ConfigHelper", "AutoCorrectSuggestion", "get_config"]},
            {"path": "sweagent/utils/config.py", "symbols": ["_convert_path_to_abspath", "load_environment_variables"]},
        ],
    },
    {
        "feature_group": "E-配置与批处理",
        "feature": "batch-trajectory",
        "title": "批量实例与轨迹落盘",
        "page_file": "e02-batch-trajectory.md",
        "boundary": "负责多实例并行调度、断点跳过与 trajectory 持久化；"
                    "不负责单步决策、不负责工具装配。",
        "refs": [
            {"path": "sweagent/run/run_batch.py",
             "symbols": ["RunBatch", "main_multi_worker", "run_instance", "should_skip", "num_workers"]},
            {"path": "sweagent/run/batch_instances.py",
             "symbols": ["BatchInstance", "SimpleBatchInstance", "SWEBenchInstances", "_filter_batch_items"]},
            {"path": "sweagent/types.py", "symbols": ["StepOutput", "TrajectoryStep", "AgentRunResult"]},
        ],
    },
]
