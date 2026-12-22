---
project: chroma
feature: bm25-sparse-embedding
title: BM25 嵌入函数：把文本变成并行的非零词项索引与权重
page_type: feature
schema_version: 2
refs:
  - path: chromadb/utils/embedding_functions/bm25_embedding_function.py
    symbols: [Bm25EmbeddingFunction, __init__, __call__, embed_query, name, build_from_config, get_config, validate_config, TaskType]
  - path: chromadb/utils/embedding_functions/fastembed_sparse_embedding_function.py
    symbols: [FastembedSparseEmbeddingFunction, __call__, embed_query, name, build_from_config, get_config]
  - path: chromadb/utils/embedding_functions/chroma_bm25_embedding_function.py
    symbols: [ChromaBm25EmbeddingFunction, _encode, __call__, embed_query, name]
  - path: chromadb/utils/sparse_embedding_utils.py
    symbols: [normalize_sparse_vector]
  - path: chromadb/base_types.py
    symbols: [SparseVector, __post_init__]
  - path: chromadb/api/types.py
    symbols: [SparseEmbeddingFunction, SparseVectors, validate_sparse_vectors, validate_sparse_embedding_function, __init_subclass__, embed_query]
  - path: chromadb/api/models/CollectionCommon.py
    symbols: [_get_sparse_embedding_targets, _apply_sparse_embeddings_to_metadatas, _sparse_embed, _embed_knn_string_queries]
  - path: chromadb/utils/embedding_functions/__init__.py
    symbols: [sparse_known_embedding_functions, register_sparse_embedding_function, config_to_embedding_function]
---

# BM25 嵌入函数：把文本变成并行的非零词项索引与权重

## 先讲个场景

一支做合同检索的小团队在 Chroma 里同时放了两类查询：一类是「找意思相近的条款」，靠稠密向量；另一类是「找写明『不可抗力』的段落」，靠关键词。第二种如果也走语义嵌入，模型可能把「免责条款」「延迟交货」排在前面，用户却看不到真正出现那四个字的结果。所以他们给集合的 `schema` 多声明了一个稀疏字段：某个元数据键的类型是 `SparseVectorValueType`，其 `sparse_vector_index` 配置里挂上 `Bm25EmbeddingFunction`，并指定 `source_key` 是 `#document` 还是某个元数据字段名。从那一刻起，`add(documents=[...])` 时用户什么都不用额外传，函数自动被调用：每个文档文本被编码成一个 `SparseVector`——平行的 `indices` 与 `values` 两个列表，前者是升序排列的词项编号，后者是对应权重；查询时只要写一句 `query_texts=["不可抗力"]`，集合层把字符串交给函数的 `embed_query`，得到的仍是同一形态的稀疏向量，再交给底层稀疏索引做点积类打分。这一页讲清楚这个函数在 Chroma 里处在哪一层、一次调用里数据怎么一步步变成 `SparseVector`、以及它究竟不是什么东西——它不是 `EmbeddingFunction` 的子类，不走稠密向量那条路。

## 一句话职责

`Bm25EmbeddingFunction` 实现 `SparseEmbeddingFunction[Documents]` 协议：把一批文档或查询字符串交给外部 `fastembed` 的 `Bm25` 模型，取回 `indices`/`values` 两个 numpy 数组，转成 Python 列表后经 `normalize_sparse_vector` 规整为带升序索引的 `SparseVector` 列表返回。

## 机制是什么

### 它在 Chroma 里站在哪一层

Chroma 的嵌入函数分布在三个层次上：最底层是 `chromadb/api/types.py` 里定义的协议与校验函数；中间层是 `chromadb/utils/embedding_functions/` 下各具体实现；最上层是 `chromadb/api/models/CollectionCommon.py` 中集合对象在 `add`/`update`/`upsert`/`query` 入口调用的私有方法。`Bm25EmbeddingFunction` 位于中间层，只依赖协议（`SparseEmbeddingFunction`、`SparseVectors`、`Documents`）、规整工具（`normalize_sparse_vector`）与配置校验（`validate_config_schema`），以及延迟导入的 `fastembed.sparse.bm25.Bm25`。它不导入 Collection、不导入 Index，也不导入 Rust 侧的 `SparseIndexWriter`；依赖方向是单向的：集合层持有它，它不知道集合层的存在。

### 它自己算 BM25 吗

不。`__init__` 先把所有参数存入实例（`task`、`query_config`、`cache_dir`、`k`、`b`、`avg_len`、`language`、`token_max_length`、`disable_stemmer`、`specific_model_path`），对 `**kwargs` 逐个过滤只保留 `(str, int, float, bool, list, dict, tuple)` 类型并存入 `self.kwargs`；然后构造 `bm25_kwargs = {"model_name": "Qdrant/bm25"}`，把非 `None` 的 `optional_params` 合并进去，再把 `kwargs` 中非 `None` 的覆盖上去，最终 `self._model = Bm25(**bm25_kwargs)`。所以分词、截断、词干还原、`k`/`b`/`avg_len` 这些 BM25 公式参数的真实生效位置在 `fastembed` 包里，本文件只是透传并校验类型。`fastembed` 未安装时抛 `ValueError`，提示 `pip install fastembed`。

### 同一个类怎么同时服务文档与查询

函数实例有两个可分别配置的「任务」：构造参数 `task`（默认 `"document"`）决定文档侧走 `model.embed` 还是 `model.query_embed`；构造参数 `query_config` 是 `Bm25EmbeddingFunctionQueryConfig`（一个 TypedDict，仅 `task` 键），决定查询侧走哪条路径。`__call__` 读 `self.task`：`"document"` 调 `model.embed(list(input))`，`"query"` 调 `model.query_embed(list(input))`，其他值抛 `ValueError(f"Invalid task: ...")`。`embed_query` 若 `self.query_config` 非空则读其中的 `task` 走同样二选一；若为空则回退到 `self.__call__(input)`——也就是说，没有配 `query_config` 时查询会沿用文档侧任务，而不是自动切到查询任务。要让查询与文档走不同路径，必须显式传 `query_config={"task": "query"}`。

### 协议层为它补上的校验

`SparseEmbeddingFunction` 是一个 `@runtime_checkable` 的 `Protocol`，在 `__init_subclass__` 里把子类的 `__call__` 包一层：先执行子类实现，断言结果非 `None`，再交给 `validate_sparse_vectors` 检查「是列表、非空、每项是 `SparseVector` 实例」。更细的校验发生在 `SparseVector.__post_init__`：`indices`/`values` 均为 `list`、长度相等、索引为非负整数且严格升序、值为 `int`/`float`；若给 `labels` 则长度也要一致。集合层在调用前还会跑 `validate_sparse_embedding_function`：比较函数类 `__call__` 与协议 `__call__` 的形参名序列，不一致就报错指引去看文档。

### 它和稠密嵌入函数的区别

`Bm25EmbeddingFunction` 不在 `known_embedding_functions` 里，而在 `sparse_known_embedding_functions` 里以 `"bm25"` 为键注册；新写的稀疏函数通过 `@register_sparse_embedding_function` 装饰器进入这张表。稠密侧有一个 `__call__` 之外的子类注册钩子（`__init_subclass__` 里的回调），稀疏侧没有这些；两者共享的只是「`__call__` 返回列表」和「有 `get_config`/`build_from_config`」的外形。稀疏嵌入返回的 `SparseVector` 只能作为稀疏字段的值进入元数据，不会被当作 `embeddings=` 参数的主向量嵌入。

## 数据结构长什么样

三份核心数据结构贯穿整条链路。其一是配置对象 `Bm25EmbeddingFunctionQueryConfig`：`TypedDict`，`total=True`，唯一键 `task: TaskType`，而 `TaskType = Literal["document", "query"]`。其二是向量本身 `SparseVector`（`chromadb/base_types.py`，`dataclasses.dataclass` 风格）：

```python
@dataclass
class SparseVector:
    indices: List[int]
    values: List[float]
    labels: Optional[List[str]] = None
```

`indices` 与 `values` 是等长的平行列表，不是「维度→权重」的字典——这是稀疏表示既能做集合运算又能直接映射到底层倒排/稀疏索引的前提。`labels` 默认为 `None`，BM25 路径不传它。`SparseVectors` 在 `chromadb/api/types.py` 里定义为 `List[SparseVector]`。

要理解这个形状，可以把一个由模型产出的二维稀疏矩阵和 `SparseVector` 对照起来：模型对第 k 个文档算出的一组（列号、权重）对标量索引构成它的 CSR 行，`indices` 就是该行的列下标，`values` 是对应的非零值；稠密向量则是固定长度的 `float` 数组，哪怕大多数维度为零也必须全部写出。因此同一篇「不可抗力」主题的合同文档，在稠密嵌入函数下是一个数千维的数组，在 BM25 下是一个长度等于「不同词项数」的平行列表。`SparseVector.__post_init__` 对这个形状提出四条硬约束：两个字段都必须是 `list`；两者长度必须相等；`indices` 的每一项必须是非负的 `int`；当长度大于一时，后一个索引必须严格大于前一个（`indices[i] <= indices[i-1]` 即报错）。此外 `values` 的每一项必须是 `int` 或 `float`，若提供了 `labels`，其长度必须与 `indices` 一致且也是 `list`。**为什么要求严格升序而不是允许重复**：集合层的查询与底层索引把 `SparseVector` 当作按维度有序的倒排输入，零项被省略，重复下标会让「同一词项只出现一次」的假设失效；唯一一个被允许的空形态是 `indices=[]` 与 `values=[]`，对应无法成词的文本。<br>其三是实例状态：一个 `Bm25EmbeddingFunction` 对象持有 `self._model`（`fastembed` 的 `Bm25`）与上面列出的全部标量参数、`self.kwargs`、`self.query_config`；其中只有 `get_config` 列出的那些键会被序列化为可重建的配置。`get_config` 返回的字典包含 `task`、`query_config`、`cache_dir`、`k`、`b`、`avg_len`、`language`、`token_max_length`、`disable_stemmer`、`specific_model_path`、`kwargs` 共 11 个键；它**不**包含 `model_name`（固定为 `Qdrant/bm25`），也**不**包含任何模型权重或词表，后两者留在 `cache_dir` 指向的本地缓存里。配置里每个键都与 `build_from_config` 读取的键一一对应，所以「存下的配置」与「构造器接受的参数」保持对称。<br>其四是集合层里的目标描述：`_get_sparse_embedding_targets` 返回的是 `Dict[str, SparseVectorIndexConfig]`，键是元数据字段名，值是该字段稀疏索引的配置对象，本函数仅在 `config.embedding_function` 这个槽位里被引用；而 `documents`、`metadatas` 在进入 `_apply_sparse_embeddings_to_metadatas` 后会被转换成与文档等长的 `List[Metadata]`，最终在目标键下写入 `SparseVector` 实例。这套「每个文档一个字典、每个字典一个目标键、每项一个向量」的结构，正是 `chromadb/api/types.py` 中 `Metadata` 类型在引入稀疏向量之后扩展出来的形态。

## 怎么实现的

### 构造期的分层透传

`__init__` 的形参几乎与 `fastembed` 的 `Bm25` 参数一一对应，但有两个关键差别。第一，Chroma 侧参数全是 `Optional` 且默认 `None`（`task` 默认 `"document"` 除外），只有在非 `None` 时才进入 `bm25_kwargs`，这样才让 `fastembed` 的默认值生效而不是被 Chroma 的默认值覆盖。第二，`kwargs` 在合并顺序上排在 `optional_params` 之后，因此一个同时以位置关键字和 `**kwargs` 传入的值由后者胜出；`kwargs` 的值若为 `None` 会被过滤掉，避免把 `None` 传给模型构造器。

### 调用期的两段式：先取原始，再规整

`__call__` 的结构是固定的五步：导入 `Bm25` 类 → `cast(Bm25, self._model)` → 按 `self.task` 选 `embed` 或 `query_embed` → 遍历返回的生成器，对每个 `vec` 调 `normalize_sparse_vector(indices=vec.indices.tolist(), values=vec.values.tolist())` → 汇总为 `SparseVectors` 返回。注意 `fastembed` 返回的是带 `indices`/`values` 两个 numpy 数组属性的稀疏嵌入对象，`.tolist()` 把它们转成纯 Python 列表，这一步是必需的：`SparseVector.__post_init__` 明确要求 `indices` 与 `values` 都是 `list`，传入 `np.ndarray` 会直接触发 `ValueError`。

### 规整函数真正做了什么

`normalize_sparse_vector` 的文档字符串声称会检查「长度不等、重复索引、负索引、非数值」，但读实现会发现：它只做三件事——空 `indices` 时返回 `SparseVector(indices=[], values=[], labels=None)`；否则把 `indices` 与 `values`（以及可选的 `labels`）用 `zip` 配对后按索引排序，再解包回列表构造 `SparseVector`。长度不等、负索引、非数值、重复索引这些检查全部由 `SparseVector.__post_init__` 兜底，并在构造时抛出 `ValueError`。这里有一次隐含的截断风险：如果 `fastembed` 返回的 `indices` 比 `values` 长，`zip` 会按短的一方截断，截断后 `__post_init__` 的长度检查反而不会报错；实际是否发生取决于 `fastembed` 的输出约定，本模块没有额外断言索引与值的原始长度一致。

### 列表结构的再次校验

`__call__` 返回后，协议包装函数 `validate_sparse_vectors` 再查一遍：结果必须是 `list`（不是 numpy 数组、不是生成器）、长度不为零、每一项都是 `SparseVector` 实例。空输入列表会被 `fastembed` 流水线处理成空输出还是报错取决于 `fastembed` 内部，本模块不特殊处理，但一旦返回空列表，协议层会以「Expected sparse vectors to be a non-empty list」拒绝。另一方面，若文档只由停用词等无法成词的内容组成，单个 `SparseVector` 的 `indices` 与 `values` 都为空是合法的：`SparseVector.__post_init__` 允许长度为零，`normalize_sparse_vector` 的空分支正是为此保留。

### 查询侧的二选一

`embed_query` 与 `__call__` 几乎镜像，只是任务来源换成 `self.query_config.get("task")` 且仅在该配置非 `None` 时生效。一个容易忽略的细节是：在这里 `task` 为空值会落到 `else` 分支抛 `ValueError(f"Invalid task: {task}")`，而不是回退。因此 `query_config={}` 不是「用默认」，而是错误配置；`query_config=None` 才是回退到 `__call__` 的开关。

### 与同族实现的关系

`FastembedSparseEmbeddingFunction` 是同一份代码的「通用版」：它多一个必填的 `model_name` 参数（文档建议的值包括 `Qdrant/bm25`、`prithvidha/Splade_PP_en_v1`、`Qdrant/minicoil-v1`），其余构造透传、`__call__`、`embed_query`、`get_config`、`build_from_config` 与 `Bm25EmbeddingFunction` 基本逐行相同；其 `validate_config_update` 是空实现（注释说明 `model_name` 也可能被用作本地模型路径，所以不禁止修改），`validate_config` 调 `validate_config_schema(config, "fastembed_sparse")`，而 `Bm25EmbeddingFunction` 用 `"bm25"` 作为 schema 名。`Bm25EmbeddingFunction` 的 `__init__` 额外发出 `DeprecationWarning`，提示改用 `ChromaBm25EmbeddingFunction`。后者是纯 Python 实现（文件内定义了 `_HashedToken` 与 `_encode`），不依赖 `fastembed`，在 `sparse_known_embedding_functions` 中以 `"chroma_bm25"` 注册。如果项目不想引入 `fastembed` 依赖，应优先看这个实现。三条路径返回的都是 `SparseVectors`，对集合层是透明的。

### 集合层怎么驱动它

`CollectionCommon._get_sparse_embedding_targets` 遍历 `self.schema.keys`，挑出满足四个条件的条目：`value_types.sparse_vector` 非空、其 `sparse_vector_index` 非空且 `enabled`、配置的 `embedding_function` 非空、`source_key` 非空。`_apply_sparse_embeddings_to_metadatas` 对每个目标键分两种情况：`source_key == DOCUMENT_KEY`（即 `#document`）时，从 `documents` 列表取该位置文本，跳过元数据里已有目标键的条目；否则从元数据取 `source_key` 对应的字符串值，同样跳过非字符串。收集到一批 `inputs` 与 `positions` 后一次性批量调用 `_sparse_embed`，返回长度不等于 `positions` 个数时抛 `ValueError("Sparse embedding function returned unexpected number of embeddings.")`，相等则按位置把每个 `SparseVector` 写回元数据的目标键。`_embed_knn_string_queries` 则在表达式查询里遇到 `Knn(key=某稀疏字段, query="字符串")` 时，按 schema 找到该字段配置的函数，调 `_sparse_embed(..., is_query=True)`（即 `embed_query`），要求恰好返回一个向量，否则抛错，再以 `SparseVector` 作为新 `Knn` 的 `query` 继续构造。

## 一次操作里数据怎么变

假设集合 schema 中稀疏字段的 `source_key` 是 `#document`，函数以默认 `task="document"` 构造。

1. **`init`**：`Bm25EmbeddingFunction()` 记下各字段默认值，`kwargs` 为空，`bm25_kwargs` 只有 `model_name="Qdrant/bm25"`，`self._model` 是 `Bm25` 实例；此时尚未接触任何文本。
2. **`add`**：`CollectionCommon` 先把 `metadatas` 整理成与文档等长的字典列表（用户没传则生成等长空字典），进入 `_apply_sparse_embeddings_to_metadatas`。对 `#document` 来源，遍历元数据，凡目标键尚未出现且对应位置文本是 `str` 的，把文本与位置号加入 `inputs`、`positions`。
3. **打包并核对签名**：集合层先调用 `validate_sparse_embedding_function`，它用 `inspect.signature` 取出函数类 `__call__` 与协议 `__call__` 的形参名列表并逐项比较；不一致就直接抛出 `ValueError`，提示期望的签名和当前签名，并指向文档里的 `SparseEmbeddingFunction` 接口说明。通过后，`_sparse_embed(input=inputs, ..., is_query=False)` 调 `sparse_embedding_function(input=inputs)`，命中 `SparseEmbeddingFunction.__init_subclass__` 安装的包装函数，进入 `Bm25EmbeddingFunction.__call__`。
4. **模型计算**：`self.task == "document"`，调用 `model.embed(list(inputs))`。`fastembed` 返回一个生成器，每次产出一个带 `indices`、`values` 两个属性的稀疏嵌入对象；这两个数组是 numpy 类型，而非 Python 列表。
5. **规整**：每个对象的 `indices.tolist()`、`values.tolist()` 被交给 `normalize_sparse_vector`，在无 `labels` 的分支里按索引升序排好并构造 `SparseVector`，`__post_init__` 完成类型与顺序校验。若有某个文档无法成词，结果可能是 `indices=[]` 与 `values=[]` 的空向量，它在 `SparseVector` 层合法。
6. **回填**：列表作为 `sparse_vectors` 返回，`validate_sparse_vectors` 确认非空且元素类型正确。集合层校验 `len(sparse_embeddings) == len(positions)`，不相等则以 `ValueError` 中止，相等则按 `zip(positions, sparse_embeddings)` 把 `updated_metadatas[position][target_key] = embedding`。全部目标处理完后，若某字典变为空则转回 `None`，再调 `validate_metadatas`——该函数现在允许元数据值出现 `SparseVector`。用户显式传入的目标键值不会被覆盖，因为收集阶段已用 `if target_key in metadata: continue` 跳过。
7. **落库**：序列化、REST/gRPC 传输、底层索引写入不归本函数管，它交出的就是由两个平行 Python 列表构成的 `SparseVector`。
8. **查询**：用户传 `query_texts`，集合层把查询表达式中的 `Knn` 交给 `_embed_knn_string_queries`，按 `knn.key` 在 `self.schema.keys` 中找到该稀疏字段后，`is_query=True` 走 `embed_query`。若 `query_config` 为 `{"task": "query"}` 则调 `model.query_embed(["不可抗力"])` 再规整；若未配则回落到 `__call__`，此时 `self.task` 仍是 `"document"`，调用的仍是 `model.embed`。函数返回的向量必须恰有一个，否则抛 `ValueError`；拿到后构造新的 `Knn(query=s_v, key=knn.key, limit=..., default=..., return_rank=...)` 继续查询流程。

从数据的变化看，整条路径上文本只被读取一次、模型只被调用一次（批量），此后流转的始终是「向量列表 → 元数据字典里的一个 `SparseVector`」。用户的 `documents` 与 `metadatas` 列表本身不被本函数修改——它复制字典后再写入，映射的是文档的原始位置号。

## 关键取舍

### 委托给 fastembed 而不是内置 BM25

好处是模型、词表、分词器与 Qdrant 生态对齐，BM25 参数直接以 `k`/`b`/`avg_len` 透传，Chromadb 侧代码不足两百行。代价是 `fastembed` 是可选依赖、模型权重需缓存、首次调用有加载开销，而且参数语义、异常类型、空输入行为都由外部包决定。Chroma 另提供 `ChromaBm25EmbeddingFunction` 来覆盖纯 Python 路线。

### 配置与向量分离

`get_config` 只记录「怎么重建函数」的参数，不下发 `SparseVector` 数据也不记录模型文件内容；`validate_config_update` 是空操作（`specific_model_path` 可能随部署迁移）。这使配置可以随集合 schema 持久化并跨进程重建，但也意味着重建时依赖本机 `cache_dir` 或可下载的网络环境。

### 词汇检索的天然边界

BM25 与多数稀疏编码器做的是词面匹配：同义词、拼写变体、跨语言改写匹配不到，查询很短时 IDF 信号也偏粗。它适合与稠密向量并列成同一个集合的两个字段，由应用层用 RRF 或加权融合，而不是取代语义检索。

## 边界与常见误解

**误解一：`Bm25EmbeddingFunction` 也能当稠密 `embedding_function` 用。** 不能。它是 `SparseEmbeddingFunction`，返回 `SparseVector`；放进 `known_embedding_functions` 才会被主向量路径认作 `EmbeddingFunction`，而它只在 `sparse_known_embedding_functions` 中。配置错了会被 `validate_embedding_function` 或 `config_to_embedding_function` 拒绝。

**误解二：查询会自动用 `query_embed`。** 不会，下文 `query_config` 为 `None` 时 `embed_query` 回退到 `__call__`，而 `__call__` 看的是构造时的 `task`（默认 `"document"`），于是文档与查询都会调用 `model.embed`。要让查询走查询路径需传 `query_config={"task": "query"}`。

**误解三：`Bm25EmbeddingFunction` 与 `FastembedSparseEmbeddingFunction(model_name="Qdrant/bm25")` 完全等价。** 向量结果等价、配置 schema 名不同（`"bm25"` 对 `"fastembed_sparse"`），前者会发弃用警告且 `get_config` 多/少 `model_name` 键，其 `build_from_config` 也不读 `model_name`。

**误解四：`normalize_sparse_vector` 会去重或校验文档所写的一切。** 该文档字符串描述的行为超出实现：重复索引不会被合并，而是由 `SparseVector.__post_init__` 的严格升序检查以 `ValueError` 拒绝（`indices[i] <= indices[i-1]`）；长度不等只在 `zip` 之后仍不等时才会暴露。不要指望它做清洗。

**误解五：函数会自己持久化词表或训练语料。** BM25 权重来自预设模型与传入参数，不随集合内容在线学习或重算 IDF；若需要语料自适应统计，需另找方案。

**误解六：错误信息里的 `SparseIndexWriter` 归属。** 本函数产出 `SparseVector` 交给集合层；把它写入稀疏索引、查询时如何打分的实现不在本文件内，阅读时应到 Rust 侧的稀疏索引代码继续追。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `chromadb/utils/embedding_functions/bm25_embedding_function.py` | `Bm25EmbeddingFunction` | 构造函数、`__call__`、`embed_query`、名称、配置重建与校验 |
| `chromadb/utils/embedding_functions/fastembed_sparse_embedding_function.py` | `FastembedSparseEmbeddingFunction` | 通用 FastEmbed 稀疏实现，`model_name` 可配置 |
| `chromadb/utils/embedding_functions/chroma_bm25_embedding_function.py` | `ChromaBm25EmbeddingFunction` / `_encode` | 纯 Python 的替代实现，注册名 `"chroma_bm25"` |
| `chromadb/utils/sparse_embedding_utils.py` | `normalize_sparse_vector` | 排序并构造 `SparseVector` |
| `chromadb/base_types.py` | `SparseVector` / `__post_init__` | 稀疏向量的字段与严格校验 |
| `chromadb/api/types.py` | `SparseEmbeddingFunction` / `validate_sparse_vectors` / `validate_sparse_embedding_function` | 协议包装、返回值校验、形参检查 |
| `chromadb/api/models/CollectionCommon.py` | `_get_sparse_embedding_targets` / `_apply_sparse_embeddings_to_metadatas` / `_sparse_embed` / `_embed_knn_string_queries` | 集合层何时、以何输入调用稀疏函数 |
| `chromadb/utils/embedding_functions/__init__.py` | `sparse_known_embedding_functions` / `register_sparse_embedding_function` | 按 `name()` 注册稀疏函数 |

图一（所在层次）：<figure class="wiki-viz" data-viz="chroma-bm25-ef-layers" data-kind="arch-layers" data-title="BM25 嵌入函数所在的三层：集合层 → 实现层 → 协议与模型"></figure>

图二（调用轨迹）：<figure class="wiki-viz" data-viz="chroma-bm25-ef-trace" data-kind="trace-path" data-title="一次 Bm25EmbeddingFunction.__call__ 实际走过的路径"></figure>

图三（向量分段）：<figure class="wiki-viz" data-viz="chroma-bm25-ef-segments" data-kind="array-segments" data-title="SparseVector 的平行分段：indices 与 values 对齐与校验"></figure>

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/utils/embedding_functions/bm25_embedding_function.py` 与 `chromadb/base_types.py`。
- [FastEmbed 项目](https://github.com/qdrant/fastembed)：`fastembed.sparse.bm25.Bm25` 的 `embed`/`query_embed` 与稀疏嵌入对象结构。
- [Qdrant/bm25 模型卡](https://huggingface.co/Qdrant/bm25)：`k`、`b`、`avg_len` 等 BM25 参数与默认模型名。
- [Chroma 嵌入函数文档](https://docs.trychroma.com/docs/embeddings/embedding-functions)：内置函数、稀疏嵌入与集合配置的用法。

## 与主核 / AI 的关系

对主核（`engine/db/`）的启发在「协议与实现分离」：底层只需约定 `indices` 与 `values` 两个平行列表及严格升序的检查，上层就能以同一个入口接纳 BM25、SPLADE、MiniCOIL 等不同编码器；配置序列化只存重建参数而不存向量，便于跨进程与迁移。对 AI 工程而言，这一页给出的模式是混合检索的最小单元：先用词面稀疏向量保证精确词召回，再与稠密语义召回融合排序，而不是在二者中二选一。
