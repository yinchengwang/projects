---
project: open-webui
feature: hybrid-ranking
title: 混合检索融合
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/retrieval/vector/utils.py
    symbols: [merge_hybrid_search_results, process_metadata, metadata_matches_filter, KEYS_TO_EXCLUDE]
---
## 一句话职责

把向量检索与全文检索两路候选按 RRF 风格融合成统一排序，并在融合前把元数据清洗成可存储、可过滤的形式。

## 机制是什么

**混合检索要回答两个问题：怎么把两路不同量纲的分数放在一起，怎么保证元数据不会把向量库撑爆。** open-webui 用 `retrieval/vector/utils.py` 里的几个纯函数回答。

**融合函数 `merge_hybrid_search_results`** 接收 `vector_result: SearchResult`、`fts_results: list[dict]`、查询数 `num_queries`、limit 与 `hybrid_bm25_weight`。核心是一个 RRF（Reciprocal Rank Fusion）变体：

- `rank_constant = 60.0`（RRF 经典常数），`bm25_weight` 被 clamp 到 `[0,1]`，`vector_weight = 1.0 - bm25_weight`；
- 对每一路候选，按排名 `rank`（从 1 起）给分 `weight / (rank_constant + rank)`；
- 同一个 `item_id` 在两路都出现时，分数**相加**（`candidate['score'] += score`），文档与元数据取先出现者；
- 最后按总分降序取前 `limit` 个。

**这个设计让「向量第 3 名 + 全文第 5 名」自然排在「向量第 1 名」之后或之前，取决于权重**——比直接归一化原始分数更稳健，因为向量相似度与 BM25 分数根本不可比。

**元数据清洗有两条路径**：`filter_metadata` 只做排除（去掉 `KEYS_TO_EXCLUDE` 里的大字段、按 `RAG_METADATA_MAX_VALUE_CHARS` 丢掉超长 list/dict）；`process_metadata` 更进一步——跳过 `None`，把 `datetime`/list/dict 转成字符串，并对所有字符串调 `sanitize_text_for_db`（去 NUL 与非法代理项）。**注释明确写出三方面意图："Removes large fields, converts non-serializable types (datetime, list, dict) to strings, and sanitizes strings for database storage"**。

**过滤条件规范化**：`iter_filter_conditions` 只接受两种形态——标量值转成 `$eq`，字典必须恰好是 `{'$in': [...]}`，否则抛 `ValueError("Unsupported metadata filter...")`。`normalize_filter` 把 `$eq` 形式转成统一字典，`metadata_matches_filter` 用同样的迭代器做本地匹配。**「只支持 $eq/$in 两个操作符」是刻意收窄的协议**，让不同向量后端只需实现最小公共集。

## 怎么实现的

**融合是「按查询逐路累加」的**：外层 `for qid in range(num_queries)` 为每个查询建一个 `candidates: dict[str, dict]`。向量侧遍历 `vector_result.ids[qid]`，用 `rank-1` 索引取 `documents` 与 `metadatas`（说明三者平行且等长）；全文侧遍历 `fts_results`，用 `row['id']`、`row['text']`、`row['vmetadata']`。**两侧都跳过 `score <= 0` 的候选**——当某个权重为 0 时，那一路完全不参与。

**返回结构仍是 `SearchResult(ids=[...], distances=[...], documents=[...], metadatas=[...])`，其中 `distances` 装的其实是融合后的 `score`**——字段复用，上层无需改结构。

**`KEYS_TO_EXCLUDE` 列了 10 个大字段**：`content`、`pages`、`tables`、`paragraphs`、`sections`、`figures`、`documents`、`keyValuePairs`、`styles`、`languages`。**这些都是文档解析器产出的「重内容」字段**，塞进向量库元数据既浪费空间又干扰过滤，所以索引前统一剔除。

**长度检查用 `str(value)` 估算并包了异常保护**：`try: if len(str(value)) > RAG_METADATA_MAX_VALUE_CHARS: continue except (MemoryError, RecursionError, ValueError): continue`——**对 pathological 数据（循环引用、超大对象）直接丢弃而不是让索引流程崩溃**。

**`sanitize_text_for_db` 的作用在 `internal/db.py` 里有对应注释**：PostgreSQL 的 json 类型存储 `\u0000` 转义后，任何 `->` / `->>` / `#>>` 查询都会失败；孤立代理项则直接被拒绝。**这里在写向量库前先洗一遍，与数据库层的 `dumps_json_for_db` 形成两道防线**。

## 关键取舍

**源码事实：** `backend/open_webui/retrieval/vector/utils.py`（148 行）中，`merge_hybrid_search_results`（第 91 行）设 `rank_constant = 60.0`，用 `vector_weight / (rank_constant + rank)` 与 `bm25_weight / (rank_constant + rank)` 累加，`bm25_weight = min(max(hybrid_bm25_weight, 0.0), 1.0)`；`KEYS_TO_EXCLUDE`（第 8 行）列 10 个大字段；`process_metadata`（第 38 行）docstring 写明 "converts non-serializable types (datetime, list, dict) to strings, and sanitizes strings for database storage"；`iter_filter_conditions`（第 64 行）对字典只接受 `set(value) == {'$in'}`，否则 `raise ValueError`；`metadata_matches_filter`（第 78 行）对非 dict 元数据返回 False。

**架构推论：** 「RRF 而非分数归一化」避开不可比量纲——**用排名而非绝对值融合，是跨检索器的稳健选择**。

**架构推论：** 「同 ID 分数相加」让两路都命中的文档获得加成——**一致性证据被奖励**。

**架构推论：** 「元数据字段白名单式排除」把索引体积控制前移到写入侧——**向量库不是文档仓库**。

**架构推论：** 「过滤协议收窄到 $eq/$in」让后端实现成本最低——**用功能换取可移植性**。

**而有一处主核明显更强：「全文与向量融合可由优化器统一规划」。** 主核的 `EXPLAIN ANALYZE` 能展示 Bitmap Heap Scan、GIN 索引扫描与排序节点，`VACUUM` / TOAST 管理大字段存储；open-webui 的融合在 Python 里手工完成，**没有统一优化器，也没有「融合成本」的统计视图**。

对 agent 工程最直接的价值有五条。其一，**「用排名而非分数融合」**：agent 的多路召回要避开量纲不可比。其二，**「一致性证据要奖励」**：agent 的多源结果要加分。其三，**「大字段写入前剔除」**：agent 的向量库元数据要克制。其四，**「过滤协议收窄」**：agent 的多后端要最小公共协议。其五，**「融合过程要可观测」**：agent 的召回排序要能解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/retrieval/vector/utils.py` | `merge_hybrid_search_results` | RRF 风格融合（`rank_constant=60`） |
| `backend/open_webui/retrieval/vector/utils.py` | `KEYS_TO_EXCLUDE` | 10 个大元数据字段黑名单 |
| `backend/open_webui/retrieval/vector/utils.py` | `process_metadata` | 类型转换 + 字符串清洗 |
| `backend/open_webui/retrieval/vector/utils.py` | `filter_metadata` | 轻量过滤（只排除大字段） |
| `backend/open_webui/retrieval/vector/utils.py` | `iter_filter_conditions` | 只接受 $eq/$in 过滤协议 |
| `backend/open_webui/retrieval/vector/utils.py` | `metadata_matches_filter` | 本地元数据匹配 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 向量工具源码：backend/open_webui/retrieval/vector/utils.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/retrieval/vector/utils.py)
- [RRF 融合论文（SIGIR 2009）](https://dl.acm.org/doi/10.1145/1571941.1572114)
- [PostgreSQL GIN 索引文档](https://www.postgresql.org/docs/current/gin.html)

## 与主核 / AI 的关系

open-webui 的混合检索融合与多模态数据库内核在「**如何把两种异构的检索信号合并成单一排序**」这个问题上同构——而 PG 的 BitmapScan 与 `EXPLAIN ANALYZE` 是经典答案。

**「RRF 排名融合」在主核里对应 BitmapAnd / BitmapOr。** PG 能把多个索引（btree、GIN）的位图合并后再回表；open-webui 把向量榜与全文榜按 RRF 合并——**「多路信号在回表前融合」是同一思路**，但 PG 由优化器统一规划，open-webui 在 Python 里手工做。

**「同 ID 分数相加」在主核里对应 `ts_rank` 与 `ORDER BY` 的组合**。主核用可解释的排序函数，open-webui 用排名倒数——**「排序规则要能解释」是共同要求**。

**「大字段剔除」在主核里对应 TOAST 与 `VACUUM`。** PG 把大字段移到 TOAST 表、按需读取；open-webui 在写向量库前直接剔除 `content`/`pages` 等大字段——**「索引结构里不放正文」是共同纪律**。

**「$eq/$in 最小协议」在主核里对应 SQL 的 `= ANY(...)`。** 两者都用最小表达覆盖最常见的过滤需求。

**「融合过程可观测」在主核里有教科书级对应：`EXPLAIN (ANALYZE, BUFFERS)`。** 主核能展示每个节点的耗时、行数与缓冲命中，open-webui 的 RRF 融合只在 `distances` 里留下最终分数，**没有中间排名与权重贡献的记录**——**「融合要能解释」是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「用排名而非分数融合」**：agent 的多路召回要避开量纲不可比。其二，**「一致性证据要奖励」**：agent 的多源结果要加分。其三，**「大字段写入前剔除」**：agent 的向量库元数据要克制。其四，**「过滤协议收窄」**：agent 的多后端要最小公共协议。其五，**「融合过程要可观测」**：agent 的召回排序要能解释。
