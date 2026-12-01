---
project: flashrank
feature: listwise-inference
title: Listwise LLM 提示词与回填
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [_get_prefix_prompt, _get_postfix_prompt, llm_model, create_chat_completion, result_map]
---
## 一句话职责

用 RankGPT 风格的提示词让 GGUF 大模型直接输出编号排序，再按编号把原始 passage 回填成结果列表。

## 机制是什么

**`rerank` 的 LLM 分支（第 190–218 行）由 `if self.llm_model is not None` 触发**，入口日志是「Running listwise ranking..」。**这条路径完全不同的思路：不做逐对打分，而是把所有 passage 一次性展示给 LLM，让它直接给出全局排序**。

**提示词由三部分组成，前两部分来自 `_get_prefix_prompt`（第 156–167 行）：**

```python
return [
    {"role": "system", "content": "You are RankGPT, an intelligent assistant that can rank passages based on their relevancy to the query."},
    {"role": "user", "content": f"I will provide you with {num} passages, each indicated by number identifier []. \nRank the passages based on their relevance to query: {query}."},
    {"role": "assistant", "content": "Okay, please provide the passages."},
]
```

**这是 RankGPT 的经典角色编排**：system 设定「你是 RankGPT」；user 说明「我会给 {num} 个编号 passage，请按与 query 的相关性排序」；**assistant 先回一句「Okay, please provide the passages.」——用 few-shot 对话结构引导模型进入「等待列表」的状态**。注意 system 提示词里的 `RankGPT` 是**直接沿用的专有名词**，说明这套提示词来自 RankGPT 论文的实现。

**中间是逐条 passage 消息（第 196–211 行）：**

```python
result_map = {}
for rank, passage in enumerate(passages):
    messages.append({"role": "user", "content": f"[{rank + 1}] {passage['text']}"})
    messages.append({"role": "assistant", "content": f"Received passage [{rank + 1}]."})
    result_map[rank + 1] = passage
```

**每个 passage 编号从 1 开始**（`rank + 1`），`[n] text` 作为 user 消息，**assistant 再确认一次「Received passage [n].」**。同时用 `result_map[rank + 1] = passage` 建立编号到原始 passage 的映射——**LLM 只处理编号，真实数据在回填时用**。

**后缀来自 `_get_postfix_prompt`（第 169–174 行）：**

```python
example_ordering = "[2] > [1]"
return {
    "role": "user",
    "content": f"Search Query: {query}.\nRank the {num} passages above based on their relevance ... "
               f"The output format should be [] > [], e.g., {example_ordering}, "
               "Only respond with the ranking results, do not say any word or explain."
}
```

**`example_ordering = "[2] > [1]"` 给了一个输出格式的例子**；结尾强调「Only respond with the ranking results, do not say any word or explain.」——**用提示词约束输出格式，方便后面解析**。

## 怎么实现的

**调用 LLM（第 214 行）：**

```python
raw_ranks = self.llm_model.create_chat_completion(messages)
```

**`create_chat_completion` 是 llama-cpp-python 的 API**，返回 OpenAI 风格的 dict（`choices[0]["message"]["content"]`）。**前面拼好的 messages 列表（system/user/assistant 交替）整体传入**。

**解析与回填（第 215–218 行）：**

```python
results = []
for rank in raw_ranks["choices"][0]["message"]["content"].split(" > "):
    results.append(result_map[int(rank.strip("[]"))])
return results
```

**按 `" > "` 切分 LLM 输出**（与提示词里的格式示例 `[2] > [1]` 对应），每段用 `rank.strip("[]")` 去掉方括号，再 `int()` 转成编号，从 `result_map` 取回原始 passage dict。**返回值是重新排列的 passage 列表，不是原地 sort**——这与 pairwise 分支不同。

**没有分数。** listwise 分支只返回排序后的 passage，**不写 `score` 字段**。README 的输出示例是 pairwise 模型的（带 score），listwise 路径的产物就是纯排序列表。

**没有输出校验。** `int(rank.strip("[]"))` 若 LLM 输出了非法格式（如「[3] and [1]」），`int()` 会抛 `ValueError`；若输出漏了某个编号，`result_map` 里对应的 passage 就不会出现在结果里。**README 也承认 rank_zephyr 一次只支持约 20 个 passage，滑动窗口尚未实现**——这是上下文窗口的现实约束。

**`num_of_passages = len(passages)` 被同时用于前缀与后缀提示词**，让 LLM 明确知道要排多少项。**`result_map` 用普通 dict 而非 OrderedDict**——Python 3.7+ 保序，但从 LLM 输出顺序决定结果，map 本身只用于查找。

## 关键取舍

**源码事实：** `flashrank/Ranker.py` 的 listwise 分支（190–218 行）由 `if self.llm_model is not None` 触发；`_get_prefix_prompt`（156–167 行）返回 system「You are RankGPT...」/ user「I will provide you with {num} passages...」/ assistant「Okay, please provide the passages.」三条消息；每个 passage 发 user `[n] text` + assistant `Received passage [n].` 并写 `result_map[n]`；`_get_postfix_prompt`（169–174 行）用 `example_ordering = "[2] > [1]"` 示范并以「Only respond with the ranking results...」约束格式；解析用 `create_chat_completion(messages)` 后 `content.split(" > ")` + `int(rank.strip("[]"))` + `result_map[...]`。

**架构推论：** 「RankGPT 式角色编排」用对话结构引导模型，比单条 prompt 更稳。

**架构推论：** 「编号 + result_map 间接寻址」让 LLM 只处理轻量标识，原始 passage 不被改写。

**架构推论：** 「格式示例 + 禁止解释」把解析建立在提示词约束上，省去复杂 parser。

**架构推论：** 「无输出校验」让非法/漏号输出直接异常或丢结果，生产环境需加防御。

**架构推论：** 「listwise 不写 score」让两条路径的返回类型不完全一致（pairwise 带 score，listwise 不带）。

**而有一处主核明显更强：** 主核的 `COPY` 与 `ORDER BY` 在乱序、重复键、NULL 等边界都有明确定义并由执行器保证；flashrank 的 listwise 排序**完全依赖 LLM 遵守提示词**，没有完整性校验，**漏号或格式偏差会静默产生错误结果**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `_get_prefix_prompt` | 构造 system/user/assistant 前缀消息 |
| `flashrank/Ranker.py` | `_get_postfix_prompt` | 构造排序指令后缀消息 |
| `flashrank/Ranker.py` | `llm_model` | GGUF LLM 实例 |
| `flashrank/Ranker.py` | `create_chat_completion` | LLM 调用 |
| `flashrank/Ranker.py` | `result_map` | 编号→passage 映射 |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [RankGPT / LLM 列表重排论文（arXiv:2304.09538）](https://arxiv.org/abs/2304.09538)

## 与主核 / AI 的关系

**前缀消息 + 编号 passage + 后缀指令，对应主核的 `COPY` 数据 + `ORDER BY` 指令的组合。** PG 把「数据」（tuple）与「操作」（SQL 语义）分开表达；flashrank 把 passage 编号列表与排序指令分开成消息，**让 LLM 在自然语言层面执行「ORDER BY relevance」**。差别是：PG 的排序由 B-tree/Tuplesort 保证确定性，LLM 输出是概率性的，**可能漏号、重复或乱序**。

**`result_map[int(rank.strip("[]"))]` 对应主核的 `ctid` / TID 扫描。** PG 用 `ctid` 从堆表中按物理地址取 tuple；flashrank 用编号从 `result_map` 取 passage。**都是「间接寻址」**——LLM/执行器只输出编号，真实数据通过映射取回。但 flashrank 没有 `int()` 失败保护，LLM 输出非法编号会直接抛 `ValueError`。

**`n_ctx=max_length` 对应主核的 `work_mem` / Tuplesort 内存上限。** PG 的排序超过 `work_mem` 会 spill 到临时文件；flashrank 的 listwise 把全部 passage 塞进一个上下文，**超过 `n_ctx` 就截断或失败，没有 spill 机制**。README 也承认 rank_zephyr 只支持约 20 个 passage，「sliding window 尚未实现」。

**「LLM 输出即结果」对应主核的 `EXECUTE` 直接返回而不做二次校验。** PG 信任执行计划的正确性；flashrank 信任 LLM 的格式输出——`split(" > ")` 后逐个 `int()`，**没有校验输出是否包含全部编号**。这是「把正确性托付给提示词」的典型轻量做法。

对 agent 工程最直接的价值有五条。其一，**复杂排序可外包给 LLM**：当交叉编码模型不够用时，listwise 是有效补充。其二，**提示词要分层**：system 定角色、user 给任务、assistant 确认、postfix 定格式。其三，**用编号映射回原始对象**：让模型只处理轻量标识，数据仍在本地。其四，**解析失败要有兜底**：当前 `int()` 无保护，生产环境应加校验。其五，**上下文窗口是硬约束**：passage 数量受 `n_ctx` 限制，需要滑动窗口时要自己实现。
