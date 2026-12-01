---
project: txtai
feature: embeddings-index
title: Embeddings 多模态索引
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/embeddings/base.py
    symbols: [Embeddings, index, upsert, delete, search, reindex, configure]
---
## 一句话职责

`Embeddings` 是 txtai 的门面类：把稠密向量索引、稀疏评分、文档数据库、语义图、子索引、多向量存储、向量模型与查询改写模型装配成一个可增删改查、可持久化、可解释的统一数据库对象——文档注释自称「Embeddings databases are the engine that delivers semantic search」。

## 机制是什么

**txtai 的核心不是某一个 ANN 算法，而是一个「装配器」**：`Embeddings` 自身不实现最近邻，它持有十余个可替换组件，并把索引、更新、删除、查询、重索引这些动作按固定顺序编排到所有组件上。构造函数的成员清单就是这张装配图：`self.reducer`（LSA 降维）、`self.model`（稠密向量模型）、`self.ann`（近似最近邻索引）、`self.ids`（无内容库时的内部 id 映射）、`self.database`（文档库）、`self.functions`（可调用函数）、`self.graph`（语义图）、`self.scoring`（稀疏评分）、`self.query`（查询改写模型）、`self.archive`（归档）、`self.indexes`（子索引）、`self.multivector`（多向量存储）、`self.models`（跨索引共享的模型缓存）。

**第二个机制面是「能力探测而非能力假设」**。类里有一组 `is*` 谓词：`issparse()` 返回 `self.scoring and self.scoring.issparse()`，`isdense()` 返回 `self.ann is not None`，`isweighted()` 返回 `self.scoring and self.scoring.isweighted()`。上层所有编排分支都先问这三个问题，再决定要不要动某个组件。例如 `delete()` 里是 `if self.isdense(): self.ann.delete(indices)`、`if self.issparse(): self.scoring.delete(indices)`；`index()` 里是 `if self.issparse(): self.scoring.index()`；搜索路径则完全交给 `Search` 对象按同样的谓词推断走稠密、稀疏还是混合。

**第三个机制面是「配置即装配指令」**。`defaults()` 会把快捷写法展开成完整配置：若有 `keyword`/`sparse`/`hybrid` 而没有 `scoring`，就调用 `defaultsparse()`；若 `graph is True` 就替换成空字典 `{}`；若 `multivector is True` 同样替换成 `{}`；若允许默认模型则把 `config["path"]` 设为 `sentence-transformers/all-MiniLM-L6-v2`。`defaultsparse()` 里 `hybrid` 会强制 `self.config["dense"] = True`，`sparse` 默认模型是 `opensearch-project/opensearch-neural-sparse-encoding-doc-v2-mini`，关键词方法默认 `bm25` 并附带 `{"terms": True, "normalize": True}`。也就是说用户写一行 `hybrid=True`，装配器就同时点亮稠密与稀疏两路。

**第四个机制面是「写操作的能力前置校验」**。`upsert()` 在动任何数据之前先调用 `self.ann.implements("append")` 和 `self.indexes.implements("append")`；`delete()` 同样先 `self.ann.implements("delete")`。而 `ANN.implements` 的实现是拿 `getattr(type(self), method) is getattr(ANN, method)` 做恒等比较——若子类没覆盖该方法就直接抛 `NotImplementedError(f"{method} is not supported by the {self.config['backend']} backend")`。这保证了「不支持追加的后端不会先改数据库再失败」。

## 怎么实现的

**建索引走的是一条「文档 → 向量 → ANN → 附属组件」的流水线**。`index(documents, reindex=False, checkpoint=None)` 先 `self.initindex(reindex)`：`initindex()` 调 `defaults()` 展开配置，非 reindex 时 `self.database = self.createdatabase()` 并重置归档，关闭旧 `ann`，在 `hassparse()` 为真时创建稀疏评分，再依次 `createindexes()`、`creategraph()`、`createmultivector()`。随后构造 `Transform(self, Action.REINDEX if reindex else Action.INDEX, checkpoint)` 与 `Stream(...)`，在 `tempfile.NamedTemporaryFile(mode="wb", suffix=".npy")` 里拿到 `(ids, dimensions, embeddings)`；若配置 `pca` 则先建 `Reducer(embeddings, self.config["pca"])` 并原地去掉主成分；保存 `self.config["dimensions"]`，`self.ann = self.createann()`，`self.ann.index(embeddings)`。之后 `if ids is not None and not reindex and not self.database: self.ids = self.createids(ids)`。

**顺序是有注释约束的**。源码在 `self.scoring.index()` 前写着 `# Index scoring, if necessary` 与 `# This must occur before graph index in order to be available to the graph`；`upsert()` 里同样写着 `# Scoring upsert, if necessary` 与 `# This must occur before graph upsert in order to be available to the graph`。`graph.index()` 的实参是 `Search(self, indexonly=True)`、`Ids(self)`、`self.batchsimilarity`——图推断边时用的是「只看索引、绕过数据库」的搜索器，避免把 SQL 过滤条件误当成语义边。

**更新与删除都维护「内部 indexid ↔ 外部 id」双层映射**。`delete(ids)` 若有数据库，先 `ids = self.database.ids(ids)` 拿回 `[(indexid, id)]`，拆出 `indices` 与去重排序后的 `deletes`，再 `self.database.delete(deletes)`；若无数据库但 `self.ids` 存在，则 `uids = set(ids)` 后单遍扫描 `indices = [index for index, value in enumerate(self.ids) if value in uids]`，并把命中位置 `self.ids[index] = None` 置空（软删占位，保持后续 indexid 不偏移）。最后统一在 `indices` 上调用 `ann.delete` / `scoring.delete` / `indexes.delete` / `multivector.delete` / `graph.delete`。

**`reindex(config=None, function=None, **kwargs)` 是「只换索引、不丢内容」**：它要求 `self.database` 存在，合并配置后强制 `config["content"] = self.config["content"]`、保留 `objects`，`config.setdefault("autoid", self.config.get("autoid", self.config.get("offset", 0)))`，再 `self.configure(config)`、重置函数引用，最后 `self.index(function(self.database.reindex(self.config)), True)`——注意第二个实参 `True` 即 `reindex=True`，跳过重建数据库。

**查询被收敛到 `Search` 一个对象**。`search()` 只是 `self.batchsearch([query], ...)` 的薄封装；`batchsearch()` 先 `graph = graph if self.graph else False`（没有图就强制关掉图查询），再 `results = Search(self, indexids=graph)(queries, limit, weights, index, parameters)`，若 `graph` 为真则对每个列表结果 `self.graph.filter(x)` 生成子图。`explain()`/`batchexplain()` 委托 `Explain(self)`，`terms()`/`batchterms()` 委托 `Terms(self)`。`close()` 逐个关闭 ann、database、scoring、graph、indexes、multivector、model 并清空引用——资源生命周期也由装配器统一管理。

## 关键取舍

**源码事实：** `src/python/txtai/embeddings/base.py`（1178 行）定义 `class Embeddings`，成员字段包括 `self.ann`、`self.database`、`self.scoring`、`self.graph`、`self.indexes`、`self.multivector`、`self.ids`、`self.models`；`index()` 的注释原文为 `# Index scoring, if necessary` / `# This must occur before graph index in order to be available to the graph`；`delete()` 的注释原文为 `# Check that the ANN indexes support deletes before any data is changed`；`upsert()` 的注释原文为 `# Check that the ANN indexes can be appended to before any data is changed`；`reindex()` 的 docstring 原文为 `Recreates embeddings index using config. This method only works if document content storage is enabled.`。`isdense()` 的返回表达式是 `return self.ann is not None`，`issparse()` 是 `return self.scoring and self.scoring.issparse()`。

**架构推论：** 「能力探测先于变更」把多后端的不一致收敛到一个表达式——`implements()` 用 `getattr(type(self), method) is getattr(ANN, method)` 判断子类是否覆盖，覆盖状态即能力，不需要每个后端维护 capability 位图。

**架构推论：** 「装配顺序写进注释」说明组件间存在真实依赖（图推断边需要稀疏评分已就绪），这类顺序不能靠调用方记忆，必须由编排器独占。

**架构推论：** 「内部 indexid ↔ 外部 id 双层映射」让 ANN 只认连续整数位置、`delete()` 只把 `self.ids[index]` 置 `None`，避免物理搬移向量；代价是 IDs 数组会随删除膨胀，需要 `reindex()` 压实。

**架构推论：** 「配置即装配指令」把 `keyword`/`hybrid`/`sparse` brevity 换成一套确定性展开规则；`defaultallowed()` 用 `all(self.config.get(key, default) == default for key, default in params)` 控制默认模型是否悄然加载，避免悄悄覆盖用户显式选择。

**而有一处主核明显更强：** txtai 没有「当前索引处于什么状态、为什么这样、变更是否持久化」的可查询视图。主核 `engine/db/` 有 `db_vec_exists` / `db_vec_dim` / `db_vec_count` 暴露索引身份，`db_vec_page_reads` 量化「ANN 少读了多少页」，HNSW 索引是 checkpoint 式落盘并有 `db_vec_reindex` 显式重建路径；txtai 的 `info()` 只是 `print(json.dumps(self.config, ...))`，既无索引状态字段也无执行代价观测。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/embeddings/base.py` | `Embeddings` | 统一数据库门面（1178 行） |
| `src/python/txtai/embeddings/base.py` | `index` / `upsert` | 全量建索引与增量追加 |
| `src/python/txtai/embeddings/base.py` | `delete` | 多组件同步删除与 id 置空 |
| `src/python/txtai/embeddings/base.py` | `search` / `batchsearch` | 委托 Search，支持图子图过滤 |
| `src/python/txtai/embeddings/base.py` | `reindex` | 复用内容库重建索引 |
| `src/python/txtai/embeddings/base.py` | `configure` / `defaults` / `defaultsparse` | 配置装配与快捷展开 |
| `src/python/txtai/embeddings/base.py` | `createann` / `createdatabase` / `creategraph` | 组件工厂调用点 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [txtai 文档：Embeddings Database](https://docs.txtai.io/latest/embeddings)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

txtai 的 `Embeddings` 与主核的多模态数据库内核在「一个门面统管多种存储与索引」上同构，但层次不同。主核 `engine/db/` 用分层纪律把职责切成 `storage/`（buffer pool 页帧、`pager_read_page`）、`wal/`（预写日志）、`txn/`（`mvcc_snapshot` / `mvcc_visible`）、`catalog/`、`index/`（B-tree 与 `index_key`）、`modalities/`（`vector/hnsw.c`、`ft/bm25.c`、`graph/`、`geo/`）；txtai 用 Python 对象字段达到类似效果，却没有页级缓冲、事务可见性或 WAL 恢复语义。

**逐项对照：** `self.ids` 的无内容库 id 映射对应主核 `db_vec_insert` 的 `row_id`（从 0 单调递增、不复用）；`delete()` 的置空对应主核 FT 模态的 tombstone 与 `db_ft_merge` 的物理清理；`reindex()` 对应 `db_vec_reindex` 与 `VACUUM FULL` 式的压实；`self.indexes` 子索引对应 PG 的多个索引与 `search_path` 选择；`self.multivector` 对应主核尚未提供的多向量 MaxSim 能力。`info()` 打印配置对应不了 `EXPLAIN ANALYZE`：主核 `engine/db/src/query/exec_explain.c` 明确写着「如果 EXPLAIN 自己算一遍代价、执行时再算一遍，两份代码迟早分叉」，并让 EXPLAIN 与执行共用同一代价函数；txtai 没有任何执行路径可解释。

对 agent 工程最直接的五条启示。其一，**门面要暴露能力谓词**（`isdense`/`issparse`），上层按谓词分支而不是按后端类型硬编码。其二，**变更前置校验能力**（`implements("append")`），失败要发生在第一条数据修改之前。其三，**组件装配顺序一旦有依赖就必须由门面独占并写明理由**，不要让调用方拼装。其四，**内部位置 id 与外部业务 id 分层**，删除用软标记、压实走显式 reindex。其五，**状态与代价必须可查询**：agent 系统在「为什么选了这条检索路径、这次变更落盘了吗」上需要主核 `db_vec_page_reads` / `EXPLAIN` 级别的观测，而不是一句配置打印。
