---
project: verba
feature: window-retriever
title: 窗口检索器
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/retriever/WindowRetriever.py
    symbols: [WindowRetriever]
---
## 一句话职责

做混合检索后按文档分组，只对高分 chunk 扩展「相邻窗口」，并把分数归一化后决定窗口范围。

## 机制是什么

**这是 Verba 唯一的 Retriever，但机制不简单**——**它实现了「窗口检索」**：

1. **混合检索**：**`weaviate_manager.hybrid_chunks(...)`**；
2. **按文档分组**：**`doc_map[doc_uuid]`**，**把同一文档的 chunk 聚在一起**；
3. **分数归一化**：**`(value - min) / (max - min)`**；
4. **按阈值筛选**：**只有 `normalized_score >= window_threshold` 的 chunk 才扩展窗口**；
5. **窗口生成**：**`generate_window_list(chunk_id, window)` 给出 `chunk_id ± window` 的相邻 id**。

**「按阈值只对高分 chunk 扩展」是关键优化**——**不是所有检索结果都拉邻居**，**避免上下文爆炸**。**Threshold 默认 80（1-100）**。

**第二个要点是「Limit Mode 两种模式」**：**`Autocut`（自动决定取几个）与 `Fixed`（固定数量）**。**「动态 vs 固定」的取舍交给用户**。

## 怎么实现的

**`WindowRetriever` 的配置**：

```python
self.config["Search Mode"] = InputConfig(value="Hybrid Search", values=["Hybrid Search"])
self.config["Limit Mode"] = InputConfig(value="Autocut", values=["Autocut", "Fixed"])
self.config["Limit/Sensitivity"] = InputConfig(value=1, ...)  # 控制 Autocut 敏感度或 Fixed 数量
self.config["Chunk Window"] = InputConfig(value=1, ...)      # 相邻 chunk 数量
self.config["Threshold"] = InputConfig(value=80, ...)        # 应用窗口的分数门槛(1-100)
```

**参数边界保护**：

```python
window = max(0, min(10, int(config["Chunk Window"].value)))
window_threshold = max(0, min(100, int(config["Threshold"].value))) / 100
```

**「`max(0, min(10, ...))`  clamp 到 [0,10]」**——**防止用户输入极大窗口导致爆炸**。**「用户输入要 clamp」是产品级健壮性**。

**分组与分数归一化**：

```python
for chunk in chunks:
    ...
    doc_map[doc_uuid]["score"] += chunk.metadata.score
    scores.append(chunk.metadata.score)
min_score, max_score = min(scores), max(scores)
def normalize_value(value, max_value, min_value):
    return (value - min_value) / (max_value - min_value)
```

**「文档总分 = chunk 分数之和」**——**用于文档级排序**。**「归一化用全局 min/max」**——**注意 `max == min` 时会除零**（**潜在 bug**）。

**窗口生成**：

```python
def generate_window_list(value, window):
    value, window = int(value), int(window)
    return [i for i in range(value - window, value + window + 1) if i != value]
```

**「按 chunk_id 的数值范围取邻居」**——**假设 chunk_id 是连续整数**。**这是一个隐含前提**。

## 关键取舍

**源码事实：** `goldenverba/components/retriever/WindowRetriever.py`（221 行）定义 `class WindowRetriever(Retriever)`（docstring「retrieves chunks and their surrounding context depending on the window size」），config 含 `Search Mode`（Hybrid Search）/ `Limit Mode`（Autocut / Fixed）/ `Limit/Sensitivity` / `Chunk Window` / `Threshold`（默认 80，`(1-100)`）；`retrieve` 中 `window = max(0, min(10, ...))`、`window_threshold = max(0, min(100, ...))/100`，按 `doc_uuid` 分组、`doc_map[doc]["score"] += chunk.metadata.score`、`normalize_value(value, max, min)`、`generate_window_list(value, window)` 返回 `range(value-window, value+window+1)` 去掉自身；`if len(chunks)==0: return ([], "We couldn't find any chunks to the query")`。

**架构推论：** 「按阈值只对高分 chunk 扩展窗口」是**「把稀缺的上下文预算给最相关的结果」**。**与 kotaemon 的 SentenceWindowSplitter 是同一目标的不同实现**（**kotaemon 在切分时备好窗口，Verba 在检索时取邻居**）。

**架构推论：** 「用户输入 clamp」是**「外部输入要有边界」**。**与主核的 GUC 范围校验同构**。

**架构推论：** 「Autocut vs Fixed」是**「自动 vs 可控的取舍交给用户」**。**与主核的 `EXPLAIN` 让用户看代价是同一尊重用户的思路**。

**架构推论：** 「chunk_id 连续假设」是**「隐含前提要记录」**。**如果 chunk_id 不是连续整数，窗口会取错邻居**。

**而有一处明显的问题：「归一化在 max==min 时会除零」。** **当所有 chunk 分数相同时（常见于只有一个结果），`normalize_value` 会 ZeroDivisionError**——**这是真实缺陷**。

对 agent 工程最直接的价值有五条。其一，**「按需扩展上下文（只对高分）」**：agent 的上下文扩展要按相关性。其二，**「外部输入要 clamp」**：agent 的用户参数要限界。其三，**「自动 vs 可控交给用户」**：agent 的自动化程度要可配置。其四，**「隐含前提要记录」**：agent 的假设要显式说明。其五，**「归一化要防除零」**：agent 的分数处理要防边界。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/retriever/WindowRetriever.py` | `WindowRetriever` | 窗口检索器（221 行） |
| `goldenverba/components/retriever/WindowRetriever.py` | `Limit Mode` | Autocut / Fixed 两种限额 |
| `goldenverba/components/retriever/WindowRetriever.py` | `Threshold` | 应用窗口的分数门槛（默认 80） |
| `goldenverba/components/retriever/WindowRetriever.py` | `clamp` | window/threshold 边界保护 |
| `goldenverba/components/retriever/WindowRetriever.py` | `doc_map` | 按文档分组 + 分数累加 |
| `goldenverba/components/retriever/WindowRetriever.py` | `normalize_value` | 全局 min/max 归一化（有除零风险） |
| `goldenverba/components/retriever/WindowRetriever.py` | `generate_window_list` | chunk_id ± window（连续假设） |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/retriever/WindowRetriever.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/retriever/WindowRetriever.py)
- [Sentence Window Retrieval 文档](https://docs.llamaindex.ai/en/stable/examples/node_postprocessor/SentenceWindowNodeParser/)
- [Weaviate Hybrid Search 文档](https://docs.weaviate.io/weaviate/search/hybrid)

## 与主核 / AI 的关系

Verba 的窗口检索器与主核（多模态数据库内核）在「**检索结果的分数怎么处理、上下文预算怎么分配**」这个问题上同构。

**「按阈值只对高分 chunk 扩展窗口」在主核里有极其精确的对应：PostgreSQL 的 `EXPLAIN` 与 `enable_*` 开关。** **PG 根据代价（分数）决定是否走某个路径**，**Verba 根据归一化分数决定是否扩展窗口**——**「把资源给最值得的对象」**。

**「外部输入 clamp」在主核里有极其精确的对应：PostgreSQL 的 GUC 取值范围校验。** **PG 的 `work_mem` 单位是 KB 且有上限**，**拒绝越界值**——**「用户输入要有边界」**。

**「按文档分组 + 分数累加」在主核里有精确对应：PG 的聚合与 `GROUP BY`。** **多个 chunk 的贡献汇成一个文档分数**——**「分组归约」**。

**「归一化 max==min 除零」在主核里有教科书级对应：PG 的除零错误处理。** **PG 对 `/ 0` 抛 `division_by_zero` 错误**，**Verba 的 `normalize_value` 没有防护**——**这是明确的缺陷**。

**「chunk_id 连续假设」在主核里有对照**：**PG 的 `ctid` 不保证连续**，**代码从不假设连续编号**——**「不要对标识做无根据的假设」**。

对 agent 工程最直接的价值有五条。其一，**「按需扩展上下文（只对高分）」**：agent 的上下文扩展要按相关性。其二，**「外部输入要 clamp」**：agent 的用户参数要限界。其三，**「分组归约」**：agent 的多样本结果要能按来源聚合。其四，**「归一化要防除零」**：agent 的分数处理要防边界。其五，**「不要对标识做无根据假设」**：agent 的 ID 处理要显式说明假设。**
