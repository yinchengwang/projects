# -*- coding: utf-8 -*-
"""LlamaFactory 机制清单（阶段 2F 收尾项目）。

盘点范围：`src/llamafactory/` 下 241 个 py 文件、约 5.5 万行
（`data/template.py` 2795、`data/mm_plugin.py` 3502、`train/trainer_utils.py` 978、
`hparams/parser.py` 767、`hparams/finetuning_args.py` 672、`data/collator.py` 644、
`data/converter.py` 425、`train/tuner.py` 376、`model/patcher.py` 544、
`model/loader.py` 255、`data/processor/supervised.py` 252）。

LlamaFactory 与前三个 2F 项目的差别是这个项目的全部信息量所在：

- **DeepSpeed / Megatron / TransformerEngine 是「底层训练基础设施」**——
  它们解决「怎么把梯度算出来、怎么算得快」；
- **LlamaFactory 是「训练编排与数据流水线」**——**它解决「怎么把各种格式的数据
  变成能训练的模型，怎么把 100 多种模型与 20 多种训练方法组合起来」**。

**它的核心抽象有三条**：

1. **`DatasetConverter` 家族**——**Alpaca / ShareGPT / OpenAI 三种数据格式
   统一转成「标准 example」**（`align_dataset`）；
2. **`Template` 家族**——**每种模型有自己的提示词模板（system/user/assistant
   的分隔符、工具调用格式、推理标记）**，**`register_template` 是注册表**；
3. **`Trainer` 家族**——**PT / SFT / RM / DPO / PPO / KTO 各有自己的 trainer**，
   **`run_exp` 根据配置选一个跑**。

**它揭示的核心工程问题是「组合爆炸」**：**100+ 模型 × 20+ 方法 × 多种
数据类型 × 量化选项——如果两两配对写代码会爆炸**。**LlamaFactory 的做法是
「用注册表 + 统一接口把维度正交化」**。

第二个独有面是 **多模态插件（`MMPluginMixin`，3502 行）**——**十几种视觉/
音频模型的图片/视频 token 插入逻辑各自一个插件类**，**这是「模态差异用
策略对象隔离」的典型实现**。

第三个独有面是 **`greedy_knapsack`  packing 算法**——**把变长样本装进固定
长度的训练槽位，用贪心背包最小化浪费**——**这是训练数据流水线的核心优化**。

源码锚点：`LlamaFactory@1dd33ba`（`.cache/repos/llama-factory`）。
"""

GROUP_ORDER = [
    "A-配置与入口",
    "B-数据格式与模板",
    "C-数据打包与整理",
    "D-训练方法与编排",
    "E-模型加载与多模态插件",
]

MECHANISM_SPECS = [
    # ============ A-配置与入口 ============
    {
        "feature_group": "A-配置与入口",
        "feature": "hparams",
        "title": "参数解析",
        "page_file": "a01-hparams.md",
        "boundary": "负责把命令行/配置文件解析成各子系统的参数对象；"
                    "不负责数据转换、不负责训练执行。",
        "refs": [
            {"path": "src/llamafactory/hparams/parser.py", "symbols": ["get_train_args"]},
            {"path": "src/llamafactory/hparams/finetuning_args.py",
             "symbols": ["FinetuningArguments"]},
        ],
    },
    {
        "feature_group": "A-配置与入口",
        "feature": "tuner",
        "title": "训练编排",
        "page_file": "a02-tuner.md",
        "boundary": "负责按配置选择训练方法并装配执行器；"
                    "不负责具体 trainer、不负责数据预处理。",
        "refs": [
            {"path": "src/llamafactory/train/tuner.py", "symbols": ["run_exp", "Worker"]},
        ],
    },

    # ============ B-数据格式与模板 ============
    {
        "feature_group": "B-数据格式与模板",
        "feature": "converter",
        "title": "数据格式转换",
        "page_file": "b01-converter.md",
        "boundary": "负责把多种数据文件格式对齐成统一 example；"
                    "不负责模板渲染、不负责打包。",
        "refs": [
            {"path": "src/llamafactory/data/converter.py",
             "symbols": ["DatasetConverter", "align_dataset",
                         "register_dataset_converter"]},
        ],
    },
    {
        "feature_group": "B-数据格式与模板",
        "feature": "template",
        "title": "提示词模板",
        "page_file": "b02-template.md",
        "boundary": "负责把对话渲染成模型特定的 token 序列；"
                    "不负责数据格式转换、不负责训练。",
        "refs": [
            {"path": "src/llamafactory/data/template.py",
             "symbols": ["Template", "register_template", "parse_template"]},
            {"path": "src/llamafactory/data/formatter.py",
             "symbols": ["Formatter", "FunctionFormatter", "ToolFormatter"]},
        ],
    },

    # ============ C-数据打包与整理 ============
    {
        "feature_group": "C-数据打包与整理",
        "feature": "packing",
        "title": "打包与贪心装填",
        "page_file": "c01-packing.md",
        "boundary": "负责把变长样本装进定长训练槽位；"
                    "不负责数据格式转换、不负责模板。",
        "refs": [
            {"path": "src/llamafactory/data/processor/processor_utils.py",
             "symbols": ["DatasetProcessor", "greedy_knapsack",
                         "search_for_fit", "infer_seqlen"]},
            {"path": "src/llamafactory/data/processor/supervised.py",
             "symbols": ["SupervisedDatasetProcessor",
                         "PackedSupervisedDatasetProcessor", "PackingParams"]},
        ],
    },
    {
        "feature_group": "C-数据打包与整理",
        "feature": "collator",
        "title": "数据整理器",
        "page_file": "c02-collator.md",
        "boundary": "负责把一个 batch 的样本补齐、构造注意力掩码与多模态输入；"
                    "不负责样本级处理、不负责模板。",
        "refs": [
            {"path": "src/llamafactory/data/collator.py",
             "symbols": ["MultiModalDataCollatorForSeq2Seq",
                         "SFTDataCollatorWith4DAttentionMask",
                         "prepare_4d_attention_mask"]},
        ],
    },

    # ============ D-训练方法与编排 ============
    {
        "feature_group": "D-训练方法与编排",
        "feature": "trainers",
        "title": "训练器家族",
        "page_file": "d01-trainers.md",
        "boundary": "负责 PT/SFT/RM/DPO 等各方法的训练循环；"
                    "不负责编排选择、不负责数据打包。",
        "refs": [
            {"path": "src/llamafactory/train/sft/trainer.py",
             "symbols": ["CustomSeq2SeqTrainer"]},
            {"path": "src/llamafactory/train/dpo/trainer.py",
             "symbols": ["CustomDPOTrainer"]},
            {"path": "src/llamafactory/train/rm/trainer.py",
             "symbols": ["PairwiseTrainer"]},
        ],
    },
    {
        "feature_group": "D-训练方法与编排",
        "feature": "trainer-utils",
        "title": "训练工具与损失",
        "page_file": "d02-trainer-utils.md",
        "boundary": "负责优化器/调度器创建、参考模型构建与各类损失计算；"
                    "不负责主训练循环、不负责数据。",
        "refs": [
            {"path": "src/llamafactory/train/trainer_utils.py",
             "symbols": ["create_custom_optimizer", "get_batch_logps",
                         "dft_loss_func", "create_ref_model"]},
        ],
    },

    # ============ E-模型加载与多模态插件 ============
    {
        "feature_group": "E-模型加载与多模态插件",
        "feature": "model-loader",
        "title": "模型加载与补丁",
        "page_file": "e01-model-loader.md",
        "boundary": "负责按量化/精度/适配器配置加载模型并打补丁；"
                    "不负责训练、不负责数据。",
        "refs": [
            {"path": "src/llamafactory/model/loader.py",
             "symbols": ["load_model", "load_tokenizer", "load_config",
                         "TokenizerModule"]},
            {"path": "src/llamafactory/model/patcher.py",
             "symbols": ["patch_model", "patch_config", "patch_tokenizer",
                         "patch_valuehead_model"]},
        ],
    },
    {
        "feature_group": "E-模型加载与多模态插件",
        "feature": "mm-plugin",
        "title": "多模态插件",
        "page_file": "e02-mm-plugin.md",
        "boundary": "负责各视觉/音频模型的 token 插入与输入构造；"
                    "不负责文本模板、不负责训练。",
        "refs": [
            {"path": "src/llamafactory/data/mm_plugin.py",
             "symbols": ["MMPluginMixin", "BasePlugin", "register_mm_plugin",
                         "get_mm_plugin"]},
        ],
    },
]
