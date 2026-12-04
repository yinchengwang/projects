---
project: flashrag
feature: prompt
page_type: feature
schema_version: 1
title: 提示模板
refs:
  - path: ./flashrag/prompt/base_prompt.py
    symbols: [PromptTemplate]
---
## 一句话职责

`PromptTemplate`（`base_prompt.py`，231 行）负责把"问题 + 检索结果"拼成一段可以送进生成器的文本或消息列表，并在超长时按 token 预算截断；它**不负责调用模型、不负责检索**。类级字段已经说明了它的契约：`placeholders = ["reference", "question"]` 是两个必须能被填充的占位符；`base_system_prompt` 的原文是 `"Answer the question based on the given document.Only give me the answer and do not output any other words.\nThe following are given documents.\n\n{reference}"`（注意两句之间**没有空格**，这是源码原样）；`base_user_prompt` 是 `"Question: {question}"`。构造时它先判断 `self.is_openai = config["framework"] == "openai"`，再读 `max_input_len = config['generator_max_input_len']`；非 openai 时还要从 `config["generator_model_path"]` 加载 `AutoConfig`，用 `model_config._name_or_path.lower()` 判断模型族：`"chat" in model_name or "instruct" in model_name or config['is_reasoning']` 三者之一成立就置 `self.is_chat = True`。这段判断决定后面拼成"消息列表"还是"纯文本"，是模板层最关键的开关。它还保留了被注释掉的 `# self._check_placeholder()`，说明占位符校验曾经启用过、后来因为参考为空这一场景被关掉——`_check_placeholder()` 里仍然留着 `if not flag and holder != "reference": assert False` 的逻辑，唯独放过 `reference`。

职责边界非常清晰：它不调用模型、不访问索引，也不决定检索多少个文档；它只做"格式化 + 预算控制"两件事。输入可以是"问题 + 检索结果"这样的结构化参数，也可以是已经拼好的 `messages` 对话列表或裸字符串；输出是 OpenAI 风格的消息列表，或本地模型 chat template 展开后的纯文本。所有路径最终都要过 `truncate_prompt()`，因此"不超 `generator_max_input_len`"是这一层保证的硬约束。它与上下游的耦合点只有三处：`config["generator_max_input_len"]` 与 `config["generator_model_path"]` 决定tokenizer与模型族，`format_reference()` 的 `Doc {idx+1}(Title: ...) ...` 约定与 refiner 共享，以及 `get_string()` 的 `previous_gen` 参数为多轮/自回归实验留出续写钩子。除此之外它不持有任何状态（除懒加载的 tokenizer 与一次性判断出的 is_openai / is_chat），因此同一个模板实例可以被整批样本复用——`SequentialPipeline` 正是这样用的：逐条调 `get_string(question=q, retrieval_result=r)`，得到列表后一次性交给生成器。这种"无状态模板 + 批量生成"的组合是 RAG 工程里最经济的形态，代价是模板必须自己处理所有分支（chat / 非 chat / 截断 / example 预算），类体积因此膨胀到 231 行。

## 机制是什么

提示模板的机制由**三种输入形态 × 两种输出形态 × 一次截断**构成。

输入形态有三种：结构化参数（`question` + `retrieval_result` / `formatted_reference` + 可选 `previous_gen`），`messages`（对话历史），以及 `messages` 是字符串的裸文本。输出形态有两种：OpenAI 风格的 `[{"role": ..., "content": ...}]` 列表，或不支持 chat template 时的 `"\n\n".join(...)` 纯文本。截断则按 `is_openai` 与 `enable_chat` 分成三条不同算法。

`get_string()` 是最重要的入口，签名是 `get_string(self, question=None, retrieval_result=None, formatted_reference=None, previous_gen=None, messages=None, **params)`。`messages is not None` 时它有三条早退分支：若是 `str` 直接 `truncate_prompt(messages)`；若是 `is_chat and enable_chat` 且 `is_openai` 又直接截断；若是 `is_chat and enable_chat` 但不是 openai，则 `apply_chat_template(messages, tokenize=False, add_generation_prompt=True)` 后再截断；否则（不是 chat 模型）用 `"\n\n".join([message['content'] for message in messages if message['content']])`——**注意这里过滤了空 content**。

走结构化参数时，先看 `formatted_reference is None`：为真且 `retrieval_result is not None` 就调 `format_reference(retrieval_result)`，否则用空字符串。然后 `input_params = {"question": question, "reference": formatted_reference}` 并 `update(**params)`——所以调用方可以传 `examplars` 这类额外占位符。接着 `system_prompt = self.system_prompt.format(**input_params)` 与 `user_prompt = self.user_prompt.format(**input_params)`。组装时若 `is_chat and enable_chat`：构造 `input = []`，`system_prompt != ""` 就 append `{"role": "system", "content": ...}`，`user_prompt != ""` 就 append `{"role": "user", ...}`，然后非 openai 时 `try: input = apply_chat_template(...) except: print("Warning: the generator tokenizer not support `apply_chat_template`")` 并退化成 `system_prompt + '\n\n' + user_prompt`——**这是一个真实的降级路径**，兜住了老 tokenizer 没有 chat template 的情况。非 chat 时则 `"\n\n".join([prompt for prompt in [system_prompt, user_prompt] if prompt != ""])`。

`previous_gen` 是"多轮/自回归式续写"的钩子：只要它非 `None` 且不属于 `["", " "]`，openai+chat 时 append `{"role": 'assistant', 'content': previous_gen}`，openai 非 chat 时 `input += f'<|endoftext|>{previous_gen}'`，其他情况 `input += previous_gen` 直接字符串拼接。

`format_reference()` 是文档序列化的唯一实现点：遍历 `retrieval_result`，`content = doc_item["contents"]`，`title = content.split("\n")[0]`，`text = "\n".join(content.split("\n")[1:])`；若构造时给了 `reference_template` 就 `self.reference_template.format(idx=idx, title=title, text=text)`，否则用 `f"Doc {idx+1}(Title: {title}) {text}\n"`。**"第一行是标题、其余是正文"这条约定是全项目共享的文档格式**，`refiner.py` 里的两份 `format_reference` 与这里逐字同构。

`get_string_with_varying_examplars()` 是一个二级预算控制器：它要在 `max_length`（默认 2048）的 token 预算里尽量塞进 example。实现是一个两层循环——外层 `while len(examplars) > 0`，内层 `for num in range(len(examplars), 0, -1)` 生成 `"\n\n".join(examplars[:num])` 的候选提示并用 `len(self._get_tokenizer().encode(possible_prompt)) <= max_length` 判断；内层全试失败就 `examplars = examplars[1:]`（丢弃第一个 example 重试），直到成功或耗尽。最后再调用一次 `get_string(... examplars="\n\n".join(final_examplars[:num]) ...)` 生成最终提示。**这个循环的复杂度是 O(n²) 次 tokenize**，是研究工具包里可接受的暴力解。

## 怎么实现的

`truncate_prompt()` 的三条算法思路完全不同，这是模板层最值得细读的部分。

OpenAI + chat 分支假定 `prompt` 是 `list`（`assert isinstance(prompt, list)`），用 `total_tokens = 0` 累加，逐条 `encoded_message = self._get_tokenizer().encode(role_content)`；若 `total_tokens + len(encoded_message) <= self.max_input_len` 就保留并累加，否则打印 `"The input text length is greater than the maximum length (... > ...) and has been truncated!"`，算出 `remaining_tokens = self.max_input_len - total_tokens`，`decode(encoded_message[:remaining_tokens])` 截断这最后一条消息并用 `{**message, "content": truncated_message}` 保留原 role，然后 `break`。**注意它保留的是消息头（`{**message}`），因此 role 信息不丢**，这是与纯文本截断的关键差别。

OpenAI 非 chat 分支假定 `prompt` 是 `str`，用 `encode(prompt, allowed_special={'<|endoftext|>'})`——**`allowed_special` 是必需的**，否则遇到 `<|endoftext|>` 会抛异常。若超长，取 `half = int(self.max_input_len / 2)`，返回 `decode(tokenized_prompt[:half]) + decode(tokenized_prompt[-half:])`——**"头一半 + 尾一半"保留**，即保留开头指令与结尾问题，砍掉中间的参考文档。这是"两头都要保"的经典策略。

本地模型分支（非 openai）同样是"头一半 + 尾一半"，但有两处细微差异：`half = int(self.max_input_len / 2) - 20`（**多留 20 个 token 的余量**，因为没有 chat template 的特殊 token 预留），并且解码时传 `skip_special_tokens=True`。它还用一个 `try/except` 兜住 tokenizer 返回形态差异：先试 `encode(...).input_ids[0]`，异常则试 `encode(...)[0]`——因为不同 transformers 版本的 `BatchEncoding` 行为不一致。

`_get_tokenizer()` 有懒加载与兜底：`self.tokenizer` 为 `None` 时才构造；openai 时先试 `tiktoken.encoding_for_model(self.config['generator_model'])`，异常则 `print("Error: ", e)` 加 `warnings.warn("This model is not supported by tiktoken. Use gpt-3.5-turbo instead.")` 再退回 `tiktoken.encoding_for_model('gpt-3.5-turbo')`；非 openai 时 `AutoTokenizer.from_pretrained(self.generator_path, trust_remote_code=True)`。**注意 `__init__` 里已经把 `self.tokenizer = None` 显式设过**，这保证 `_get_tokenizer()` 的懒加载判断不会因为 `__getattr__` 之类的副作用出错。

`constructor` 的默认模板选择有一处容易忽略的行为：`if len(system_prompt) == 0 and len(user_prompt) == 0:` 才用 `base_system_prompt` / `base_user_prompt`。也就是说**只给 user_prompt 不给 system_prompt 时，system 会保持空字符串**，`get_string` 里 `if system_prompt != ""` 也不会加入 system 消息。这允许"零样本、无系统提示"的配置（`ConditionalPipeline` 里的 `zero_shot_templete` 就显式给了两段，而 `AdaptivePipeline` 的 `norag_templete` 同样）。

`enable_chat` 的赋值顺序有一处真实的覆盖：构造参数里先 `if not self.is_openai: ... else: self.is_chat = True; self.enable_chat = True`，然后后面又无条件执行 `self.enable_chat = enable_chat`。因此**openai 分支里那次 `self.enable_chat = True` 会被参数默认值 `True` 覆盖**——正常情况下看不出差别，但若调用方传 `enable_chat=False`，openai 的强制 `True` 就失效了。

`get_string_with_varying_examplars()` 的最后一处细节：所有候选都失败时 `final_examplars = []`，但随后仍执行 `"\n\n".join(final_examplars[:num])`——此时 `num` 是内层循环残留值，切片空列表仍得 `""`，因此不会报错。这是"变量残留但无害"的真实写法。

与模板配套的还有 `flashrag/prompt/__init__.py` 导出的其他模板（`mm_prompt.py` 139 行处理多模态图文消息，`coRAG_prompt.py` 62 行、`selfask_examplars.py` 106 行、`trace_examplars.py` 4002 行的示例库），它们都建立在 `PromptTemplate` 的同一条契约上：占位符 `{reference}` / `{question}`、`format_reference` 的文档格式、`truncate_prompt` 的预算控制。

## 关键取舍

**源码事实：** `flashrag/prompt/base_prompt.py`（231 行）定义 `class PromptTemplate`；类字段 `placeholders = ["reference", "question"]`、`base_system_prompt = ("Answer the question based on the given document.""Only give me the answer and do not output any other words.""\nThe following are given documents.\n\n{reference}")`（三句字符串**字面相邻拼接，前两句之间无空格**）、`base_user_prompt = "Question: {question}"`；`__init__`（14–38 行）判 `is_openai = config["framework"] == "openai"`，非 openai 时用 `model_config._name_or_path.lower()` 与 `"chat"/"instruct"/config['is_reasoning']` 判 `is_chat`，仅当 `len(system_prompt) == 0 and len(user_prompt) == 0` 才用默认模板，末尾无条件 `self.enable_chat = enable_chat`（覆盖了 openai 分支刚设的 `True`）；`_check_placeholder()`（54–64 行）里 `if not flag and holder != "reference": assert False`，且方法调用在 `__init__` 中被注释掉；`truncate_prompt`（66–109 行）三条算法：openai+chat 逐条累加并 `{**message, "content": truncated_message}` 保留 role，openai 非 chat 用 `allowed_special={'<|endoftext|>'}` 且头尾各半，本地模型 `half = int(self.max_input_len / 2) - 20` 且 `skip_special_tokens=True`；`get_string`（113–168 行）里 `apply_chat_template` 失败时 `print("Warning: the generator tokenizer not support `apply_chat_template`")` 并退化为 `system_prompt + '\n\n' + user_prompt`；`format_reference`（220–231 行）默认格式 `f"Doc {idx+1}(Title: {title}) {text}\n"`；`get_string_with_varying_examplars`（170–218 行）docstring「Select the maximum number of examplars that can be placed in the prompt」，内层从 `len(examplars)` 递减试探，失败则 `examplars = examplars[1:]`。

**架构推论：** "三条截断算法"分别对应三种真实约束（消息列表的 role 结构、OpenAI 的 `<|endoftext|>` 特殊 token、本地 tokenizer 的版本差异），是必要复杂度而非冗余；但三份 `half` 计算规则不一致，说明"留多少余量"没有统一定义。

**架构推论：** "头尾各半截断"优先保住开头指令与结尾问题、砍中间参考，是 RAG 场景下的正确取舍——**但代价是丢掉的很可能正是最相关的中间段落**。

**架构推论：** "只给 user_prompt 时 system 保持为空"让模板可以表达"无系统提示"，但也意味着"忘了写 system"会静默产出与预期不同的提示，而不是报错。

**架构推论：** "`enable_chat` 赋值顺序导致 openai 强制无效"是一个真实的逻辑瑕疵：代码意图显然是"openai 一律 chat"，实际行为是"openai 也听参数"。这类"意图与实现不一致"在阅读时极容易误判。

**而有一处主核明显更强：**「截断与投影要有精确边界」。 PostgreSQL 的 `toast` 与 `varlena` 处理超长值时按页边界与压缩策略精确切分，`pg_column_size` 能报告压缩前/后大小，`SUBSTRING` 按字符边界而非字节；FlashRAG 的 `truncate_prompt` 按 token 数切但**不报告截掉了哪部分**、也不保证截断后提示仍是合法结构（比如头尾各半可能把 `<|endoftext|>` 或 XML 标签切成半截）。主核在边界与完整性上的纪律明显更强。

对 agent 工程最直接的五条启示。其一，**截断策略要按形态分派**，消息列表与纯文本不能共用一套。其二，**保留结构信息**（role、标签）比保留文本更重要。其三，**头尾各半要配合"谁最可能被丢"的评估**，RAG 场景尤其要小心丢掉关键证据。其四，**默认模板触发条件要显式**，"两个都空才用默认"容易被误读。其五，**意图与实现要对齐**，赋值顺序造成的覆盖必须清理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `./flashrag/prompt/base_prompt.py` | `PromptTemplate` | 提示模板主体（231 行） |
| `./flashrag/prompt/base_prompt.py` | `base_system_prompt` / `base_user_prompt` | 默认系统与用户模板（`{reference}` / `{question}`） |
| `./flashrag/prompt/base_prompt.py` | `_get_tokenizer` | tiktoken / HF tokenizer 懒加载与兜底 |
| `./flashrag/prompt/base_prompt.py` | `truncate_prompt` | 三条截断算法（消息 / OpenAI 文本 / 本地模型） |
| `./flashrag/prompt/base_prompt.py` | `get_string` | 主入口：结构化参数与 messages 两路 |
| `./flashrag/prompt/base_prompt.py` | `get_string_with_varying_examplars` | 按 token 预算贪心塞 example |
| `./flashrag/prompt/base_prompt.py` | `format_reference` | `Doc {idx+1}(Title: ...) ...` 文档序列化 |

## 参考

- [FlashRAG 源码仓库](https://github.com/RUC-NLPIR/FlashRAG)
- [FlashRAG 提示模板源码](https://github.com/RUC-NLPIR/FlashRAG/blob/main/flashrag/prompt/base_prompt.py)
- [HuggingFace chat template 文档](https://huggingface.co/docs/transformers/chat_templating)
- [tiktoken 文档](https://github.com/openai/tiktoken)

## 与主核 / AI 的关系

提示模板要解决的是"把结构化输入投影成一段有预算上限的文本"。主核（`engine/db/`）在类型投影、变长值存储与长度控制上有更精确的机制，对照能看出"文本拼接"与"结构化投影"的差距。

**其一，占位符替换对应 PG 的表达式求值。** `self.system_prompt.format(**input_params)` 把 `{question}` / `{reference}` 填成实际值，与 PG 对投影列做表达式求值同构。PG 的表达式类型在解析阶段就检查（缺列直接报错），FlashRAG 用 `str.format` 遇到缺键才抛 `KeyError`。

**其二，头尾各半截断对应 TOAST 的外置与压缩。** 超长参考被砍掉中间，与 PG 把大值外置到 TOAST 表并保留指针同构——都是"主行里只放能放下的部分"。PG 有 `pg_column_size` 报告压缩前后大小，FlashRAG 只在超长时打印一行警告，不报告丢了多少。

**其三，`enable_chat` 的模式切换对应 PG 的格式协商（文本/二进制协议）。** openai 走消息列表、本地模型走 chat template、老 tokenizer 退化成纯文本，与 PG 前端协议在文本/二进制之间切换同构；PG 的协议选择是显式的连接参数与 `PQsetClientEncoding`，FlashRAG 的选择藏在模型名子串里。

**其四，贪心塞 example 对应 PG 的 `work_mem` 预算。** `get_string_with_varying_examplars` 从多到少试 example 直到不超 `max_length`，与 PG 在 `work_mem` 内决定能否用 hash join / 是否落盘同构——都是"预算内选最大可行计划"。PG 会在 `EXPLAIN` 里标出是否 spill，FlashRAG 不做任何记录。

**其五，文档序列化格式对应 PG 的行格式（tuple descriptor）。** `format_reference` 用"第一行是 title、其余是 text"的约定，与 PG 用 `pg_attribute` 定义每列位置与类型同构。PG 的格式在 catalog 里唯一定义、所有算子共享；FlashRAG 的格式在 `base_prompt.py` 与 `refiner.py` 中各写一份。

对 agent 工程最直接的价值有五条。其一，**投影要有显式 schema**，别靠"第一行是标题"这种隐式约定。其二，**截断要报告丢了什么**，agent 需要知道证据是否被截。其三，**格式协商要显式化**，模式选择不该藏在名字子串里。其四，**预算内选择要可解释**，agent 拼上下文时最好记录"为什么只放了 3 个示例"。其五，**结构信息（role/标签）优先保留**，纯文本退化会损失语义分层。
