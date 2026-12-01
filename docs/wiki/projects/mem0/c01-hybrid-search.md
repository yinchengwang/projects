---
project: mem0
feature: hybrid-search
title: 多信号检索与融合排序
page_type: feature
schema_version: 1
refs:
  - path: mem0/memory/main.py
    symbols: [search, _search_vector_store, _compute_entity_boosts, _process_metadata_filters]
  - path: mem0/utils/scoring.py
    symbols: [score_and_rank, get_bm25_params, normalize_bm25, ENTITY_BOOST_WEIGHT]
---
## 一句话职责

把语义向量检索、BM25 关键词检索与实体链接信号加性融合，输出带可解释分数细节的记忆列表；阈值与 top_k 在融合前生效。

## 机制是什么

**`search()` 是门面，`_search_vector_store()` 是真正的九步管线**（1642–1745 行）。`mem0/utils/scoring.py` 的模块 docstring 直接列出三种信号：

> - **BM25 normalization**: Sigmoid normalization of raw BM25 scores to [0, 1].
> - **BM25 parameter selection**: Query-length-adaptive sigmoid parameters.
> - **Additive scoring**: Combined scoring with semantic + BM25 + entity boost.

**九步顺序**：①查询预处理（lemmatize + 实体抽取）→ ②embed → ③语义 over-fetch → ④关键词检索 → ⑤BM25 归一化 → ⑥实体 boost → ⑦构建候选集（含过期过滤）→ ⑧加性打分排序 → ⑨格式化输出。

**over-fetch 是关键**：`internal_limit = max(limit * 4, 60)`（1655 行）。语义与关键词都取更大的候选池，最后用 `score_and_rank` 截断到 `top_k`——**融合前不能过早截断，否则 BM25/实体信号没有机会重排**。

**能力缺失时优雅退化**：`VectorStoreBase.keyword_search` 默认返回 `None`，`_search_vector_store` 检查 `if keyword_results is not None` 才计算 BM25；构造期还会打 WARNING 提示切换到 qdrant/elasticsearch/pgvector。**语义检索是底座，BM25 是增强**。

## 怎么实现的

**BM25 归一化是「查询长度自适应」的 sigmoid**（`scoring.py` 16–54 行）：

```python
if num_terms <= 3: return 5.0, 0.7
elif num_terms <= 6: return 7.0, 0.6
elif num_terms <= 9: return 9.0, 0.5
elif num_terms <= 15: return 10.0, 0.5
else: return 12.0, 0.5
```

`normalize_bm25(raw, midpoint, steepness) = 1/(1+exp(-steepness*(raw-midpoint)))`。注释解释动机：「Longer queries tend to have higher raw BM25 scores」。

**`score_and_rank` 的分母随激活信号动态变化**（`scoring.py` 94–101 行）：基础 1.0，有 BM25 加 1.0，有 entity 加 `ENTITY_BOOST_WEIGHT = 0.5`。三种信号全开时分母 2.5。最终 `combined = min((semantic + bm25 + entity_boost) / max_possible, 1.0)`。

**阈值在融合前对语义分数 gate**（111–112 行）：`if semantic_score < threshold: continue`。docstring 明确：

> Threshold gates the semantic score BEFORE combining -- candidates below the threshold are excluded even if BM25/entity would boost them.

**`explain=True` 输出完整分数分解**（126–135 行）：`semantic_score` / `bm25_score` / `entity_boost` / `raw_score` / `max_possible_score` / `final_score` / `threshold`——**搜索结果自带「为什么排这里」的证据**。

**实体 boost 的权重带惩罚项**（`_compute_entity_boosts` 1815–1817 行）：

```python
num_linked = max(len(linked_memory_ids), 1)
memory_count_weight = 1.0 / (1.0 + 0.001 * ((num_linked - 1) ** 2))
boost = similarity * ENTITY_BOOST_WEIGHT * memory_count_weight
```

实体关联记忆越多，单条记忆得到的 boost 越小——**防止热门实体把无关记忆顶上来**。查询实体最多取 8 个、去重，并行 4 线程搜索（`ThreadPoolExecutor(max_workers=4)`）。

## 关键取舍

**源码事实：** `mem0/memory/main.py` 1655 行 `internal_limit = max(limit * 4, 60)`；1660–1673 行仅在 `keyword_results is not None` 时按 `get_bm25_params` + `normalize_bm25` 计算 bm25_scores；1684 行 `if not show_expired and _payload_is_expired(payload): continue`；1740–1741 行 `explain` 时挂 `score_details`。`mem0/utils/scoring.py`（139 行）的 `score_and_rank`（60 行）docstring 写明分母 1.0/2.0/2.5/1.5 四档；111–112 行阈值先过滤语义；57 行 `ENTITY_BOOST_WEIGHT = 0.5`。`main.py` 1816 行 `memory_count_weight = 1.0 / (1.0 + 0.001 * ((num_linked - 1) ** 2))`。

**架构推论：** 「over-fetch 再融合」让多信号有机会重排，**是混合检索的标准正确姿势**。

**架构推论：** 「动态分母」让分数始终在 [0,1]，**不同能力组合的搜索结果可直接比较**。

**架构推论：** 「阈值前置」保证召回质量下限，**不让关键词匹配把低相似度的语义结果救回来**。

**架构推论：** 「explain 字段」把排序变成可调试对象——**生产系统需要能回答「为什么这条排前面」**。

**而有一处主核明显更强：** 主核的 `EXPLAIN ANALYZE` 给出真实执行路径、行数估算与耗时；mem0 的 `score_details` 只有分数分解，**看不到候选池大小、各路召回耗时、过滤命中率**——执行可观测性仍是主核占优。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `mem0/memory/main.py` | `_search_vector_store` | 九步融合检索（1642 行） |
| `mem0/memory/main.py` | `_compute_entity_boosts` | 实体加权（1747 行） |
| `mem0/utils/scoring.py` | `score_and_rank` | 加性打分与动态分母（60 行） |
| `mem0/utils/scoring.py` | `get_bm25_params` / `normalize_bm25` | 长度自适应 sigmoid |

## 参考

- [Mem0 源码：mem0/utils/scoring.py](https://github.com/mem0ai/mem0/blob/main/mem0/utils/scoring.py)
- [BM25 论文（SIGIR 1994）](https://doi.org/10.1145/2654822.2541967)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

多信号融合排序与主核的查询规划在「如何在多个候选路径间做选择」这一问题上同构。

**其一，over-fetch 再融合。** `max(limit*4,60)` 对应主核优化器先生成多路径候选再选代价最低者——**过早截断等于放弃优化空间**。

**其二，动态分母归一。** 三信号激活不同分母（1.0/2.0/2.5）对应主核 `EXPLAIN ANALYZE` 的代价估算要按实际算子组合算——**不同执行路径的分数必须可比**。

**其三，阈值前置。** 语义分数先过 threshold 再融合，对应主核谓词下推先过滤再聚合——**质量门槛要在合并前生效**。

**其四，可解释分数。** `score_details` 对应主核 `EXPLAIN ANALYZE` 的执行细节——**排序结果要能回答「为什么」**。

**其五，执行可观测性差距。** 主核有 `pg_stat_activity.wait_event_type` 与真实行数统计；mem0 的 explain 只有分数分解，**看不到召回耗时与候选池规模**。

**而有一处主核明显更强：** 主核并行 Hash Join 能显示 workers 数与实际扫描行数；mem0 的 4 线程实体搜索没有耗时分解——**融合检索的瓶颈定位能力明显不足**。

对 agent 工程的五条启示。其一，**多信号检索要 over-fetch**。其二，**分数要归一化到统一区间**。其三，**质量阈值在融合前应用**。其四，**排序要给可解释细节**。其五，**热门实体要惩罚**：避免图信号把噪声放大。
