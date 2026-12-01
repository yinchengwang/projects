---
project: txtai
feature: ann-backends
title: ANN 后端抽象与 HNSW
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/ann/base.py
    symbols: [ANN, implements, setting, metadata]
  - path: src/python/txtai/ann/dense/factory.py
    symbols: [ANNFactory, create, resolve]
  - path: src/python/txtai/ann/dense/hnsw.py
    symbols: [HNSW, mark_deleted]
---
## 一句话职责

用 `ANN` 基类把「近似最近邻索引」抽象成 `index/append/delete/search/count/save/load` 七个小方法，再由 `ANNFactory` 按 `config["backend"]` 选择 Faiss/HNSW/NumPy 等十余种实现，其中 `HNSW` 是纯 Python 侧对 hnswlib 的薄封装，负责 id 偏移、软删除计数与相似度换算。

## 机制是什么

**`ANN` 基类的 docstring 先划清职责边界**：`Base class for ANN instances. This class builds vector indexes to support similarity search. The built-in ANN backends store ids and vectors. Content storage is supported via database instances.` 这句话明确了两件事——ANN 只存 id 与向量，文档内容由 `Database` 负责；因此 ANN 的删除、查询都只围绕整数 indexid，不碰文本。

**基类是一个「全部抛 `NotImplementedError` 的接口骨架」**。`load`、`index`、`append`、`delete`、`search`、`count`、`save`、`close` 中只有 `close` 有实现（`self.backend = None`），其余七个全是纯虚风格。这种设计让工厂选出的任何后端都保证有同一组方法名；上层 `Embeddings.upsert()` 可以在不知道后端是什么的情况下调用 `self.ann.implements("append")`。

**`implements(method)` 用「方法对象恒等比较」做能力探测**：`if getattr(type(self), method) is getattr(ANN, method): raise NotImplementedError(f"{method} is not supported by the {self.config['backend']} backend")`。这不是字符串匹配、也不是注册开关，而是直接问「子类有没有覆盖这个方法」。没覆盖就等于不支持，错误信息还带后端名，让调用方一眼知道是哪个实现缺能力。

**`setting(name, default)` 是后端专属配置的统一读取口**：先 `backend = self.config.get(self.config["backend"])`，再 `setting = backend.get(name) if backend else None`，最后 `return setting if setting or (backend and name in backend) else default`。这里 `setting or (...)` 的写法很讲究——值为 `0` 或 `False` 但键确实存在时仍返回该值，不会被 `default` 吞掉。

**`metadata(settings=None)` 给索引盖「构建指纹」**：用 `datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")` 生成 ISO 8601 时间戳；只有在 `settings` 非空时才写 `self.config["build"]`，内容包括 `create`、`python`（`platform.python_version()`）、`settings`、`system`（`f"{platform.system()} ({platform.machine()})"`）、`txtai`（`__version__`）；无论是否新建都更新 `self.config["update"] = create`。这使「索引是什么时候、在什么环境、用什么参数建的」可被持久化到 config.json。

**工厂默认是「能 Faiss 就 Faiss，否则 NumPy」**：`backend = config.get("backend", "faiss" if FAISS else "numpy")`。`FAISS` 标志来自模块顶部对 `faiss` 的条件导入，工厂因此可以在无 Faiss 环境下自动降级到纯 NumPy 精确搜索，而不是直接报错。

## 怎么实现的

**`ANNFactory.create(config)` 是一条 12 分支的 switch**：依次判断 `annoy`、`faiss`、`ggml`、`hnsw`、`milvus`、`numpy`、`pgvector`、`rabitq`、`sqlite`、`torch`、`turbovec`、`zvec`，每个分支实例化对应类；默认分支走 `ANNFactory.resolve(backend, config)`。结尾 `config["backend"] = backend` 把选择回写配置——这让保存后的索引配置能记住自己用的后端。所有实现都从 `..base` 继承 `ANN`，工厂返回的对象对上层完全同构。

**`ANNFactory.resolve(backend, config)` 是自定义后端逃生口**：`return Resolver()(backend, ANN)(config)`。`Resolver.__call__` 会按点分路径 `__import__` 模块、逐段 `getattr`，并且当传入 `base=ANN` 时用 `issubclass(m, base)` 强制类型检查，失败抛 `ImportError(f"{path} is not a subclass of {base.__name__}")`；工厂外层再包一层 `raise ImportError(f"Unable to resolve ann backend: '{backend}'") from e`。这条链路保证「用户自定义后端必须是 ANN 子类」是硬约束。

**`HNSW.__init__` 先做可选依赖检查**：模块顶部 `try: from hnswlib import Index; HNSWLIB = True except ImportError: HNSWLIB = False`；构造时若 `not HNSWLIB` 则 `raise ImportError('HNSW is not available - install "ann" extra to enable')`。这是一种「导入不炸、用到才炸」的策略：装了 txtai 但没装 ann extra 的用户仍能import 全库，只有真选 hnsw 后端时才收到可操作提示。

**`HNSW.index(embeddings)` 有五个关键动作**。第一，强制 `self.config["metric"] = "ip"`，注释解释 `Inner product is equal to cosine similarity on normalized vectors`——所以归一化由上游 `Vectors.normalize()` 负责，HNSW 只用内积。第二，读三个后端专属参数：`efconstruction = self.setting("efconstruction", 200)`、`m = self.setting("m", 16)`、`seed = self.setting("randomseed", 100)`，与主核 `db_vec_create(dim, m=16, efc=200)` 的默认值完全一致。第三，`Index(dim=..., space=...)` 后 `init_index(max_elements=embeddings.shape[0], ef_construction=efconstruction, M=m, random_seed=seed)`。第四，`add_items(embeddings, np.arange(embeddings.shape[0], dtype=np.int64))`，注释写着 `# Add items - position in embeddings is used as the id`，即数组下标就是内部 indexid。第五，记 `self.config["offset"] = embeddings.shape[0]`、`self.config["deletes"] = 0`、`self.metadata({"efconstruction": ..., "m": ..., "seed": ...})`。

**追加、删除、查询各自处理一个边界**。`append()` 先 `resize_index(self.config["offset"] + new)`，再 `add_items(embeddings, np.arange(offset, offset + new, dtype=np.int64))`，最后 `offset += new` 且只更新 `update` 时间戳（`self.metadata()` 不传 settings）。`delete(ids)` 对每个 uid 调 `self.backend.mark_deleted(uid)` 并 `self.config["deletes"] += 1`，但用 `except RuntimeError: continue` 吞掉 `# Ignore label not found error`——删除不存在的 id 是合法空操作。`search()` 先 `ef = self.setting("efsearch")`，有值则 `set_ef(ef)`；然后 `knn_query(queries, k=min(limit, self.count()))`，注释解释 `# clamp k to the current element count as hnswlib errors when k exceeds it`；结果 `scores = [1 - d for d in distance.tolist()]` 把距离翻成相似度，并把 np.int64 转成 Python int。`count()` 返回 `self.backend.get_current_count() - self.config["deletes"]`——软删除的条目仍占图结构但不再计入有效数。`load(path)` 会 `self.config["deletes"] = self.config.get("deletes", 0)` 给没有该字段的老配置兜底。

## 关键取舍

**源码事实：** `src/python/txtai/ann/base.py`（164 行）定义 `class ANN`，docstring 原文为 `The built-in ANN backends store ids and vectors. Content storage is supported via database instances.`；`implements()` 的判定表达式是 `if getattr(type(self), method) is getattr(ANN, method)`，失败信息为 `f"{method} is not supported by the {self.config['backend']} backend"`；`setting()` 的返回表达式是 `return setting if setting or (backend and name in backend) else default`；`metadata()` 写入 `{"create": ..., "python": ..., "settings": ..., "system": ..., "txtai": ...}`。`src/python/txtai/ann/dense/factory.py`（93 行）的 `ANNFactory.create()` 有 12 个 `elif` 分支与 1 个 `resolve` 兜底，默认后端表达式是 `"faiss" if FAISS else "numpy"`。`src/python/txtai/ann/dense/hnsw.py`（110 行）的 `delete()` 用 `self.backend.mark_deleted(uid)` 加 `except RuntimeError: continue`，`search()` 用 `k=min(limit, self.count())`，`count()` 是 `get_current_count() - self.config["deletes"]`。

**架构推论：** 「方法恒等比较」把能力探测做成了零成本的结构性检查——不引入新的 capability 表，子类覆盖了方法就自动宣布支持；代价是这依赖 Python 方法对象的身份语义，对动态注入的方法不适用。

**架构推论：** 「Faiss 优先、NumPy 兜底」让默认路径在不同安装环境下行为可预测：纯 NumPy 后端是精确搜索，结果质量不降只是规模受限，好过启动时抛 ImportError。

**架构推论：** 「软删除 + 计数器」避免重建 HNSW 图，`mark_deleted` 只是标记；但 `count()` 做减法意味着索引的物理规模与逻辑规模长期偏离，需要 `reindex` 或重建来收敛。

**架构推论：** 「offset 单调增长」把 append 简化成 `resize_index` + `add_items(np.arange(offset, offset+new))`；这与数组中下标即 id 的约定绑定，换后端时 offset 语义必须重新定义。

**而有一处主核明显更强：** 主核 `engine/db/` 的向量模态把「索引身份」显式化：`db_vec_create(dim, m, efc)` 注释写明「维度是存储的身份：磁盘上已有且维度不同 → 报错，不覆盖；只能建一次」，并有 `db_vec_exists` / `db_vec_dim` / `db_vec_page_reads` / `db_vec_reindex`。txtai 的 HNSW 把 `dimensions`、`offset`、`deletes` 塞进通用 `config` 字典，`load()` 只给 `deletes` 做了缺省兜底，维度不匹配也没有对等的状态校验或观测计数器。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/ann/base.py` | `ANN` | 后端基类（164 行），七方法全 NotImplemented |
| `src/python/txtai/ann/base.py` | `implements` | 方法恒等比较做能力探测 |
| `src/python/txtai/ann/base.py` | `setting` / `metadata` | 后端参数读取与构建指纹 |
| `src/python/txtai/ann/dense/factory.py` | `ANNFactory` / `create` / `resolve` | 12 后端选择与自定义类解析 |
| `src/python/txtai/ann/dense/hnsw.py` | `HNSW` | hnswlib 薄封装（110 行） |
| `src/python/txtai/ann/dense/hnsw.py` | `mark_deleted` | 软删除实现 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [hnswlib 官方仓库](https://github.com/nmslib/hnswlib)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

txtai 的 `ANN` 抽象与主核 `engine/db/src/modalities/vector/` 解决同一个问题：把 HNSW 装进一个可替换的向量模态。主核用 C 分层：`hnsw.c` / `hnsw_search.c` 实现图搜索，`vindex.c` 用 `vix_hdr_create` / `vix_hdr_mut` 维护索引头页并 `page_set_checksum`，`vstore.c` 管向量存储，`vector_am.c` 把向量挂到访问方法上；`engine/db/include/db.h` 暴露 `db_vec_create` / `db_vec_insert` / `db_vec_knn` / `db_vec_knn_exact` / `db_vec_knn_filtered` / `db_vec_page_reads`。txtai 的 Python 后端只需实现七个方法，灵活得多，但少了页级校验、落盘事务和可观测性。

**逐项对照：** `ANN.index()` 对应 `db_vec_create` + `db_vec_insert` 批量路径；`HNSW.append()` 对应 `db_vec_insert` 的单条增量（主核保证「索引和向量在同一个临界区里保持一致」，txtai 靠调用方串行）；`mark_deleted` 对应主核的 tombstone 思路；`metadata()` 的构建指纹对应主核 `vix_hdr_write` 写入的索引头字段；`setting("efsearch")` 对应 `db_vec_knn(q, k, ef)` 的显式 ef 参数；`setting("efconstruction"/"m")` 对应 `db_vec_create(dim, m, efc)`。主核 `db_vec_knn_filtered` 还额外规定「ANN 给超集，候选池拉高到至少 4k，再按 label 过滤」，txtai 的过滤是在 `Database.search()` 里用 SQL 条件完成的，没有这种候选集契约。

对 agent 工程最直接的五条启示。其一，**接口要薄到七个动词**，后端替换才可行；其二，**能力探测用结构事实（是否覆盖）而不是手工登记的 flag**，避免漂移；其三，**可选依赖「导入不炸、用到才报错」**，让库可被广泛 import；其四，**软删除要配有效计数**，否则搜索 k 会超过实际元素数（txtai 用 `min(limit, count())` 兜住 hnswlib 的异常）；其五，**索引要有身份与观测**——agent 系统应像主核那样能回答「维度是多少、页读了多少、索引是否需要重建」，而不是只看 config 字典。
