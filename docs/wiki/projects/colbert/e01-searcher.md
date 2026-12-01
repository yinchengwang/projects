---
project: colbert
feature: searcher
title: 检索入口与参数分档
page_type: feature
schema_version: 1
refs:
  - path: colbert/searcher.py
    symbols: [Searcher, search, search_all, dense_search, encode, _search_all_Q]
---
## 一句话职责

给用户提供 `search` / `search_all` 两个入口，装配 checkpoint 与索引，并按请求的 k 自动选一组 ncells / 阈值 / ndocs 检索参数。

## 机制是什么

**`Searcher`（`searcher.py`，131 行）是 ColBERT 检索的用户门面**，它把三件事串起来：配置叠加、模型加载、索引加载。

构造函数的配置叠加顺序是源码里最值得看的一段：

```python
initial_config = ColBERTConfig.from_existing(config, Run().config)
self.index = os.path.join(index_root, index)
self.index_config = ColBERTConfig.load_from_index(self.index)
self.checkpoint = checkpoint or self.index_config.checkpoint
self.checkpoint_config = ColBERTConfig.load_from_checkpoint(self.checkpoint)
self.config = ColBERTConfig.from_existing(self.checkpoint_config, self.index_config, initial_config)
```

**优先级从低到高是：checkpoint < 索引 < 调用方 config < Run 上下文**——`from_existing` 只叠加被显式赋值过的字段。

**然后装配两个重对象**：`self.checkpoint = Checkpoint(self.checkpoint, colbert_config=self.config, verbose=self.verbose)`，GPU 时 `.cuda()`；`self.ranker = IndexScorer(self.index, use_gpu, load_index_with_mmap)`。这里有一条硬约束：

```python
if load_index_with_mmap and use_gpu:
    raise ValueError(f"Memory-mapped index can only be used with CPU!")
```

**mmap 索引只能配 CPU**——因为 mmap 路径依赖 CPU 上的 C++ 解压扩展。

**检索入口有三个**：`search(text, k=10, filter_fn=None, ...)` 单查询；`search_all(queries, k=10, ...)` 批量；`dense_search(Q, k, ...)` 接收已编码的查询张量。

## 怎么实现的

**`encode(text, full_length_search=False)`** 把 `text` 统一成列表（`queries = text if type(text) is list else [text]`），`bsize = 128 if len(queries) > 128 else None`，设置 `self.checkpoint.query_tokenizer.query_maxlen = self.config.query_maxlen`，再 `self.checkpoint.queryFromText(queries, bsize=bsize, to_cpu=True, full_length_search=full_length_search)`——**查询向量总是回到 CPU**，由 ranker 按设备需要搬移。

**`dense_search` 的参数分档是这个文件最核心的逻辑**：

```python
if k <= 10:
    ncells=1, centroid_score_threshold=0.5, ndocs=256
elif k <= 100:
    ncells=2, centroid_score_threshold=0.45, ndocs=1024
else:
    ncells=4, centroid_score_threshold=0.4, ndocs=max(k * 4, 4096)
```

**注意三个条件都是 `if self.config.xxx is None`**——**只在用户没显式设置时才填默认值**，尊重调用方的覆盖。最后一档 `ndocs=max(k*4, 4096)` 保证大 k 时候选池至少是 k 的 4 倍且不低于 4096。然后 `pids, scores = self.ranker.rank(self.config, Q, filter_fn=filter_fn, pids=pids)`，返回 `pids[:k], list(range(1, k+1)), scores[:k]`——**秩从 1 开始**。

**`search_all` 走批量路径**：`queries = Queries.cast(queries)` 转成 `Queries` 对象，取 `queries_` 列表统一 encode，再 `_search_all_Q` 逐条 `dense_search(Q[query_idx:query_idx+1], k, ...)` 并用 tqdm 显示进度。最后组装 `Ranking(data=data, provenance=provenance)`，`provenance` 记下 `source = 'Searcher::search_all'`、`queries.provenance()`、`config.export()`、`k`——**结果自带溯源信息**。

**`search` 是最薄的一层**：`Q = self.encode(text, full_length_search=...)` 后直接 `return self.dense_search(Q, k, filter_fn=filter_fn, pids=pids)`。

## 关键取舍

**源码事实：** `searcher.py`（131 行）中 `dense_search` 的三档分别是 `k<=10 → (1, 0.5, 256)`、`k<=100 → (2, 0.45, 1024)`、否则 `(4, 0.4, max(k*4, 4096))`，每档都以 `if self.config.xxx is None` 为条件；`load_index_with_mmap and use_gpu` 时抛 `ValueError`；`encode` 里 `bsize = 128 if len(queries) > 128 else None` 且 `to_cpu=True`；`_search_all_Q` 写 `provenance.source = 'Searcher::search_all'`。

**架构推论：** 「按 k 分档」是**把调参经验固化成默认策略**：用户只说要几个结果，系统自动平衡召回与延迟。

**架构推论：** 「只在 None 时填默认」是**尊重显式配置的纪律**：与 `CoreConfig.assigned` 的语义一脉相承。

**架构推论：** 「查询向量回 CPU」是**把设备搬运决策交给 ranker**：编码端不假设检索在哪跑。

**架构推论：** 「结果带 provenance」是**让检索结果可追溯**：配置、查询、k 都记录在结果对象里。

**而有一处主核明显更强：「执行参数要在结果里可见且可解释」。** ColBERT 的 `dense_search` 默默改了 `self.config.ncells` / `ndocs`（`configure` 会写 assigned），但返回的结果只有 pids/ranks/scores，**不告诉调用方这次实际用了哪档参数**；主核 `EXPLAIN ANALYZE` 会把执行路径与参数直接输出。

对 agent 工程最直接的价值有五条。其一，**「调参经验固化成分档默认」**：k 小走轻配置、k 大走重配置。其二，**「显式配置优先于自动默认」**：`is None` 才填。其三，**「编码与检索解耦」**：查询向量回 CPU，由下游决定设备。其四，**「结果自带溯源」**：provenance 提升可调试性。其五，**「实际执行参数要回传」**：别让自动分档成为黑盒。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/searcher.py` | `Searcher` | 检索门面与配置/模型/索引装配（131 行） |
| `colbert/searcher.py` | `search` / `search_all` | 单查询与批量查询入口 |
| `colbert/searcher.py` | `dense_search` | 按 k 分档设置 ncells/阈值/ndocs |
| `colbert/searcher.py` | `encode` | 文本→查询向量（to_cpu=True） |
| `colbert/searcher.py` | `_search_all_Q` | 批量检索与 provenance 记录 |

## 参考

- [ColBERT 官方仓库 README](https://github.com/stanford-futuredata/ColBERT)
- [ColBERT 源码：colbert/searcher.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/searcher.py)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

**ColBERT 的检索入口与主核（多模态数据库内核 `engine/db/`）在「如何把用户意图翻译成执行参数」这个问题上同构**：ColBERT 用 `dense_search` 按 k 分档；主核用 planner/optimizer 把 SQL 变成物理计划。

**其一，参数分档对应主核的 planner。** `k<=10 → (1,0.5,256)` 等三档，像主核根据 WHERE/LIMIT 选择 SeqScan 还是 IndexScan——**用户给意图、系统选执行策略**。

**其二，`is None` 才填默认对应主核的配置来源。** 显式配置优先，像 PG 的 `pg_settings.source` 区分用户设置与默认——**自动默认不覆盖显式值**。

**其三，provenance 对应主核的统计视图。** `Searcher::search_all` 记录 queries/config/k，像主核 `pg_stat_activity` 记录当前执行——**结果可追溯**。

**其四，编码与检索解耦对应主核的算子分离。** 查询向量回 CPU、ranker 决定设备，像主核 planner 产出逻辑计划、executor 决定物理执行——**计划与执行分离**。

**其五，mmap 仅 CPU 对应主核的能力探测。** `load_index_with_mmap and use_gpu` 抛错，像主核 `pg_am.amcanorder` 标志判断索引能否支持某操作——**不支持就显式拒绝**。

**但有一处主核明显更强：「执行参数要在结果里可见」。** 主核 `EXPLAIN ANALYZE` 输出实际用的索引与行数；ColBERT 的 `dense_search` 默默改了 `self.config.ncells/ndocs`，返回结果却不告诉调用方用了哪档——**自动分档成了黑盒**。

对 agent 工程最直接的价值有五条。其一，**「调参经验固化成分档默认」**：k 决定配置。其二，**「显式配置优先」**：`is None` 才填。其三，**「编码与检索解耦」**：to_cpu 把设备决策后移。其四，**「结果带 provenance」**：可追溯。其五，**「实际参数要回传」**：别让分档黑盒化。
