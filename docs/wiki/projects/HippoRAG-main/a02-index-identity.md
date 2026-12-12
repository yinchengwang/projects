---
project: hipporag_main
feature: index-identity
title: 组件注入与 index_identity 责任绑定
page_type: feature
schema_version: 2
refs:
  - path: src/hipporag/HippoRAG.py
    symbols: [HippoRAG, _validate_or_create_index_manifest, close]
  - path: src/hipporag/utils/state_utils.py
    symbols: [component_class_identity, embedding_index_identity, validate_or_create_index_manifest, StateConsistencyError]
  - path: src/hipporag/preprocessing.py
    symbols: [BaseTextPreprocessor, TextPreprocessor]
  - path: src/hipporag/embedding_model/base.py
    symbols: [BaseEmbeddingModel]
  - path: src/hipporag/embedding_store.py
    symbols: [BaseEmbeddingStore, get_embedding_store]
  - path: src/hipporag/StandardRAG.py
    symbols: [StandardRAG]
---

# 组件注入与 index_identity 责任绑定

## 先讲个场景

你在一个私有化环境里跑 HippoRAG，官方那几个 embedding 实现都不合适：你自己的模型走一个内网 HTTP 服务，返回 1024 维向量，接口签名和 `BaseEmbeddingModel` 一样。于是你按最自然的写法注入：

```python
from hipporag import HippoRAG
from hipporag.utils.config_utils import BaseConfig

class MyEmbedding:
    def batch_encode(self, texts, **kwargs):
        return my_internal_client.encode(texts)   # 1024 维
    def close(self):
        my_internal_client.shutdown()

config = BaseConfig(llm_name="gpt-4o-mini", embedding_model_name="my-embed-1024")
rag = HippoRAG(global_config=config, embedding_model=MyEmbedding())
```

`ValueError: index_identity is required when injecting an embedding model, extraction LLM, or text preprocessor.` 栈顶就在 `HippoRAG.__init__`，连输出目录都还没建。

你觉得这个要求莫名其妙——我注入的是我自己的模型，凭什么还要额外编一个字符串？于是你随手补上 `index_identity="v1"`，跑通了，索引建好，检索正常。三个月后你升级了自家模型：还是那个类名、还是那个接口，但维度从 1024 变成 768，语义空间整个换了。你重新跑同一份语料，得到的不是重建，而是一句 `StateConsistencyError: Index schema/config mismatch`。你去翻 `index_manifest.json`，发现里面确实写着 `"explicit_identity": "v1"`；你把 `index_identity` 改成 `"v2"`，它才老老实实另建一份索引。

这两次报错其实是同一件事的两面：**注入组件是一个"系统无法自己验明身份"的动作，所以它把举证责任推给了你**。系统能做的是比对 `"v1"` 与 `"v2"`，做不到的是猜出你的 `MyEmbedding` 这次到底吐多少维。这一页讲的就是这条责任的边界：它在哪一行被强制、写进哪个文件、和另外十几项指纹怎么共存、以及在哪几个角落里它其实"要求了但没验"。

## 一句话职责

`index_identity` 是 `HippoRAG.__init__` 的一个关键字参数，与 `extraction_llm` / `qa_llm` / `embedding_model` / `text_preprocessor` 四个注入点配套：只要四个注入点里有任何一个被用户接管，构造期就必须同时给一个非空白字符串 `index_identity`，否则第一步就 `ValueError`；给了之后它被写进 `working_dir/index_manifest.json` 的 `components.explicit_identity`，以及 OpenIE 状态文件的 `provenance.identity.explicit_identity`，成为"这份索引是谁产的"的人工签名，任何一次签名不一致都会在复用旧索引时变成 `StateConsistencyError`。

## 机制是什么

### 它解决什么

**第一个问题：类身份能自动算，实例身份算不出来。** 系统给每个索引生产者算的自动身份是 `component_class_identity`，实现是 `f"{cls.__module__}.{cls.__qualname__}"`——只有模块名和类名，没有一行实例状态。这对官方实现够用（`hipporag.embedding_model.OpenAI.OpenAI` 这个名字基本等价于"某一种"向量空间），但对你那个 `MyEmbedding` 就完全不够：同一个类名下面可以挂着任意维度、任意归一化策略、任意分词器版本。类身份会稳定地告诉你"还是那个类"，从而**稳定地放过**一次空间不兼容的复用。`index_identity` 就是补这个洞的那把人工钥匙。

**第二个问题：自动指纹只覆盖配置，不覆盖"配置管不到的东西"。** 自动指纹有两处来源：`embedding_index_identity(config)` 的 13 个键，和 manifest 里的 `components` 四格。前者读的是 `BaseConfig` 的字段——你的内网服务地址、维度、归一化方式一个都不在里面，因为你压根没走 `embedding_base_url`，你是注入对象。后者是类身份，问题同上。于是"注入组件 + 只有配置指纹"这个组合会得到一个**看起来完整、实际上无法区分**的 manifest。

**第三个问题：复用是默认行为，不是显式行为。** `HippoRAG` 启动时会去读 `graph.pickle`、三个嵌入库、`openie_state.json`，只要文件在就接着用。这是设计上的好处（不用每次重算），但它意味着"配置没变"这个判断必须极其保守。宁可让用户多写一个字符串，也不能让系统猜。

### 它不解决什么

**不校验 identity 的语义，只校验它长得像不像。** 唯一的形式约束是"非空、非空白、是 `str`"。`"v1"`、`"我的模型"`、`"2026-12-13"` 全部接受，`"a"` 与 `"b"` 之间没有任何关系可言。系统不知道 `v1` 是不是 `v2` 的前身，也不知道 `v2` 是不是向后兼容——它只会做 `==`。

**不阻止你偷懒写常量。** 最省事的用法是永远传 `index_identity="default"`。这样每次都能通过注入门禁，但复用保护等于零：换模型时 manifest 一模一样，`StateConsistencyError` 永远不触发，你会安静地在一个混了两种向量空间的库里检索。这是设计上故意的取舍——门禁负责"你必须表态"，不负责"你的表态是否诚实"。

**不覆盖 OpenIE 之外的所有派生状态。** `index_identity` 进了 manifest 的 `components` 与 `openie` provenance，但图结构本身（`graph.pickle`）的兼容性由 `graph_construction` 那段（`synonymy_edge_topk`、`synonymy_edge_sim_threshold`、`synonym_algorithm_schema`）和 `is_directed_graph` 决定，与 identity 无关；`chunk_metadata.json` 更是完全不受它约束（它只出现在 `legacy_state_paths` 里作为"有派生状态"的证据）。

**不在离线模式下真的用起来。** 这条最容易被忽略：`_validate_or_create_index_manifest()` 的调用被包在 `if self.global_config.openie_mode != 'offline'` 里。也就是说 `openie_mode="offline"` 时，注入门禁照旧要求你给 `index_identity`，但 manifest 根本不会被写、也不会被比对。要求与验证在离线路径上脱钩了。

### 上下游是谁

- **上游**：只有一处在项目内构造带注入的 `HippoRAG`——测试代码（`test_regressions.py`、`test_hipporag_state_consistency.py`）。库外部才是主战场：用户的 notebook、自建服务。`mcp_server.py` 里唯一的构造是 `HippoRAG(global_config=config)`，**没有任何注入参数**，所以命令行与 MCP 两个入口根本走不到这条路上。
- **下游**：`_validate_or_create_index_manifest`（写 manifest）、`_openie_state_identity`（写 OpenIE provenance）、以及 `state_utils.validate_or_create_index_manifest`（比对时抛 `StateConsistencyError`）。
- **邻居**：`_owns_embedding_model` / `_owns_llm_model` / `_owns_openie` 三个布尔与它成对出现——注入决定"谁拥有对象"，identity 决定"谁拥有索引"，两者是同一套设计的两半。

<figure class="wiki-viz" data-viz="hipporag-inject-ownership" data-kind="graph-relate" data-title="四个注入点、三个 _owns_ 标记与 close 的释放指向：注入的对象不被关闭，被关闭的只有自己造的"></figure>

## 数据结构长什么样

### components 的四格

`index_manifest.json` 的 `components` 是四个并列的键，值是字符串或 `null`：

```python
"components": {
    "embedding_model": component_class_identity(self.embedding_model) if self.embedding_model is not None else None,
    "extraction_llm": component_class_identity(self.extraction_llm),
    "text_preprocessor": component_class_identity(self.text_preprocessor),
    "explicit_identity": self.index_identity,
}
```

四格的责任划分很清楚：前三格是系统自己算的，第四格是人填的。注意 `embedding_model` 那一格有个 `if ... is not None` 守卫——离线模式下 `self.embedding_model` 是 `None`，所以这一格会写成 `null`；`extraction_llm` 与 `text_preprocessor` 没有守卫，因为它们在任何模式下都非 `None`（预处理器永远被兜底成 `TextPreprocessor()`）。

一个容易漏掉的后果：`component_class_identity` 取的是 `self.text_preprocessor` 的类，而默认值就是 `hipporag.preprocessing.TextPreprocessor`。所以**不注入任何东西**的普通用户，manifest 里也会有这三格具体值，而不是三个 `null`。这四格的存在让"没注入"和"注入了同类对象"在 manifest 里长得一模一样——除非 `explicit_identity` 不同。

### 13 键的 embedding identity

`embedding_index_identity(config)` 返回一个固定 13 键的字典，它是"向量空间"这一侧的自动指纹：

| 键 | 取值来源 | 为什么在这一格里 |
|---|---|---|
| `provider` | `config.embedding_provider` | 同一个模型名在不同 provider 下可能是不同实现 |
| `model_name` | `config.embedding_model_name` | 最直觉的一格 |
| `base_url` | `config.embedding_base_url` | 换端点等于换服务，向量可能不同 |
| `azure_endpoint` | `config.azure_embedding_endpoint` | 只在 Azure 路径下有值 |
| `azure_api_version` | `azure_embedding_api_version` 或回落到 `azure_api_version` | 同上，回落逻辑写在函数里 |
| `azure_deployment` | `azure_embedding_deployment` 或回落到 `embedding_model_name` | 部署名不同=权重不同，这条有专门回归测试 |
| `normalized` | `config.embedding_return_as_normalized` | 归一化与否直接改余弦相似度 |
| `max_sequence_length` | `config.embedding_max_seq_len` | 截断长度变了，长文本向量就变了 |
| `dtype` | `config.embedding_model_dtype` | float16 与 float32 的向量不逐位相等 |
| `vector_store_type` | `config.vector_store_type` | parquet / qdrant / chroma / milvus 的空间隔离方式不同 |
| `vector_store_namespace` | `config.vector_store_namespace` | 显式命名空间原样进指纹 |
| `vector_store_namespace_fingerprint` | `resolve_vector_store_namespace(config)` 的 SHA256，parquet 下为 `None` | 自动命名空间不可直读，只能存哈希 |
| `vector_store_endpoint_fingerprint` | qdrant / chroma / milvus 的连接串的 SHA256，否则 `None` | 同一个 collection 名在不同服务上是两份数据 |

两个指纹键的形状值得单独说：`endpoint_identity` 是个元组（qdrant 是 `(url,)`，chroma 是 `(host, port)`，milvus 是 `(uri, db_name)`），经 `json.dumps(..., sort_keys=True)` 再 SHA256；`namespace_fingerprint` 只在 `store_type != "parquet"` 时计算，因为 parquet 后端把文件放在 `working_dir` 下、目录本身就是命名空间。也就是说这 13 格里有两格在不同后端下是 `None`——manifest 的"相同"判断是在**同一后端内**成立的，跨后端比较必然不同（这是有意的）。

### 三个 _owns_ 标记

三个布尔不是一个层级的东西，混起来看会读错：

| 标记 | 赋值处 | 为真意味着 | 为假意味着 |
|---|---|---|---|
| `_owns_llm_model` | 在线分支 `extraction_llm is None and qa_llm is None`；离线分支恒 `False` | `close()` 会关 `llm_model` | `llm_model` 是用户对象，不动 |
| `_owns_embedding_model` | 在线分支 `embedding_model is None`；离线分支恒 `False` | `close()` 会关 `embedding_model` | 同上 |
| `_owns_openie` | 三条 openie 分支都置 `True`；初始化前先置 `False` | `close()` 会关 `openie` | — |

`_owns_openie` 是唯一一个"几乎总是真"的标记，因为 `openie` 从来没让用户注入过。这造成一个反直觉的结果：在线模式下 `openie` 是 `OpenIE` 实例，而 `OpenIE` 类**没有 `close` 方法**，所以 `close()` 里那句 `close = getattr(resource, "close", None)` 拿到 `None`，直接跳过。真正实现了 `close` 的是两个离线类（`VLLMOfflineOpenIE` 与 `TransformersOfflineOpenIE`）。也就是说 `_owns_openie=True` 在在线路径上是一个**没有落点的所有权声明**。

## 怎么实现的

### 第一步：五个注入点散布在二十个形参里

`HippoRAG.__init__` 的签名是二十个关键字参数，注入相关的五个是 `extraction_llm`、`qa_llm`、`embedding_model`、`text_preprocessor`，加上决定身份的 `index_identity`。它们的出现位置很有信息量：第 1–8 位是纯配置类参数（`global_config`、`save_dir`、两个模型名、两个 base url、两个 Azure endpoint），第 9–12 位是四个注入点，第 13–16 位又是四个 Azure 参数（`azure_api_version`、`azure_chat_deployment`、`azure_embedding_api_version`、`azure_embedding_deployment`），第 17 位才是 `index_identity`，后面跟着 `embedding_provider` 与两个 `*_api_key_env`。

顺序本身不是接口契约（全部走关键字），但它反映了作者的思考顺序：先允许覆盖配置，再允许接管组件，最后要求为接管付一个签名。四个 Azure 参数被排在注入点之后、identity 之前，是因为 Azure 那套覆盖逻辑与注入逻辑互不相关，把"配置覆盖块"尽量排在连续的区间里，`__init__` 开头那一长串 `if ... is not None` 才能一眼看出是同一种结构。

四个注入点会先写进实例属性，再被后续分支消费，中间没有任何校验——除了 `text_preprocessor` 有一句兜底：

```python
self.text_preprocessor = text_preprocessor or TextPreprocessor()
```

这行在 identity 检查之后、`os.makedirs` 之前。它保证"预处理器永远存在"，代价是**你注入的那个对象如果是 falsy，会被静默替换成默认实现**。正常类实例都是真值，所以实际风险只落在"用某个自定义 `__bool__` 或 `__len__` 的类"上——概率很低，但它是这条链上唯一一处"注入被静默否决"的地方。

### 第二步：两条 ValueError 与它们的先后顺序

identity 的校验是三行代码，但它拆成了两个判据、两条不同的错误消息：

```python
self.global_config.validate()
if index_identity is not None and (not isinstance(index_identity, str) or not index_identity.strip()):
    raise ValueError("index_identity must be a non-empty string when provided.")
self.index_identity = index_identity
injected_index_producer = embedding_model is not None or extraction_llm is not None or text_preprocessor is not None or (qa_llm is not None and extraction_llm is None)
if index_identity is None and injected_index_producer:
    raise ValueError("index_identity is required when injecting an embedding model, extraction LLM, or text preprocessor.")
```

第一条管"给了但给坏了"：非字符串、空串、纯空白三种都被拦。注意判据写的是 `index_identity is not None`，所以 `0`、`False`、`[]` 这类非字符串也会走进 `not isinstance(..., str)` 被拒——这是好事，因为它比 `if index_identity:` 更严格，不会把 `""` 当成"没给"。反过来，第二条只在 `is None` 时触发，于是 `""` 与 `None` 的语义被清晰分开：`""` 是"给错了"，`None` 是"没给"。

第二条的判据是一个四段 `or`，第四段是 `(qa_llm is not None and extraction_llm is None)`。这一段的必要性来自下面那条赋值链：

```python
self._owns_llm_model = extraction_llm is None and qa_llm is None
self.llm_model: BaseLLM = extraction_llm or qa_llm or self._construct_or_cleanup(lambda: _get_llm_class(self.global_config))
self.extraction_llm: BaseLLM = extraction_llm or self.llm_model
self.qa_llm: BaseLLM = qa_llm or self.llm_model
```

只注入 `qa_llm` 时，`self.llm_model` 会等于它，`self.extraction_llm` 也会等于它——你的 QA 模型同时变成了抽取模型。这是一次真实的语义扩张，所以它必须算作"注入了索引生产者"。如果判据只写前三段，这条路径就能零签名通过，而 manifest 里的 `extraction_llm` 类身份会指向你的 QA 类——形同虚设。

两条错误的顺序也不是随意的：`self.index_identity = index_identity` 在第二条判据**之前**，所以哪怕紧接着抛错，实例上已经留下了 `index_identity` 属性。这对 `close()` 与 `_openie_state_identity` 的 `getattr(self, "index_identity", None)` 兜底有意义，但对构造失败的实例没有实际价值——它会被丢弃。

### 第三步：为什么注入判定要压到"第一个副作用之前"

identity 检查在源码里的位置是：`validate()` → 两条 identity 判据 → `text_preprocessor` 兜底 → 生成 `working_dir` → `os.makedirs`。往前一行是配置校验，往后一行是磁盘写入。这个位置的收益是：**注入相关的错误不会留下任何目录**。

对照一下 manifest 校验的位置：`_validate_or_create_index_manifest()` 在 `__init__` 靠后，三个嵌入库都造完了才调。那里失败（`StateConsistencyError`）时，`working_dir`、`chunk_embeddings`、`entity_embeddings`、`fact_embeddings` 四个目录都已经存在，只是 manifest 没被改写。源码用 `try/except` 包住它：

```python
if self.global_config.openie_mode != 'offline':
    try:
        self._validate_or_create_index_manifest()
    except Exception:
        self.close()
        raise
```

`close()` 只关对象，不删目录。所以"identity 给错"这件事有两种失败形态：**构造期 `ValueError`（干净）** 和 **复用期 `StateConsistencyError`（留下目录与旧索引）**。前者发生在你注入却没签名时，后者发生在你签名与旧索引不一致时。同一个概念，两种残留。

### 第四步：class identity 只到类，不到实例

`component_class_identity` 只有两行：

```python
component_class = component.__class__
return f"{component_class.__module__}.{component_class.__qualname__}"
```

`__qualname__` 而不是 `__name__`，是为了让嵌套类与局部类也能区分（`Outer.Inner` 与 `Inner` 不同）。但**没有**任何东西读实例的 `__dict__`、构造参数、权重版本、维度。原因很实际：并不是所有实现都能吐出可比的实例指纹——`OpenAI` 客户端、`Cohere` 客户端里塞的是网络连接，`Transformers` 实现里塞的是几 GB 的权重对象，不可能稳定序列化。

代价就是前面说的那件事：同一个类名下的两种实例，class identity 完全相同。这也是为什么 `index_identity` 的错误消息里点名了三个组件（embedding model / extraction LLM / text preprocessor）而不是笼统说"注入"——它们是 `components` 四格里前三格的生产者，而第四格正是为前三格的能力缺口准备的。

有一个边界值得记住：`qa_llm` 单独出现时也会被算作生产者（见第二步），但 `components` 四格里**没有 `qa_llm` 这一格**。也就是说"用不同 QA 模型"这件事只通过 `explicit_identity` 与 `openie` provenance 里的 identity 间接体现，manifest 的 `components` 看不到它。想区分两个 QA 模型，你必须把差异写进 `index_identity` 字符串。

### 第五步：manifest 写在哪、什么时候写

落点是 `working_dir/index_manifest.json`，`working_dir` 是 `save_dir/<llm_label>_<embedding_label>`（两个斜杠被替换成下划线）。`_validate_or_create_index_manifest` 组装的字典有八个顶层键：`schema_version`（当前是 `4`）、`rag_type`（`"hipporag"`）、`text_normalization`（`"unicode_alnum_casefold_v1"`）、`embedding`（13 键）、`components`（四格）、`openie`（provenance，由 `_openie_provenance_for_manifest()` 给出）、`graph_construction`（三个键，`synonymy_edge_topk` / `synonymy_edge_sim_threshold` / `synonym_algorithm_schema`）、`is_directed_graph`。

比对这个字典的活交给 `state_utils.validate_or_create_index_manifest`，它做四件事：

1. 用 `FileLock(manifest_path + ".lock")` 独占，防止两个进程同时写；
2. 算 `has_derived_state`——`any(store.get_all_ids() for store in stores)` 或任一 legacy 路径存在（legacy 是 `graph.pickle` 与 `chunk_metadata.json`）；
3. 若 manifest 已存在：读出旧值，与现值全字典 `!=` 比较，不等且**不满足**"允许空改"时抛 `StateConsistencyError`；相等就直接 `return`，什么都不写；
4. 若 manifest 不存在但有派生状态：抛"这份索引早于 schema manifest"的错误；否则写 `manifest_path + ".tmp"` 再 `os.replace` 原子替换，`finally` 里清残留 tmp。

第三条那个"允许空改"是唯一的豁免口，由调用方传 `allow_empty_rewrite=self.global_config.force_openie_from_scratch`。它的语义很窄：**只有在你要求强制重抽、且当前库里一条向量都没有、legacy 文件也都不存在时**，才允许把 manifest 改成另一个版本。回归测试 `test_forced_online_reextraction_rewrites_only_empty_offline_manifest` 守的就是这个窄口——离线跑完留下空图，切换在线强制重抽，第一次失败让 chunk 库有数据而 entity/fact 库仍空，第二次成功后才把 `openie.producer.mode` 从 `offline` 改写为 `online`。

### 第六步：同一把签名还写进 OpenIE provenance

`index_identity` 出现在第二处：`_openie_state_identity()` 的最后一行 `"explicit_identity": getattr(self, "index_identity", None)`。这个函数的另外十一个键（`model_name`、三个 Azure 字段、`temperature`、`seed`、`response_format`、两个 token 上限、`prompt_schema`、`text_preprocessor`）描述"抽取器是谁"，加上 identity 就变成"抽取器是谁 + 你承诺的索引版本"。

`_validate_openie_provenance` 的比对分两段：先比 `provenance.get("identity") != self._openie_state_identity()`，不等就抛"missing or incompatible"；再比 `producer` 子字典，不等则先看是否属于"离线→在线"的阶段跃迁（`stored_producer.get("mode") == "offline" and current_producer["mode"] == "online"`），是跃迁就放行，否则抛"producer changed"。

所以同一份 `index_identity` 被两套门禁同时消费：manifest 那套在你**初始化**时比对（离线模式除外），openie provenance 那套在你**读取旧抽取结果**时比对。这也解释了为什么测试里只要改 `index_identity` 就会撞 `StateConsistencyError`——路径不止一条，先撞到哪条取决于构造函数走到哪一步。

### 第七步：close 的释放顺序与 id 去重

`close()` 的写法是"收集 → 遍历 → 按 `id` 去重"：

```python
resources = [chunk_embedding_store, entity_embedding_store, fact_embedding_store]
if getattr(self, "_owns_embedding_model", False): resources.append(embedding_model)
if getattr(self, "_owns_openie", False): resources.append(openie)
if getattr(self, "_owns_llm_model", False): resources.append(llm_model)
closed_ids = getattr(self, "_closed_resource_ids", set())
for resource in resources:
    if resource is None or id(resource) in closed_ids: continue
    close = getattr(resource, "close", None)
    if callable(close): close()
    closed_ids.add(id(resource))
self._closed_resource_ids = closed_ids
```

三个细节。**其一**，三个嵌入库无条件关闭——因为它们从不接受注入，`get_embedding_store` 永远由类自己调。**其二**，`_owns_*` 为假的对象直接不进 `resources`，所以"注入的对象不被关闭"这条纪律是结构性的，不靠实现方自觉；`test_hipporag_close_preserves_injected_models` 断言的正是注入的 LLM 与 embedding 的 `close_count == 0`。**其三**，`closed_ids` 让 `close()` 幂等：`test_hipporag_close_closes_owned_openie_once` 连调两次，只关一次。

`_construct_or_cleanup` 把 `close()` 接到构造失败路径上：

```python
def _construct_or_cleanup(self, factory):
    try:
        return factory()
    except Exception:
        self.close()
        raise
```

`graph`、三个库、`openie`、`embedding_model`、`prompt_template_manager`、`rerank_filter`、`chunk_metadata` 的构造都走它。`test_constructor_failure_closes_owned_llm` 让 `_get_embedding_model_class` 抛错，断言此前建好的 `llm_model` 被关一次——因为 LLM 走的是 `_construct_or_cleanup(lambda: _get_llm_class(...))`，而它已经成功返回并被挂在 `self.llm_model` 上，`close()` 时 `_owns_llm_model` 为真。

这里有个"所有权在失败路径上提前生效"的细节：`self._owns_llm_model` 在 LLM 构造**之前**就被赋值（在线分支那行复合赋值从左到右先算布尔、再算 `self.llm_model`）。所以 `close()` 在 LLM 造好之后、`embedding_model` 造失败时能正确关闭它；如果赋值顺序反过来，`close()` 就会看到一个 `None` 或一个假的 `False`。

### 第八步：StandardRAG 为什么没有这条路

`StandardRAG.__init__` 有十三个参数，全是配置类：`global_config`、`save_dir`、`llm_model_name`、`embedding_model_name`、`llm_base_url`、`azure_endpoint`、`azure_embedding_endpoint`、`azure_api_version`、`azure_chat_deployment`、`azure_embedding_api_version`、`azure_embedding_deployment`、`embedding_base_url`、`embedding_provider`。**没有 `extraction_llm`、没有 `qa_llm`、没有 `embedding_model`、没有 `text_preprocessor`、没有 `index_identity`**。

原因很直接：`StandardRAG` 不做 OpenIE，只需要一个 LLM 和一个 embedding 实现，两个都由 `_get_llm_class` / `_get_embedding_model_class` 按配置路由构造，不留接管口。它的 manifest 也因此只有四个顶层键：`schema_version`、`rag_type`（`"standard"`）、`embedding`（同样 13 键）、`embedding_model_class`（类身份，摆在顶层而不是 `components` 下面）。

这个对比很能说明设计者的意图：**责任绑定只在"允许接管"的类上出现**。`StandardRAG` 不需要人签名，因为它不给人注入的机会；`HippoRAG` 需要，因为它的四个注入点能把任意实现塞进索引生产链。`StandardRAG` 的 `close()` 也更朴素——只有三个资源（chunk 库、embedding、LLM），没有 `_owns_*` 判断，因为它的资源全是自己造的。

### 第九步：图构造参数为什么也进了 manifest

`graph_construction` 只有三个键，其中 `synonymy_edge_sim_threshold` 是唯一一个"改了不影响向量空间、却能影响图"的参数。它被放进 manifest 是有代价的：`test_synonym_graph_configuration_is_part_of_index_identity` 用同一份 `index_identity`、只改这个阈值，断言第二次 `_validate_or_create_index_manifest()` 抛 `StateConsistencyError`。也就是说调阈值不能靠改配置热切换，必须换 `save_dir` 或清索引。

这条边界的意义在于划清"谁是索引身份"的两层：**向量层**（13 键）与**图层**（`graph_construction` + `is_directed_graph`），而 `index_identity` 是横跨两层的第三层——它不描述任何具体参数，只描述"人认为这份索引属于哪个版本"。三层用同一个 `!=` 比较，但只有第一层有 `embedding_index_identity` 这个专门函数生成。

### 第十步：读写窗口由 FileLock 与原子替换共同封住

manifest 的写不是"打开文件写字符串"，而是三步：`FileLock(manifest_path + ".lock")` 独占 → 写 `manifest_path + ".tmp"` → `os.replace` 覆盖真身。这三步各自解决一个具体问题。

`FileLock` 解决的是**两个进程同时以同一份 `save_dir` 启动**。这在服务化部署里很常见：一个 web 进程和一个离线批处理进程共享同一个 `outputs/`，各自都要在启动时确认索引身份。没有锁的话，两边都会读到"文件不存在"，然后都执行写入，后写的那个静默覆盖前者。锁文件与被锁目标同目录，命名是 `index_manifest.json.lock`，因此它天然跟着 `working_dir` 走，不会串到别的索引。

`tmp + os.replace` 解决的是**读到半截 JSON 的窗口**。如果直接往 `index_manifest.json` 写，写了一半时被另一个进程读到，`json.load` 会抛 `JSONDecodeError`，而 `validate_or_create_index_manifest` 把这个异常包成了 `StateConsistencyError("Cannot read index manifest ...")`——用户看到的会是"manifest 损坏，请用新的 save_dir"，而真实原因只是另一个进程正在写。用临时文件再原子替换，读到真身的时刻它要么是旧的完整内容、要么是新的完整内容。`finally` 里那句 `os.unlink` 是给"写入过程中抛异常"准备的：既然真身没被改，临时文件就是垃圾。

值得注意的是 `os.replace` 的语义依赖平台：POSIX 上是同文件系统内的原子 rename，Windows 上也是原子替换但要求目标文件不被其他句柄独占打开。源码没有为此做额外防护——它依赖 `FileLock` 把并发写者挡在门外，只需要保证"没有别人正拿着这个文件句柄"。这也是为什么读旧 manifest 的那段代码**在锁内**：如果读在锁外，就会与另一个进程的 `os.replace` 竞争，虽然多数时候能读到完整旧文件，但没有保证。

把这四件事排成顺序，就是一次完整的 manifest 生命周期：进锁 → 读旧值（可能不存在）→ 若存在且相等则直接返回（不写）→ 否则检查豁免条件 → 写 tmp → `os.replace` → 清残留 → 出锁。返回那条路径值得单独强调：**内容完全相同时不写盘**，所以正常启动不会产生任何磁盘写，也不会更新 `mtime`。这让"manifest 的修改时间"成为一个可信的信号——它只在你真的改了索引身份时变。

### 第十一步：三条错误出口各自对应一种"历史遗留"

`validate_or_create_index_manifest` 里三处 `StateConsistencyError` 的消息措辞不同，因为它们治的是三种不同的病。

第一条是 `Cannot read index manifest {path}: {exc}. Restore it or use a fresh save_dir.`——文件存在但读不出来，可能是手工编辑坏、可能是磁盘写入时断电。这条属于"文件层面损坏"。

第二条是 `Index schema/config mismatch in {path}. Use a fresh save_dir for a full rebuild.`——这是唯一的"正常业务失败"：manifest 能读、内容也完整，只是与当前配置或当前 `index_identity` 不相等。用户改模型、改阈值、改签名，撞到的都是这一条。

第三条是 `This index predates its schema manifest and cannot be matched to the current embedding configuration safely. Use a fresh save_dir for a full rebuild.`——manifest **不存在**，但 `has_derived_state` 为真（三库里已有向量，或 `graph.pickle` / `chunk_metadata.json` 存在）。这条治的是"老版本遗留索引"：在引入 manifest 之前的版本只写了向量与图，没有身份文件，于是系统面对一份有数据却无法验明身份的目录，选择拒绝而不是猜测。

三条消息都以 `Use a fresh save_dir ...` 收尾，这个一致性不是巧合——它是这套设计唯一给出的修复路径。系统从不自动迁移、不自动删除、不自动重建，因为任何自动化都可能把用户唯一的一份索引销毁。

<figure class="wiki-viz" data-viz="hipporag-manifest-components" data-kind="collection-state" data-title="index_manifest.json 的四类生产者身份与 13 键向量空间指纹：哪一格是人填的，哪一格在离线模式下是 null"></figure>

## 一次操作里数据怎么变

拿"注入自定义 embedding + 第一次跑通 + 升级模型"这条真实链路走一遍。

| 步 | 动作 | `index_identity` | `components.explicit_identity` | 磁盘 / 结果 |
|---|---|---|---|---|
| 0 | 起点：空 `save_dir` | — | — | 无目录 |
| 1 | `HippoRAG(global_config=cfg, embedding_model=MyEmbedding())` | `None` | — | — |
| 2 | `global_config.validate()` 通过 | `None` | — | — |
| 3 | 第一条判据：`index_identity is None` → 跳过 | `None` | — | — |
| 4 | `injected_index_producer` = `embedding_model is not None` → 真 | `None` | — | — |
| 5 | 第二条判据命中 → `ValueError: index_identity is required ...` | `None` | — | **没有目录，没有副作用** |
| 6 | 改传 `index_identity="v1"`，重跑 | `"v1"` | — | — |
| 7 | 两条判据都过；`text_preprocessor` 兜底成 `TextPreprocessor()` | `"v1"` | — | — |
| 8 | 建 `working_dir`，路由 LLM（没注入 → 自己造，`_owns_llm_model=True`） | `"v1"` | — | 目录出现 |
| 9 | `openie` 分支（在线）→ `_owns_openie=True`，但 `OpenIE` 无 `close` | `"v1"` | — | 资源在内存 |
| 10 | `graph` 构造，三个嵌入库存根 | `"v1"` | — | 三个子目录 |
| 11 | `_validate_or_create_index_manifest()`：manifest 不存在、无派生状态 → 直接写 | `"v1"` | `"v1"` | `index_manifest.json` 落盘 |
| 12 | `index(docs)` → 抽 OpenIE、写 `openie_state.json`，provenance 里带 `"explicit_identity": "v1"` | `"v1"` | `"v1"` | 两份状态互相对齐 |
| 13 | 升级模型（1024→768），仍写 `index_identity="v1"` → 第三次构造 | `"v1"` | 旧值 `"v1"` | 新 manifest 与旧完全相同 |
| 14 | 比对结果：全字典相等 → 直接 `return`，**不报错** | `"v1"` | `"v1"` | 复用旧索引，检索语义已错位 |
| 15 | 改成 `index_identity="v2"` → 第四次构造 | `"v2"` | 旧值 `"v1"` | 全字典不等 |
| 16 | `has_derived_state` 为真、`allow_empty_rewrite` 为假 → 抛 `StateConsistencyError: Index schema/config mismatch` | `"v2"` | 旧值 `"v1"` | 目录仍在，索引拒用 |

四点值得拆开看。

**第一，第 5 步的"没有副作用"是靠位置保住的。** identity 判据读完就抛，前后只有变量赋值与一次 `text_preprocessor` 兜底。如果这段逻辑被挪到 `os.makedirs` 之后，用户第一次试错就会留下一个空 `working_dir`，而下次启动的 `force_index_from_scratch=False` 逻辑还要面对这个半成品目录。

**第二，第 14 步说明"签名一致"才是真正的保护，而不是"有签名"。** 你升级模型却复用 `"v1"`，系统会认为一切正常。这是责任绑定的必然代价：它把"是否兼容"的判断权交给了人，自己只做字符串比较。想让它替你把关，就得让字符串随模型版本变化——把维度、权重版本、日期拼进去，例如 `"my-embed-1024-v3-20261213"`。

**第三，第 16 步的错误消息只说了"不匹配"，没说是哪一格不匹配。** `validate_or_create_index_manifest` 做的是整字典 `!=`，没有逐键 diff。想定位差异必须自己读 `index_manifest.json` 和自己的 manifest 字典对比。这是刻意保持的简单实现——逐键 diff 需要处理嵌套字典与列表，错误消息会迅速膨胀。

**第四，第 12 步之后还有第二道门。** 即使 manifest 对上了，`_openie_provenance_for_manifest()` 在读取 `openie_state.json` 时会拿 `payload["provenance"]` 里的 identity 与当前 `_openie_state_identity()` 比一次。所以改 `index_identity` 实际上会同时打破两份状态的一致性，只是先撞到哪一道取决于 manifest 是否已存在。

### 从零到一次成功复用，最少需要做什么

把上面的链路折成一份可执行的清单，四步：

1. 准备一个能自证版本的字符串（例如 `f"my-embed-{dim}-{weights_sha[:8]}"`），不要写死常量；
2. 四个注入点任一被使用时，把它传给 `index_identity`；
3. 第一次构造跑通，确认 `working_dir/index_manifest.json` 出现，且 `components.explicit_identity` 等于你的字符串；
4. 之后每次换模型/换维度/换预处理器，都换字符串；想省事就换 `save_dir`。

第三步的确认很重要，因为它是唯一能验证"责任绑定确实生效"的观测点——错误消息只告诉你失败，成功时什么都不会打印。

## 关键取舍

### 取舍一：要人填字符串，而不是让系统探测实例

代价就是前面反复出现的那件事：门禁只管"表态"，不管"诚实"；用户可以用一个永远不变的常量把保护彻底架空。而且这个要求对最简单的用法（只注入一个本地 embedding）也一视同仁——你只接管一个组件，也要背整个索引的命名责任。

换一条路：让系统在构造后做一次**探针编码**，拿一个固定字符串过一遍 `batch_encode`，用返回维度 + 数值哈希当 identity。会怎样：不需要人填任何东西，且能真实发现维度变化。代价是每次启动都要多一次编码调用（内网服务慢的话是秒级），而且探针向量本身可能不覆盖语义空间的变化（同维度换权重，探针哈希可能相同）。**用"人填一个字符串"换掉"每次启动一次探针编码"**，在"启动要快、失败要早"的约束下是合理选择。

### 取舍二：类身份 + 人工签名，而不是要求实现方提供 `identity()`

代价是 `BaseEmbeddingModel` / `BaseLLM` / `BaseTextPreprocessor` 三个基类都没有 `identity()` 抽象方法，想给自定义实现加自证能力只能靠外部字符串。默认的 `TextPreprocessor` 与官方 embedding 实现也都没有。

换一条路：给三个基类各加一个 `def identity(self) -> str: ...`，默认实现返回类名，自建实现可以覆盖成"类名+维度+版本"。会怎样：责任从调用方移回实现方，语义上更正确，`components` 那三格会从"类身份"升级成"实例身份"。代价是**破坏所有现有实现的契约**——`FakeEmbeddingModel`、`CloseTracker`、测试里的各种 `SimpleNamespace` 全都要补方法，否则 `AttributeError`；而 `SimpleNamespace` 这种鸭子类型对象压根没法要求它实现抽象方法。**用"外部字符串 + 弱类身份"换掉"强契约"**，代价是责任错位，收益是所有鸭子类型对象都能直接注入。

### 取舍三：整字典相等，而不是逐键 diff

代价是错误消息只有一句话，定位差异要靠人肉读 JSON。多一层嵌套（`components`、`openie`、`graph_construction`）时，人眼对比尤其痛苦。

换一条路：写一个递归 diff，报出"`components.explicit_identity` 从 v1 变成 v2"。会怎样：排错体验大幅提升，但 `validate_or_create_index_manifest` 会从三十行变成上百行，还要处理"键在一边有、另一边没有"、"类型不同怎么报"这些情况。**用"一句 mismatch"换掉"一个递归 diff 器"**，在一个只有四五处错误出口的函数里是克制。

### 取舍四：Identity 必须在第一个副作用之前，代价是它不能引用构造结果

代价是 `index_identity` 不能写成"自动包含 `embedding_model.embedding_dim`"——那个维度要等对象构造完才知道，而 identity 检查在构造组件之前。所以它只能是纯输入。

换一条路：把 identity 检查挪到 `embedding_model` 造好之后，允许 `index_identity=None` 时自动派生 `f"{class}:{dim}"`。会怎样：省掉人填字符串的负担，但失去了"注入检查在最前面"的全部好处——错误会发生在建目录、造 LLM 之后，而且 `_owns_*` 与 `_construct_or_cleanup` 的清理路径都要跟着重排。**用"identity 只能是纯输入"换掉"自动派生"**，保住了"最便宜的失败在最前面"。

## 边界与常见误解

**误解一：以为 `index_identity` 会替代 `embedding_index_identity`。** 不会，两者是并列的两格。manifest 里 `embedding` 是 13 键的自动指纹（来自 `BaseConfig`），`components.explicit_identity` 是人工签名。哪怕你给了 identity，改 `embedding_base_url` 仍然会因为 `base_url` 那一格不同而触发 mismatch。identity 补的是"配置管不到的部分"，不是"配置的替代品"。

**误解二：以为只注入 `qa_llm` 不需要 identity。** 需要。判据是 `embedding_model is not None or extraction_llm is not None or text_preprocessor is not None or (qa_llm is not None and extraction_llm is None)`，第四段专门覆盖"只给 qa_llm"这种情形——因为在线分支里 `extraction_llm = extraction_llm or self.llm_model`，你的 QA 模型会顺带成为抽取模型，也就是索引生产者。反过来，**同时**给了 `extraction_llm` 与 `qa_llm` 时，前三段已经为真，第四段不再关键。

**误解三：以为 `openie_mode="offline"` 时注入 embedding model 也需要 identity，而且会被校验。** 前半句对，后半句错。`injected_index_producer` 的计算与 `openie_mode` 无关，所以离线模式下传 `embedding_model=...` 仍然要求 identity；但离线分支立刻把 `self.embedding_model` 置 `None`，并且跳过整个 `_validate_or_create_index_manifest()`。结果是：**你被要求为一个不会被使用的组件签名，而这个签名不会被写进任何文件**。这是要求与验证的一处脱钩，读代码时容易漏。

**误解四：以为空字符串等价于没传。** 不等价。`index_identity=""` 会命中第一条判据抛"must be a non-empty string when provided."，而 `index_identity=None` 在没注入时完全合法。`"   "`（纯空白）同理被拒。判据用的是 `not index_identity.strip()` 而不是 `index_identity == ""`，所以所有空白字符都被覆盖。

**误解五：以为 `index_identity` 是 `BaseConfig` 的字段。** 不是。它是 `HippoRAG.__init__` 的关键字参数，**不进** `BaseConfig`、不进 `asdict`、不进 `redact_config` 的日志快照。所以你在日志里看不到它——`logger.debug` 打的是 `redact_config(asdict(self.global_config))`，identity 不在其中。想审计它只能读 `index_manifest.json`。

**误解六：以为 `StandardRAG` 也支持注入。** 不支持。它的十三个参数全是配置类，没有 `extraction_llm` / `qa_llm` / `embedding_model` / `text_preprocessor` / `index_identity`。它的 manifest 里也没有 `components` 与 `explicit_identity`，取而代之的是顶层的 `embedding_model_class`。走 `StandardRAG` 时你能控制的只有配置指纹。

**误解七：以为注入的对象会在 `close()` 时被关闭。** 不会。三个 `_owns_*` 标记决定谁被关：注入的 LLM 与 embedding 不进 `resources`，`test_hipporag_close_preserves_injected_models` 断言其 `close_count == 0`；三个嵌入库则无条件关闭（它们从来不能注入）。所以如果你注入的 embedding 背后有连接池，必须自己在 `with` 结束后关——`HippoRAG` 不会替你关。

**误解八：以为 `_owns_openie=True` 意味着 `openie` 一定会被关。** 在线模式下 `openie` 是 `OpenIE` 实例，而 `OpenIE` 类没有 `close` 方法，`getattr(resource, "close", None)` 拿到 `None` 后直接跳过。真正有 `close` 的是两个离线类。所以"所有权标记为真"与"实际发生关闭"之间还隔着一层 `hasattr` 检查。

**误解九：以为 identity 只影响嵌入库。** 它还写进 `openie_state.json` 的 `provenance.identity`。`_openie_state_identity()` 的十二个键里最后一个就是 `explicit_identity`，`_validate_openie_provenance` 会拿它与当前值比。改 identity 之后，哪怕你把三个嵌入库目录删光，只要 `openie_state.json` 还在，读旧抽取结果时仍会撞 `StateConsistencyError`。

**误解十：以为改了 `index_identity` 会重建索引。** 不会。它只会让构造失败（`StateConsistencyError`）。想真正重建必须换 `save_dir`、或删除 `working_dir`、或让 `force_index_from_scratch=True`（图形状态那侧）配合一个空库。错误消息里写的正是 "Use a fresh save_dir for a full rebuild."——系统只负责拒绝，不负责清理。

<figure class="wiki-viz" data-viz="hipporag-identity-gate" data-kind="state-diff" data-title="两次构造的状态差异：缺 identity 时零副作用失败，改 identity 后旧 manifest 拒用"></figure>

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/hipporag/HippoRAG.py` | `HippoRAG` | 二十个形参里的五个注入点 + 两条 identity 判据 + 三个 `_owns_*` 标记 |
| `src/hipporag/HippoRAG.py` | `_validate_or_create_index_manifest` | 组装八键 manifest，`components` 四格与 `explicit_identity` 在此写入 |
| `src/hipporag/HippoRAG.py` | `close` | 按 `_owns_*` 收集资源，`_closed_resource_ids` 做幂等 |
| `src/hipporag/utils/state_utils.py` | `component_class_identity` | `__module__ + __qualname__`，只有类级的自动身份 |
| `src/hipporag/utils/state_utils.py` | `embedding_index_identity` | 13 键向量空间指纹，含两个 SHA256 指纹键 |
| `src/hipporag/utils/state_utils.py` | `validate_or_create_index_manifest` | FileLock + tmp 原子替换 + 三条 `StateConsistencyError` 出口 |
| `src/hipporag/utils/state_utils.py` | `StateConsistencyError` | 继承 `RuntimeError`，索引复用失败的统一异常 |
| `src/hipporag/preprocessing.py` | `BaseTextPreprocessor` | 注入点的抽象契约，只有 `preprocess` 一个方法 |
| `src/hipporag/preprocessing.py` | `TextPreprocessor` | 默认兜底实现，一文档一块 |
| `src/hipporag/embedding_model/base.py` | `BaseEmbeddingModel` | 注入点的抽象契约，`close` 是 no-op 默认实现 |
| `src/hipporag/embedding_store.py` | `get_embedding_store` | 三个嵌入库的唯一构造入口，从不接受注入 |
| `src/hipporag/StandardRAG.py` | `StandardRAG` | 反例：十三个纯配置参数，没有注入点与 `index_identity` |

## 参考

- [HippoRAG 官方仓库](https://github.com/OSU-NLP-Group/HippoRAG)：`HippoRAG.__init__` 的注入参数、`index_manifest.json` 的完整结构，以及 `tests/test_regressions.py` 里那几条守 identity 与 close 语义的用例。
- [Python `hashlib` 文档](https://docs.python.org/3/library/hashlib.html)：`sha256(...).hexdigest()` 的确定性，以及为什么 `embedding_index_identity` 要对 endpoint 元组做 `json.dumps(..., sort_keys=True)` 再哈希。
- [filelock 项目文档](https://py-filelock.readthedocs.io/en/latest/)：`FileLock` 的跨进程语义，是 `validate_or_create_index_manifest` 能安全并发写 manifest 的前提。
- [Python `dataclasses` 文档](https://docs.python.org/3/library/dataclasses.html)：`asdict` 的递归行为，解释了为什么 `explicit_identity` 作为构造参数而不是配置字段、不会被 `asdict` 带进日志。

## 与主核 / AI 的关系

主核的索引是"配置一改就重建"的形态：索引目录名由参数拼出来，配置变了目录名就变了，不存在"复用一份与配置不符的索引"这种状态。对照这一页，五条工程启示：

1. **可注入的实现必须配一个可声明的身份。** 只要系统允许外部对象进入生产链，就一定存在"系统算不出的那一部分身份"，唯一稳妥的做法是要求调用方显式声明，而不是猜。声明本身的诚实度无法自动校验——但"必须表态"这个门槛已经拦住了绝大多数无意的复用。
2. **自动身份用能稳定序列化的东西，别用实例状态。** 类身份（模块名 + 类名）粗糙但永远算得出来；实例指纹看起来更精确，却会因为客户端连接、权重对象而不可序列化。粗糙的自动身份 + 精确的人工签名，比"试图精确但经常失败"的自动身份更可靠。
3. **门禁要放在第一个副作用之前。** identity 检查在建目录之前，失败不留痕；manifest 校验在建库之后，失败留一堆空目录。同一个系统里两种失败形态的差别，只来自这两段代码的位置。
4. **所有权标记要与实际释放能力对齐。** `_owns_openie=True` 遇上没有 `close` 的类就变成空声明。给 agent 写资源管理时，所有权判断和释放动作必须是同一个对象上的同一件事，否则标记为真的资源可能从未被释放。
5. **"要求"和"验证"不能脱钩。** 离线模式下要求 identity 却不写 manifest，是一个真实的缺口：要求变成了纯仪式。任何"必须提供某字段"的规则，都要能回答"它在哪里被读、被比、被执行"，否则它只会训练用户走捷径。
