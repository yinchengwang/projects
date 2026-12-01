---
project: qanything
feature: llm-chain
title: LLM 抽象与多轮问题改写
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/connector/llm/base/base.py
    symbols: [AnswerResult, BaseAnswer, generatorAnswer]
  - path: qanything_kernel/connector/llm/llm_for_openai_api.py
    symbols: [OpenAILLM, generatorAnswer]
  - path: qanything_kernel/core/chains/condense_q_chain.py
    symbols: [RewriteQuestionChain, condense_q_chain]
---
## 一句话职责

定义统一的 LLM 生成接口（流式/非流式、token 统计、历史管理），并把依赖聊天历史的追问改写成不依赖历史也能理解的独立问题。

## 机制是什么

**LLM 抽象层有两个文件**：`connector/llm/base/base.py`（33 行）定义 `AnswerResult`（一个「消息实体」：history / llm_output / prompt / total_tokens / completion_tokens / prompt_tokens）与抽象基类 `BaseAnswer`（docstring「上层业务包装器.用于结果生成统一api调用」）；`connector/llm/llm_for_openai_api.py`（200 行）的 `OpenAILLM` 是实际实现，并没有继承 `BaseAnswer`——**抽象基类与实际实现是脱节的**（`OpenAILLM` 只 `from ...base import AnswerResult`）。这是一个要注意的架构事实。

**`OpenAILLM` 的价值在于三件事**：一是把 OpenAI API 包装成 `async generator`，统一输出 `data: {...}` / `data: [DONE]` 的 SSE 风格；二是用 tiktoken 精确统计 token 并把余量乘 1.1 或 1.2；三是 `generatorAnswer` 负责把 history 转成 `{"role": "user"/"assistant"}` 消息序列并流式统计 completion/total tokens。

**问题改写 `RewriteQuestionChain`（47 行）**是独立的 LangChain 链：`condense_q_prompt | chat_model | StrOutputParser()`。系统提示词是一段很长的中文指令，核心是「生成一个不需要聊天历史就能理解的独立且语义完整的问题」，并明确「你的任务是生成独立问题，而不是直接回答新问题」。示例展示了「那后天呢？」→「北京后天出门需要带伞吗？」的代词还原。

**两层配合**：`local_doc_qa.get_knowledge_based_answer` 在有 history 时调用改写链，改写后的问题用于检索；若改写结果 `clear_string` 后与原问题相同，就仍用原问题。

## 怎么实现的

**`OpenAILLM.__init__` 的 tokenizer 回退：** 先 `tiktoken.encoding_for_model(model)`，失败就 `tiktoken.get_encoding("cl100k_base")` 并置 `self.use_cl100k_base = True`。`num_tokens_from_messages` 对 dict 消息每个 key 加 3（「role的开销」），对字符串直接编码；最后 `total_tokens *= 1.2 if use_cl100k_base else 1.1`，注释「保留一定余量，由于metadata信息的嵌入导致token比计算的会多一些」。

**`_call` 的流式生成：** `stream=True` 时遍历 `response`，把非 dict 的 event `model_dump()`，从 `event["choices"][0]['delta']['content']` 取增量，包装成 `yield "data: " + json.dumps({'answer': event_text}, ensure_ascii=False)`；`finally` 里 `yield f"data: [DONE]\n\n"`。**异常也包装成 answer 字段返回**（`delta = {'answer': f"{e}"}`），让错误对上层透明。

**`generatorAnswer` 的历史管理：** `if history is None or len(history) == 0: history = [[]] else: history.append([])`；对 `history[:-1]` 的每个 `[question, answer]` 交替生成 user/assistant 消息，最后 append 当前 prompt 作为 user 消息。流式过程中每次 `yield` 都更新 `history[-1] = [prompt, complete_answer]` 与 token 统计——**history 被引擎原地修改并随每个 chunk 返回**。

**`RewriteQuestionChain` 的确定性设置：** `ChatOpenAI(..., temperature=0, model_kwargs={"top_p": 0.01, "seed": 1234})`——**用 temperature=0 + 固定 seed 让改写尽量可复现**。提示词包含两条示例（一需改写、一不需改写），并明确「确保问题在重新构造前后语种保持一致 / 意思保持一致」「尽可能将代词替换为聊天历史中对应的具体的名词或实体引用」。

**`get_knowledge_based_answer` 里的防护：** 构造 `full_prompt` 后，若 `num_tokens_from_messages([full_prompt]) >= 4096 - 256`，就 `formatted_chat_history = formatted_chat_history[2:]` 从头丢弃最早一轮，循环直到符合要求——**保证改写链本身的输入不超过 4096 窗口**。改写调用本身 try/except，失败就退回原问题（`condense_question = query`）。

## 关键取舍

**源码事实：** `qanything_kernel/connector/llm/base/base.py`（33 行）定义 `AnswerResult` 与 `BaseAnswer(ABC)`，`generatorAnswer` 方法体是 `pass`；`OpenAILLM` 没有继承 `BaseAnswer`，只 import 了 `AnswerResult`；`llm_for_openai_api.py` 的 `num_tokens_from_messages` 最后 `total_tokens *= 1.1`（cl100k 时 1.2），注释「保留一定余量」；`_call` 的 `finally` 里 `yield f"data: [DONE]\n\n"`；`condense_q_chain.py` 用 `temperature=0, model_kwargs={"top_p": 0.01, "seed": 1234}`；`get_knowledge_based_answer` 里 `while custom_llm.num_tokens_from_messages([full_prompt]) >= 4096 - 256: formatted_chat_history = formatted_chat_history[2:]`。

**架构推论：** `BaseAnswer` 形同虚设——抽象基类与实际实现脱节，说明「统一 API 抽象」只完成了一半，接入新 LLM 没有真正的契约可依。

**架构推论：** token 乘 1.1/1.2 余量是实用的保守估计，但会让「token 预算裁剪」（d02 页）偏保守，牺牲召回换安全。

**架构推论：** 用固定 seed + temperature=0 追求可复现，但 `RewriteQuestionChain` 用的 `ChatOpenAI` 与问答用的 `OpenAILLM` 是两个独立客户端，配置可能不一致。

**架构推论：** 丢弃最早一轮对话用 `history[2:]`（按消息数而非按轮），隐含「每条历史恰好是 user+assistant 两条」的假设。

**而有一处主核明显更强：「接口契约要由类型强制而非约定」。** PG 的 catalog 用 `pg_proc.proargtypes` / `prorettype` 定义函数签名，调用时由系统检查；QAnything 的 `BaseAnswer.generatorAnswer` 是 `pass` 且 `OpenAILLM` 不继承它，**「统一 API」靠命名约定维持，没有强制力**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/connector/llm/base/base.py` | `AnswerResult` | 生成结果消息实体 |
| `qanything_kernel/connector/llm/base/base.py` | `BaseAnswer` | 抽象基类（`generatorAnswer` 为 pass） |
| `qanything_kernel/connector/llm/llm_for_openai_api.py` | `OpenAILLM` | OpenAI 客户端包装（200 行） |
| `qanything_kernel/connector/llm/llm_for_openai_api.py` | `generatorAnswer` | 历史转消息 + 流式 token 统计 |
| `qanything_kernel/core/chains/condense_q_chain.py` | `RewriteQuestionChain` | 多轮问题改写链 |
| `qanything_kernel/core/chains/condense_q_chain.py` | `condense_q_chain` | prompt | model | parser 组合 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：llm_for_openai_api.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/connector/llm/llm_for_openai_api.py)
- [LangChain LCEL 文档](https://python.langchain.com/docs/concepts/lcel/)
- [PostgreSQL pg_proc 系统表文档](https://www.postgresql.org/docs/current/catalog-pg-proc.html)

## 与主核 / AI 的关系

LLM 抽象与问题改写与主核在「**接口契约如何定义、会话状态如何维护**」这个问题上对照鲜明——而 PG 用系统表与事务语义给出了严格答案。

**「BaseAnswer 抽象基类」对应 PG 的 `pg_proc` 函数签名。** PG 的 `proargtypes`/`prorettype`/`prokind` 由系统强制，调用参数不匹配直接报错；QAnything 的 `BaseAnswer.generatorAnswer` 只有 `pass`，`OpenAILLM` 甚至不继承它，**契约靠命名巧合而非类型系统**。

**「history 原地修改」对应 PG 的会话状态与 `pg_stat_activity`。** PG 的会话状态由后端维护、可通过视图查询且有事务边界；QAnything 的 `history[-1] = [prompt, complete_answer]` 在流式过程中原地改列表，调用方与被调用方共享同一个可变对象，**没有隔离**。

**「token 估算乘余量」对应 PG 的 `EXPLAIN` 行数估算。** 都是「保守估计以留安全边界」，但 PG 能用 `ANALYZE` 更新统计信息收敛误差，QAnything 的 1.1/1.2 是静态系数。

**「丢弃历史用 history[2:]」对应 PG 的游标与 `FETCH`。** 按固定条数滑动隐含结构假设，PG 的游标位置由系统维护且支持滚动。

**而有一处主核明显更强：「契约缺失要能被静态发现」。** PG 的 `CREATE FUNCTION` 会校验参数类型、重载解析；QAnything 的「统一 API」在运行时才能发现某个 LLM 实现没遵守约定，**agent 接入新模型时缺乏编译期/启动期校验**。

对 agent 工程最直接的价值有五条。其一，**「抽象基类要有实际约束」**：不要留 `pass` 方法当摆设。其二，**「改写链要确定性」**：temperature=0 + seed 让追问改写可复现。其三，**「历史裁剪要按轮次而非按消息条数」**：避免破坏 user/assistant 配对。其四，**「token 统计要留余量」**：metadata 开销会超出估算。其五，**「流式结束时要有明确 DONE 信号」**：让 agent 知道输出边界。
