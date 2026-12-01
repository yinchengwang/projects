---
project: mem0
feature: reranker
title: 重排器与元数据过滤
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [_has_advanced_operators, RerankerFactory, PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS]
  - path: mem0/reranker/base.py
    symbols: [BaseReranker]
  - path: mem0/reranker/llm_reranker.py
    symbols: [LLMReranker, _extract_score]
---
## 一句话职责

在融合排序之后提供可选的二次重排，并把平台风格的元数据过滤算子（`eq/gt/in/AND/OR/NOT`）规范化成各向量库可理解的格式。

## 机制是什么

**重排是「可选第五件」**：`Memory.__init__` 只在 `config.reranker` 非空时创建 `self.reranker`；`search(rerank=True)` 时调用，失败只告警、保留原结果——**重排失败不影响召回可用性**。

`BaseReranker`（`mem0/reranker/base.py`，20 行）只有一个抽象方法 `rerank(query, documents, top_k)`。实现有五家：Cohere、HuggingFace、SentenceTransformer、ZeroEntropy、LLMReranker，全部由 `RerankerFactory` 按 provider 字符串注册创建。

**LLMReranker 是最有代表性的一版**（`reranker/llm_reranker.py`）：逐条文档调 LLM 打分，用 `_extract_score` 从自由文本里抠出 0–1 分数：

> Prefer a decimal, fall back to an integer, then clamp: out-of-range outputs like "2.0"/"5" become 1.0 instead of being mis-parsed into a stray 0/1 digit.

正则 `r'-?\d+\.\d+'` 优先、整数其次、`min(max(score,0.0),1.0)` 截断、无匹配返回 0.5——**对模型输出的不确定性做防御性归一化**。提示词注入防护也做了：查询与文档各截 `_MAX_INPUT_LEN`，作为独立 user message 发送，避免文档内容覆盖 system 指令。

**元数据过滤是另一条支路**：`search()` 的 docstring 列出十一种算子（eq/ne/in/nin/gt/gte/lt/lte/contains/icontains/`*` 通配符）加 AND/OR/NOT 三种逻辑组合。`_has_advanced_operators` 先检测，`_process_metadata_filters` 再转换。

## 怎么实现的

**`_process_metadata_filters`（1538–1613 行）的转换规则**：

- 简单相等 `{"key":"value"}` → 原样；
- 通配符 `{"key":"*"}` → `{"key":"*"}`；
- 操作符经 `operator_map`（`eq→eq`、`gt→gt`...）映射，未知操作符抛 `ValueError("Unsupported metadata filter operator: ...")`；
- `AND` 合并多个条件，对同一 key 的嵌套 operator dict 做深合并（`target[key].update(value)`）；
- `OR` / `NOT` 转成 `$or` / `$not` 列表交给向量库自行实现。

**`search()` 里还有一层清理**（1481–1489 行）：转换后把原始的逻辑键与已被重处理的 operator dict 从 `effective_filters` 中 pop 掉，避免双重过滤。

**性能提示是横切关注点**：`search()` 用 `time.perf_counter()` 计时，超过 `PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS` 就调 `display_performance_slow_query_notice`（1525–1533 行）。阈值常量从 `memory/notices.py` 导入——**慢查询提示与首用提示、规模提示共享一套配额采样机制**（见 E 组）。

## 关键取舍

**源码事实：** `mem0/reranker/base.py`（20 行）的 `BaseReranker.rerank` 是唯一抽象方法；`mem0/reranker/llm_reranker.py` 94–105 行 `_extract_score` 用小数优先正则 + 0–1 clamp + 0.5 兜底，136–147 行注释说明截断输入并「send as separate system/user messages so instructions cannot be overridden by user data」。`mem0/memory/main.py` 1513–1519 行重排失败 `logger.warning` 后保留原结果；1538–1613 行 `_process_metadata_filters` 用 `operator_map` 映射十一种算子、AND 深合并、OR/NOT 转 `$or`/`$not`；1569–1570 行未知操作符抛 ValueError。1525–1533 行用 `PERFORMANCE_SLOW_QUERY_THRESHOLD_SECONDS` 做慢查询提示。

**架构推论：** 「重排失败降级」把增强能力放在可选层，**不影响主召回路径的可用性**。

**架构推论：** 「自由文本打分 + clamp」是 LLM 作为评分器的务实做法，**但 0.5 兜底会引入噪声分**。

**架构推论：** 「过滤算子规范化到通用格式」把平台语义与存储语义解耦，**但 `$or`/`$not` 依赖各后端自行实现**。

**架构推论：** 「未知操作符抛错」比静默忽略好——**过滤语义错误必须让用户知道**。

**而有一处主核明显更强：** 主核的谓词下推接口 `spi/pushdown.h` 与 `graph_am_push.c` 把过滤下推到索引层并区分「真下推/自滤」；mem0 的过滤转换只是格式映射，**无法知道哪个后端真正下推、哪个在客户端过滤**——执行计划透明度不足。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/reranker/base.py` | `BaseReranker` | 重排抽象（20 行） |
| `mem0/reranker/llm_reranker.py` | `LLMReranker` / `_extract_score` | LLM 打分与 clamp |
| `mem0/memory/main.py` | `_process_metadata_filters` | 十一种算子规范化（1538 行） |
| `mem0/memory/main.py` | `_has_advanced_operators` | 高级过滤探测（1615 行） |

## 参考

- [Mem0 源码：mem0/reranker](https://github.com/mem0ai/mem0/tree/main/mem0/reranker)
- [Cohere Rerank API 文档](https://docs.cohere.com/docs/reranking)
- [PostgreSQL 谓词下推相关文档](https://www.postgresql.org/docs/current/indexes.html)

## 与主核 / AI 的关系

重排与过滤与主核的执行器层在「增强能力如何可选叠加」这一问题上同构。

**其一，可选层降级。** 重排失败保留原结果，对应主核优化器 fallback 到顺序扫描——**增强失败不能破坏主路径**。

**其二，过滤格式规范化。** `operator_map` 对应主核 `spi/pushdown.h` 的谓词表示——**平台语义与存储语义要有转换层**。

**其三，未知操作符报错。** 对应主核 SQLSTATE 精确错误码——**语义错误不能静默忽略**。

**其四，提示词注入防护。** 截断输入 + system/user 分离对应主核参数化查询防注入——**用户数据不能覆盖指令**。

**其五，下推透明度差距。** 主核 `graph_am_push.c` 区分真下推与自滤；mem0 的 `$or`/`$not` 只是格式转换，**不知道哪个后端真正下推**。

**而有一处主核明显更强：** 主核 `EXPLAIN` 显示哪些谓词被下推到索引；mem0 无法回答「这个过滤是在向量库执行还是 Python 里执行」——**过滤执行位置是 agent 检索可观测性的盲区**。

对 agent 工程的五条启示。其一，**增强能力做成可选层**。其二，**过滤算子要有统一中间表示**。其三，**未知语义要报错**。其四，**LLM 打分要做防御性 clamp**。其五，**用户输入与系统指令分离**：agent 的检索增强也要防提示词注入。
