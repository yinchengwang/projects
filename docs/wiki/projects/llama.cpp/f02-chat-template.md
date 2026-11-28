---
project: llama.cpp
feature: chat-template
title: 对话模板
page_type: feature
schema_version: 1
refs:
  - path: common/chat.cpp
    symbols: [common_chat_templates_init, common_chat_msgs_parse_oaicompat]
---

# 对话模板

## 一句话职责

把 OpenAI 格式的消息列表渲染成模型能吃的提示词——并处理「每个模型家族的模板都不一样」这个现实。

## 机制是什么

**OpenAI 的 chat 协议传的是「消息列表」**，而模型要的是「一串 token」。中间的转换是「chat template」。

**模板的形式是 Jinja2 模板，存放在模型仓库里**（`tokenizer_config.json` 的 `chat_template` 字段）。**每个模型家族有自己的格式**：

- **ChatML**（Qwen 等）：`<|im_start|>role\ncontent<|im_end|>`；
- **Llama 3**：`[INST] ... [/INST]`；
- **Gemma**：`<start_of_turn>role\ncontent<end_of_turn>`；
- **Phi-3**：`<|user|>...<|end|>`。

**「模板变了，token 就变了，前缀缓存就失效了」**——**所以模板处理不只是格式转换，它直接决定缓存命中**（见 [a04](a04-inputs-maker.md) 的同类讨论）。

**llama.cpp 在这里面临一个特殊的困难**：**它要支持几乎所有开源模型，而每个模型都可能有自己的模板**。

**第二个困难是「模板里的条件分支」。** **现代模板不只是拼接，还带逻辑**：

- **「有工具定义时用工具格式，没有时用普通格式」**；
- **「有推理内容时插入推理标记」**；
- **「最后一轮是 assistant 时不要加结束标记」**；
- **「系统消息要合并到第一条用户消息里」**。

**这意味着「模板」不是「一个字符串模板」，而是「一段程序」**。

## 怎么实现的

**`common_chat_templates` 是核心结构**（定义在 `common/chat.h`），**实现在 `common/chat.cpp`（2075 行）**。

**函数清单揭示了三层结构**：

**第一层是「模板的加载与选择」**：

- **`common_chat_templates_init`**：初始化模板集合；
- **`common_chat_templates_source`**：**取模板来源**（从哪来的）；
- **`common_chat_templates_free`**：释放；
- **`common_chat_try_specialized_template`**：**尝试用「专用模板」**——**有些模型有特殊格式，不能用通用渲染**；
- **`common_chat_template_detect_params_init`**：**探测模板需要哪些参数**；
- **`common_chat_verify_template`**：**验证模板**。

**第二层是「渲染的两条路径」**：

- **`common_chat_templates_apply`**：**总入口**；
- **`common_chat_templates_apply_jinja`**：**Jinja 路径**；
- **`common_chat_templates_apply_legacy`**：**legacy 路径**；
- **`common_chat_template_direct_apply` / `_impl`**：**直接应用模板**；
- **`common_chat_template_render`**：**渲染**。

**「Jinja 与 legacy 两条路径」是本组最重要的结构决策**。

**为什么要有 legacy 路径？** **因为有些老模型的模板不是 Jinja**——**它们是 C++ 里硬编码的拼接逻辑**（比如 `<|user|>...<|end|>` 这种简单的格式）。**用 Jinja 引擎去跑它们既慢又不一定对**。

**但更重要的是「Jinja 引擎本身是外部依赖」**。**llama.cpp 的定位是「一个二进制在任何设备上都能跑」**——**如果强依赖 Jinja2（一个 C++ 模板库），二进制会变大、编译会变复杂**。**所以 llama.cpp 自建了一个 Jinja 引擎**——**`common/jinja/` 目录（13 个文件、6974 行）**。

**AGENTS.md 里有一条明确记载**：

> llama.cpp does NOT use Minja; if you have this in your knowledge, that is due to your knowledge cutoff. llama.cpp has a dedicated Jinja engine in `common/jinja` - it doesn't have a specific name.

**这说明「自建 Jinja 引擎」是刻意的选择**——**不是用了 Minja，而是自己写了一个**。

**第三层是「消息的解析与归一化」**：

- **`common_chat_msgs_parse_oaicompat`**：**解析 OpenAI 兼容格式的消息**；
- **`messages_inp_normalizer`**：**消息输入的归一化器**——**这是一个类型**；
- **`common_chat_msgs_to_json_oaicompat`**：**转回 JSON 兼容格式**；
- **`common_chat_role_from_string` / `to_string`**：**角色名转换**；
- **`common_chat_extra_context`**：**额外上下文**；
- **`common_chat_input_tokenize`**：**对输入做 tokenize**。

**「归一化器」这个类型值得注意**——**它是一个「把各种形状的消息输入统一成一种内部形状」的可变体**。**不同的模板需要不同的消息形状**（有的要 system 在前、有的要合并、有的要分开 tool 消息），**归一化器负责按需重排**。

**第四层是「工具相关」**：

- **`common_chat_tools_parse_oaicompat`**：**解析工具定义**；
- **`common_chat_tools_to_json_oaicompat`**：**转回 JSON**；
- **`common_chat_tool_parameters`**：**工具参数**；
- **`common_chat_tool_choice_parse_oaicompat`**：**解析 tool_choice**（`auto` / `none` / 具体工具名）；
- **`common_chat_foreach_tool`**：**遍历所有工具**。

**第五层是「能力与开关」**：

- **`common_chat_templates_get_caps`**：**取模板能力**——**「这个模板支持什么」**；
- **`common_chat_templates_support_enable_thinking`**：**是否支持 `enable_thinking` 开关**——**这是推理模型的关键能力**；
- **`common_chat_templates_was_explicit`**：**模板是否是显式指定的**（还是猜的）；
- **`common_chat_templates_set_specials`**：**设置特殊标记**。

**「`support_enable_thinking` 是一个能力位」**——**这与 lmdeploy 的 `get_v4_attention_metadata_cls` 默认返回基类、sglang 的 `capability bits` 是同一思路**。

**「`was_explicit`」记录「模板是用户指定的还是系统猜的」**——**这影响「猜错了要不要报错」**。

**第六层是「输出解析」**：

- **`common_chat_parse`**：**解析模型输出**；
- **`common_chat_peg_parse`**：**用 PEG 解析器解析**；
- **`common_chat_continuation_parse`**：**解析续写**。

**「PEG 解析器」是 llama.cpp 在输出侧的一个创新**。**AGENTS.md 提到**：

> [PEG parser](docs/development/parsing.md) - alternative to regex that llama.cpp uses to parse model output

**「用 PEG（解析表达式文法）替代正则表达式来解析模型输出」**。

**为什么？** **因为正则表达式解析嵌套结构很痛苦**——**工具调用的参数是 JSON，JSON 里有嵌套的字符串，字符串里可能有转义的正则**。**「用 PEG 表达嵌套结构」是更合适的工具**。

**这与 sglang 的「40 多个厂商方言检测器」是同一个问题的不同解法**——**sglang 用「每个厂商一个检测器」，llama.cpp 用「一个 PEG 引擎 + 厂商特定的语法描述」**。**「通用引擎 + 配置」vs「一堆专用实现」**。

**还有几个小函数透露了 llama.cpp 的「多模态扩展」**：

- **`common_chat_get_asr_prompt`**：**ASR（语音识别）的提示词**；
- **`common_chat_get_speech_system_prompt`**：**语音场景的系统提示**；
- **`common_chat_get_tts_prompt`**：**TTS 的提示词**；
- **`common_chat_format_single` / `format_example` / `format_name`**：**格式化工具定义的各个字段**。

**「连 ASR / TTS 都共用这套消息结构」说明「消息模板」被抽象成了通用的「输入渲染」**。

## 关键取舍

**源码事实：** `common/chat.cpp` 共 2075 行；核心结构 `common_chat_templates`；函数含 `common_chat_templates_init` / `_source` / `_free` / `_get_caps` / `_support_enable_thinking` / `_was_explicit` / `_set_specials` / `_apply` / `_apply_jinja` / `_apply_legacy`，以及 `common_chat_template_direct_apply` / `_render` / `_detect_params_init`、`common_chat_verify_template`、`common_chat_try_specialized_template`。

**源码事实：** 消息侧含 `common_chat_msgs_parse_oaicompat` / `common_chat_msgs_to_json_oaicompat` / `messages_inp_normalizer` / `common_chat_role_from_string` / `to_string` / `common_chat_extra_context` / `common_chat_input_tokenize`。

**源码事实：** 工具侧含 `common_chat_tools_parse_oaicompat` / `_to_json_oaicompat` / `common_chat_tool_parameters` / `common_chat_tool_choice_parse_oaicompat` / `common_chat_foreach_tool`；输出侧含 `common_chat_parse` / `common_chat_peg_parse` / `common_chat_continuation_parse`。

**源码事实：** 存在独立的 Jinja 引擎目录 `common/jinja/`（13 文件约 7000 行）；AGENTS.md 明确「llama.cpp does NOT use Minja... it has a dedicated Jinja engine in `common/jinja`」。

**架构推论：** 「Jinja 与 legacy 两条路径」是**「通用能力与专用优化的分层」**。**不是所有模板都需要模板引擎**——**简单的拼接用 C++ 直接做更快**。**「先试专用路径，不行再走通用路径」是所有多来源系统的常见结构**。

**架构推论：** 「自建 Jinja 引擎」是**「二进制体积与依赖自由」换「开发便利」**的取舍。**依赖 Minja 会让编译依赖树变复杂**；**自建 7000 行换来的是「一个二进制、一个编译器」**。**llama.cpp 的整个产品定位都建立在「零依赖、随处可编译」之上**——**这个取舍是定位的直接推论**。

**架构推论：** 「PEG 替代正则」是**「用合适的工具解决嵌套结构」**的典范。**正则擅长「扁平匹配」，不擅长「嵌套结构」**；**PEG 天然支持递归**。**sglang 与 llama.cpp 在这个问题上的分歧（专用检测器 vs 通用引擎）说明「通用引擎 + 配置」与「一堆专用实现」各有代价**——**前者扩展成本低但每个厂商的表达力受限，后者表达力强但维护成本高**。

**架构推论：** 「能力位（`get_caps` / `support_enable_thinking`）」把「模板支持什么」变成可查询的事实。**这与 lmdeploy 的 `get_v4_attention_metadata_cls` 默认返回基类是同一模式**——**「能力用查询表达，不用类型分支表达」**。

**架构推论：** 「`was_explicit` 记录模板来源」体现**「区分『用户说的』与『系统猜的』」**。**猜错时的处理策略不同**——**用户明确指定的模板出错要报错，系统猜的模板出错可以退回默认**。**「来源信息影响错误处理策略」是所有配置系统都该记录的元数据**。

**架构推论：** 「ASR / TTS 共用消息结构」说明**「对话模板的本质是『把结构化输入渲染成模型能吃的序列』」**——**这个抽象比「聊天」宽**。**主核的多模态也有同样的泛化需求**——**「把不同模态的输入渲染成统一的序列」**。

对 agent 工程最直接的价值有五条。其一，**「模板变化直接决定前缀缓存命中」**：agent 的系统提示词拼接方式一变，缓存全失效。其二，**「简单格式不要走通用引擎」**：agent 的模板渲染要有快路径。其三，**「嵌套结构用 PEG 而非正则」**：agent 的工具调用参数解析该用递归下降而非正则。其四，**「能力位查询」**：agent 要能问「这个模型支持推理开关吗」。其五，**「模板来源要记录」**：agent 的模板错了，**要能区分是用户配错还是系统猜错**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `common/chat.cpp` | `common_chat_templates` | 模板集合与能力 |
| `common/chat.cpp` | `common_chat_templates_init` | 初始化模板集合 |
| `common/chat.cpp` | `common_chat_templates_apply` | 渲染总入口 |
| `common/chat.cpp` | `common_chat_templates_apply_jinja` | Jinja 渲染路径 |
| `common/chat.cpp` | `common_chat_templates_apply_legacy` | legacy 拼接路径 |
| `common/chat.cpp` | `common_chat_template_render` | 具体渲染 |
| `common/chat.cpp` | `common_chat_template_direct_apply` | 直接应用模板 |
| `common/chat.cpp` | `common_chat_try_specialized_template` | 尝试专用模板 |
| `common/chat.cpp` | `common_chat_templates_get_caps` | 模板能力查询 |
| `common/chat.cpp` | `common_chat_templates_support_enable_thinking` | 是否支持推理开关 |
| `common/chat.cpp` | `common_chat_templates_was_explicit` | 模板是显式指定还是推测 |
| `common/chat.cpp` | `common_chat_msgs_parse_oaicompat` | 解析 OpenAI 兼容消息 |
| `common/chat.cpp` | `common_chat_msgs_to_json_oaicompat` | 消息转回 JSON 兼容格式 |
| `common/chat.cpp` | `messages_inp_normalizer` | 消息输入的归一化器 |
| `common/chat.cpp` | `common_chat_tools_parse_oaicompat` | 解析工具定义 |
| `common/chat.cpp` | `common_chat_tool_choice_parse_oaicompat` | 解析 tool_choice |
| `common/chat.cpp` | `common_chat_peg_parse` | 用 PEG 解析模型输出 |
| `common/jinja/` | 独立 Jinja 引擎 | llama.cpp 自建的模板引擎 |

## 参考

- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)
- [llama.cpp 源码：common/chat.cpp](https://github.com/ggml-org/llama.cpp/blob/master/common/chat.cpp)
- [llama.cpp 文档：Jinja 引擎](https://github.com/ggml-org/llama.cpp/tree/master/common/jinja)
- [llama.cpp 文档：PEG 解析器](https://github.com/ggml-org/llama.cpp/blob/master/docs/development/parsing.md)

## 与主核 / AI 的关系

llama.cpp 的对话模板与主核（多模态数据库内核）在「**把结构化输入渲染成引擎能吃的序列**」这个问题上同构——**而主核其实已经做过同一件事，只是形态不同**。

**「消息 → 提示词」对应主核的「SQL → 执行计划」。** **两边都是「把用户写的结构化东西翻译成引擎内部的形式」**。**SQL 是声明式的、模板是命令式的**——**但翻译这一步的存在与职责完全一致**。

**「模板决定了什么能被缓存」在主核里有精确对应：「SQL 文本决定了 plan cache 的命中」。** **PostgreSQL 的 plan cache 键包含查询文本**，**改一个空格就可能让整个查询重新规划**；**llama.cpp 的前缀缓存键是渲染后的 token 序列**，**改模板的一个字符就可能让整段缓存失效**。**两边的结论一致：「用户写的东西会穿透到缓存层」**。

**「模板带条件分支」对应主核的「优化器有重写规则」。** **PostgreSQL 的 `query_tree_mutator` 里有一整套变换器（谓词下推、子查询上提、聚合合并…），每个都有前置条件**；**llama.cpp 的 Jinja 模板里有 `if tool_calls`、`if enable_thinking`、`if message.role == 'system'` 这类条件**。**「同一份输入在不同条件下走不同路径」是两边共同的复杂度来源**。

**「能力位查询」在主核里有非常成熟的对应：PostgreSQL 的 `server_version` 与特性探测。** **PG 用 `server_version` 与 `pg_proc` 的存在性来判断「这个特性支不支持」；**llama.cpp 用 `get_caps` / `support_enable_thinking` 判断「这个模板支不支持某个开关」**。**「能力用查询表达，不用版本号硬编码」是同一原则**。

**「来源信息影响错误处理」在主核里对应 `extension_control` 与「用户配置 vs 系统默认」的区分**——**PG 的 `ALTER DATABASE SET` 与 `ALTER SYSTEM SET` 的优先级规则正是「来源决定生效值」**。

**「PEG 替代正则」在主核里对应「SQL 解析器用递归下降而非正则」。** **PostgreSQL 的 `gram.y` 是 yacc 生成的 LALR 解析器**，**因为 SQL 的嵌套结构（子查询、表达式、CTE）用正则表达不了**。**llama.cpp 的 PEG 解析器做的是同一件事——**「解析嵌套结构要用递归的工具」**。

**但两边在「解析用户输入」这个方向上有一个尖锐对立。** **主核解析 SQL（严格语法、错误要报错、不能猜）；llama.cpp 解析模型输出（模型可能乱写、只能尽力猜、切不出就当普通文本）**。**「解析的输入是否可信」决定了解析器的设计原则完全不同**——**主核的解析器可以严格，推理的解析器必须宽容**。

**而有一处 llama.cpp 的设计值得主核借鉴：「自建模板引擎而不是依赖现成的」。** **主核若要在多种 SQL 方言间转换，同样需要一个方言引擎**——**而它现在的做法是分散在各处的特判**。**llama.cpp 的「Jinja + legacy 双路径 + 能力位 + 来源记录」是一套更完整的方言管理框架**。

对 agent 工程最直接的价值有五条。其一，**「模板变化直接决定前缀缓存命中」**：agent 的系统提示词拼接方式一变，缓存全失效。其二，**「简单格式不要走通用引擎」**：agent 的模板渲染要有快路径。其三，**「嵌套结构用 PEG 而非正则」**：agent 的工具调用参数解析该用递归下降而非正则。其四，**「能力位查询」**：agent 要能问「这个模型支持推理开关吗」。其五，**「模板来源要记录」**：agent 的模板错了，要能区分是用户配错还是系统猜错。
