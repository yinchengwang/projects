---
project: llama-factory
page_type: overview
display_name: LlamaFactory
repo: https://github.com/hiyouga/LlamaFactory
license: Apache-2.0
language: Python
stars: 76184
stars_as_of: 2026-11-22
refs:
  - path: src/llamafactory/hparams/parser.py
    symbols: [get_train_args]
  - path: src/llamafactory/data/converter.py
    symbols: [align_dataset]
  - path: src/llamafactory/data/template.py
    symbols: [Template, register_template]
---
## 一句话职责

把 100 多种模型、20 多种训练方法、多种数据格式组合起来，用一条命令完成微调——解决的是「组合爆炸」而非底层计算。

## 机制是什么

**DeepSpeed / Megatron / TransformerEngine 是「底层训练基础设施」**——**解决「怎么把梯度算出来、怎么算得快」**。**LlamaFactory 是「训练编排与数据流水线」**——**解决「怎么把各种格式的数据变成能训练的模型，怎么把 100 多种模型与 20 多种方法组合起来」**。

**核心抽象有三条**：

1. **`DatasetConverter` 家族**——**Alpaca / ShareGPT / OpenAI 三种格式统一转成标准 example**（`align_dataset`）；
2. **`Template` 家族**——**每种模型有自己的提示词模板**（**分隔符、工具调用格式、推理标记**），**`register_template` 是注册表**；
3. **`Trainer` 家族**——**PT / SFT / RM / DPO / PPO / KTO 各有自己的 trainer**，**`run_exp` 按配置选一个跑**。

**它揭示的核心工程问题是「组合爆炸」**：**100+ 模型 × 20+ 方法 × 多种数据类型 × 量化选项——两两配对写代码会爆炸**。**做法是用注册表 + 统一接口把维度正交化**。

第二个独有面是 **多模态插件（`MMPluginMixin`，3502 行）**——**十几种视觉/音频模型的 token 插入逻辑各自一个插件类**。

第三个独有面是 **`greedy_knapsack` packing**——**把变长样本装进定长训练槽位，用贪心背包最小化浪费**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 配置与入口（2 篇）**、**B 数据格式与模板（2 篇）**、**C 数据打包与整理（2 篇）**、**D 训练方法与编排（2 篇）**、**E 模型加载与多模态插件（2 篇）**。

**A 组讲「入口」。** 参数解析那一篇讲**几百个参数按职责分成五组**（*Model / Data / Training / Finetuning / Generating*），*三处来源归一有优先级*，*微调方法用参数对象而非子类*。训练编排那一篇讲**`run_exp` 作为门面**，*一个 `use_ray` 布尔切换本地与 Ray 两套后端*，*Worker 用环境变量列表适配三家硬件*，*装配顺序依赖写进注释*。

**B 组讲「数据归一与模板」。** 数据格式转换那一篇讲**先对齐再处理**，*Alpaca / ShareGPT / OpenAI 的 converter 注册表*，*`_prompt` 长度 `2T-1` 的不变量*，*只有 rank 0 写缓存*。提示词模板那一篇讲**模板 = 七种 Formatter + 元数据**，*一轮与多轮编码*，*渲染（`apply`）与解析（`extract`）成对*，*构造时校验占位符*。

**C 组讲「数据打包」。** 打包算法那一篇讲**贪心背包 + 二分找最大可放样本**，*first-fit decreasing 变体*，*`infer_seqlen` 三分支截断按比例分配额度*，*整数比较避免浮点*。数据整理器那一篇讲**2D 索引 mask → 4D 因果 mask**（*同一序列 + 不看未来*），*padding 用 IGNORE_INDEX*，*多模态 collator 要求模板必需*，*PEFT 解包与 `get_rope_func=None` 特殊适配*。

**D 组讲「训练方法」。** 训练器家族那一篇讲**一个方法一 trainer**（*SFT / RM / DPO 各自 150–350 行*），*继承 HF Trainer 只覆盖差异*，*七种回调承载横切关注点*。训练工具那一篇讲**优化器工厂六条分支**，*参考模型构建*，*`get_batch_logps` 的错位 + dummy token 技巧*，*chosen/rejected 各占 batch 一半的布局不变量*，*DFT 等可替换损失*。

**E 组讲「模型与模态」。** 模型加载那一篇讲**按 config 类型选加载类**（*四种 AutoModel*），*加载前 patch_config / 加载后 patch_model*，*generation config 自动修正*，*新增 token 即使落在 padding 区也要精确初始化*。多模态插件那一篇讲**注册表 + 插件基类 + 共享 mixin**，*十余个模型插件*，*重复注册与找不到都报错*，*模型特有的 token type 逻辑放进插件*。

**盘点范围**：`src/llamafactory/` 下 241 个 py 文件、约 5.5 万行（*`data/mm_plugin.py` 3502、`data/template.py` 2795、`train/trainer_utils.py` 978、`hparams/parser.py` 767、`data/collator.py` 644、`train/tuner.py` 376、`data/converter.py` 425*）。*`tests_v1/` 与 `scripts/` 不建页。*

## 关键取舍

**LlamaFactory 最重要的取舍是「编排层而非算法层」。** 它不管 GEMM 怎么算，**只管把数据、模型、方法组合起来**——**与 DeepSpeed / Megatron / TE 形成清晰分工**。

**第二个取舍是「用注册表把维度正交化」。** converter / template / mm_plugin 都用注册表，**加一种格式/模型不改核心**——**但 trainer 的选择仍是 `run_exp` 里的 if 链**，**这是一处不一致**。

**第三个取舍是「务实近似」。** greedy knapsack 而非精确背包、自动修正配置而非报错、model_type 字符串分支而非注册表——**都是「够用就好」的选择**。

**第四个取舍是「先对齐再处理」。** 多格式数据先归一成统一结构，**再交给模板与打包**——**数据流水线分层清晰**。

**与主核（多模态数据库内核）的关系**：**两者在「按类型分派」「注册表 + 插件隔离模态差异」「先对齐再处理」「无效数据显式标记」「共享资源单点写」五个问题上高度同构**，*但成熟度差距明显*。**PG 有 `pg_extension` / `pg_settings.source` / `EXPLAIN ANALYZE` 的可查询能力，LlamaFactory 都没有**——**「配置来源、插件清单、装填效果要能查询」是主核值得坚持的方向**。

**与 AI 工程的关系**：**LlamaFactory 的六个机制对 agent 系统直接有用**。*其一，**「用注册表把维度正交化」**——*agent 的多后端要可注册*。*其二，**「先对齐再处理」**——*agent 的多源输入要先归一*。*其三，**「渲染与解析成对」**——*agent 的输出格式要有对应解析器*。*其四，**「无效数据要显式标记」**——*agent 的填充项不能混入有效数据*。*其五，**「特有逻辑放进插件」**——*agent 的模型适配不污染主流程*。*其六，**「复合目标要能分解查看」**——*agent 的多目标奖励要分项统计*。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/hparams/parser.py` | `get_train_args` | 参数解析总入口 |
| `src/llamafactory/train/tuner.py` | `run_exp` | 训练编排门面 |
| `src/llamafactory/data/converter.py` | `align_dataset` | 数据格式对齐 |
| `src/llamafactory/data/template.py` | `Template` | 提示词模板 |
| `src/llamafactory/data/processor/processor_utils.py` | `greedy_knapsack` | 贪心打包 |
| `src/llamafactory/data/collator.py` | `prepare_4d_attention_mask` | 4D 因果掩码 |
| `src/llamafactory/train/sft/trainer.py` | `CustomSeq2SeqTrainer` | SFT 训练器 |
| `src/llamafactory/train/dpo/trainer.py` | `CustomDPOTrainer` | DPO 训练器 |
| `src/llamafactory/model/loader.py` | `load_model` | 模型加载 |
| `src/llamafactory/data/mm_plugin.py` | `register_mm_plugin` | 多模态插件注册表 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 文档](https://llamafactory.readthedocs.io/)
- [DPO 论文（arXiv:2305.18290）](https://arxiv.org/abs/2305.18290)
- [QLoRA 论文（arXiv:2305.14314）](https://arxiv.org/abs/2305.14314)

## 与主核 / AI 的关系

LlamaFactory 与主核（多模态数据库内核）在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，按类型分派。** LlamaFactory 的 `load_model` 按 config 类型选四种 AutoModel、trainer 按方法类型分派，与 PG 的 `relkind` / `ExecProcNode` 节点类型是同一思想——**用对象的类型元数据决定行为**。

**其二，注册表 + 插件隔离模态差异。** LlamaFactory 的 converter / template / mm_plugin 注册表与主核的 SPI、`pg_am` 注册表同构——**加一种格式/模型/模态不改核心**。

**其三，先对齐再处理。** `align_dataset` 把多格式数据归一成统一结构，与 PG 的类型输入函数（`timestamp_in` 等）同构——**外部多样、内部唯一**。

**其四，无效数据显式标记。** padding 用 `IGNORE_INDEX`、pad 填 dummy token 再外部 mask，与 PG 的 `TupleTableSlot.tts_isnull[]` 同构——**定长容器 + 有效性位图**。

**其五，共享资源单点写。** 只有 rank 0 写缓存、metadata.json 最后由 leader 写，与 PG 的 checkpoint leader 同构——**共享状态单点更新**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「配置来源、插件清单、装填效果要能查询」。** **PG 有 `pg_settings.source`（能查配置来自哪一层）、`pg_extension` / `pg_am`（能列已装插件）、`EXPLAIN ANALYZE`（能看估算与实际）**；**LlamaFactory 的 `PLUGINS` 是私有字典、`patch_model` 的自动修正没有日志、packing 没有浪费统计**。

**对 agent 系统的启示极其直接**：**agent 的配置要能追溯来源、工具/插件清单要能列出、批处理装填效果要能统计**——**否则「agent 为什么这样」和「为什么变慢了」都无法回答**。

**另有一处不一致值得注意**：**LlamaFactory 的 converter / template / mm_plugin 都用注册表，但 trainer 的选择仍是 `run_exp` 里的 if 链**——**加训练方法要改 tuner.py**。**这提示 agent 架构的一条纪律**：**扩展机制要一致**，**不能一部分用注册表、一部分用硬编码分支**。

**对 AI 工程，LlamaFactory 的六个机制直接可用。** 其一，**「用注册表把维度正交化」**：agent 的多后端要可注册。其二，**「先对齐再处理」**：agent 的多源输入要先归一。其三，**「渲染与解析成对」**：agent 的输出格式要有对应解析器。其四，**「无效数据要显式标记」**：agent 的填充项不能混入有效数据。其五，**「特有逻辑放进插件」**：agent 的模型适配不污染主流程。其六，**「复合目标要能分解查看」**：agent 的多目标奖励要分项统计。**
