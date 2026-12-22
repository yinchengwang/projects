---
project: chroma
feature: embedding-function-protocol
title: EmbeddingFunction 协议：文本到向量的统一接口，注册表与集合按同一约定调用
page_type: feature
schema_version: 2
refs:
  - path: chromadb/api/types.py
    symbols: [EmbeddingFunction, __init_subclass__, embed_query, embed_with_retries, name, build_from_config, get_config, is_legacy, validate_embedding_function, normalize_embeddings, validate_embeddings, DefaultEmbeddingFunction]
  - path: chromadb/utils/embedding_functions/__init__.py
    symbols: [known_embedding_functions, register_embedding_function, config_to_embedding_function, _all_classes, get_builtins]
  - path: chromadb/api/models/CollectionCommon.py
    symbols: [CollectionCommon, _embed, _embed_record_set, _embed_search_string_queries]
  - path: chromadb/api/collection_configuration.py
    symbols: [collection_configuration_to_json, validate_embedding_function_conflict_on_create, validate_embedding_function_conflict_on_get, overwrite_embedding_function]
  - path: chromadb/utils/embedding_functions/config_validation.py
    symbols: [validate_embedding_function_config_is_safe, _LOCAL_MODEL_LOADER_EMBEDDING_FUNCTIONS]
  - path: chromadb/test/ef/test_custom_ef.py
    symbols: [CustomEmbeddingFunction, CustomEmbeddingFunctionWithRegistration, test_custom_ef_registration]
---

# EmbeddingFunction 协议：文本到向量的统一接口，注册表与集合按同一约定调用

## 先讲个场景

一个团队先用本地模型做原型，后来决定把嵌入换成某家厂商的远程 API；再后来，他们想让一批自定义中文语料经由内部推理服务出向量，顺便把「查询用一句短话、文档用带标题的长段」这种非对称编码也支持起来。如果向量数据库把「怎么算向量」焊死在写入路径里，每次换模型都要改库代码、改存储格式、重建调用点。

Chroma 的做法是先抽出一个协议：任何能把输入变成向量列表的对象，只要满足 `EmbeddingFunction` 的约定，集合就能拿它当嵌入函数用。协议本体在 `chromadb/api/types.py` 的 `EmbeddingFunction` 类里，配套的注册表与工厂在 `chromadb/utils/embedding_functions/__init__.py`，集合调用它的位置在 `CollectionCommon._embed`。这一页把协议本身讲透：它规定哪些方法、基类在子类化时自动往 `__call__` 上包了什么、注册表与工厂怎么让「按名字找回实现」这件事成立、集合在写入与查询时走的是哪条分支、以及配置持久化时靠哪些方法把「我是谁」序列化进集合配置。

## 一句话职责

`EmbeddingFunction` 定义「一批输入进、一批向量出」的统一调用约定，并顺带规定命名、可重建配置与向量规范化；`register_embedding_function` 把类按 `name()` 放进进程级字典 `known_embedding_functions`，`config_to_embedding_function` 与集合配置序列化从字典按名取类、调 `build_from_config` 重建实例；集合的 `_embed` 只按协议调 `embed_query` 或 `__call__`，不关心背后是本地模型还是远程 API。

## 机制是什么

### 它解决什么

**第一，把嵌入算法从存储与索引中解耦。** Chroma 的段、索引、查询编排只处理 `Embeddings`（每个元素是 `np.ndarray`）；文本怎么变成这些数组由嵌入函数回答。`CollectionCommon` 的 `_embed_record_set` 找到记录集里第一个非空的可嵌入字段，交给 `_embed` 调用嵌入函数，之后写路径与索引路径走的是同一套逻辑，与换不换模型无关。

**第二，统一调用约定并在子类化时强制规范化。** `EmbeddingFunction.__init_subclass__` 会把每个子类的 `__call__` 替换成一层包装：先调原方法拿结果，再断言非 `None`，然后经 `normalize_embeddings` 与 `validate_embeddings` 整理成 `list[np.ndarray]`。这就解释了为什么测试里的自定义函数可以只返回 `[1, 2, 3]` 的普通列表，调用方拿到的却是 `array([1., 2., 3.], dtype=float32)`——包装层替它做了 float32 转换。包装发生在类创建时，所以任何实现 `__call__` 的子类都自动带这层校验，不需要在每个实现里重复写。

**第三，用名字和配置实现「持久化后可重建」。** 集合配置 JSON 里不只存模型参数，还存函数类的 `name()` 与 `get_config()`；配置反序列化时按名到 `known_embedding_functions` 找类，再调 `build_from_config(config)` 重建一个活对象。`validate_embedding_function` 则检查 `__call__` 的参数名是否与协议一致——它比较的是 `signature(...).parameters.keys()`，要求子类方法参数名为 `(self, input)`，否则 `ValueError`。

**第四，给查询非对称模型留了独立入口。** 协议的 `embed_query(input)` 默认直接调 `self.__call__(input)`；训练时区分文档与查询的模型（例如 Jina 的 `JinaEmbeddingFunction` 重写了 `embed_query`）可以覆盖它。集合的 `_embed(is_query=True)` 会调 `embed_query`，写入侧传 `is_query=False` 或不传，使两套编码在同一个协议里共存。

**第五，集中注册同名实现。** 用户用 `@register_embedding_function` 装饰自己的类后，只要 `name()` 返回字符串，类就进了 `known_embedding_functions`；`config_to_embedding_function` 从集合配置读名字与 `config` 字段、先过安全检查、再 `build_from_config`。这样 `Collection` 重建、跨进程重开以及 schema 里存储的函数配置都能靠一个名字找到实现。

### 它不解决什么

**其一，不做向量质量与维度一致性检查。** `validate_embeddings` 只验类型、非空、一维数组与允许的 dtype（`float16`、`float32`、`float64`、`int32`、`int64`），不检查维度是否与集合已有向量匹配，也不检查是否已归一化。换模型导致维度变化时，错误由索引层或写入层暴露，而不是协议层。

**其二，不负责自动注册。** 定义了 `EmbeddingFunction` 子类但没有 `@register_embedding_function`，它照样能实例化、能作为对象传给集合，但不会被写进 `known_embedding_functions`。测试 `test_custom_ef_registration` 把这一点钉死：未注册的 `CustomEmbeddingFunction` 不在字典里，注册的 `CustomEmbeddingFunctionWithRegistration` 才在。

**其三，不承诺自定义类是「legacy 之外都自动安全」。** 安全校验只针对名字在 `_LOCAL_MODEL_LOADER_EMBEDDING_FUNCTIONS` 里的实现拒绝 `trust_remote_code`，并不审查其他类的任意代码执行。

**其四，不把稀疏嵌入纳入同一协议。** 稀疏向量走的是 `SparseEmbeddingFunction`，返回 `SparseVectors`，注册表是另一个字典 `sparse_known_embedding_functions`，两套并行，不能把稀疏函数塞进 `known_embedding_functions`。

### 上下游是谁

上游是集合与集合配置：`CollectionCommon.__init__` 校验 `embedding_function` 签名并存进 `self._embedding_function`；`collection_configuration.py` 的序列化把 `ef.name()`、`ef.get_config()` 写进 `type: known` 的配置块并顺手 `register_embedding_function(type(ef))`；反序列化按名查找并 `build_from_config`。下游是具体厂商或本地的实现类：`OpenAIEmbeddingFunction`、`CohereEmbeddingFunction`、`JinaEmbeddingFunction`、`ONNXMiniLM_L6_V2`、`DefaultEmbeddingFunction`……它们各自实现 `__call__`、`name`、`get_config`、`build_from_config`，配置文件里 `known_embedding_functions` 字典把 `"openai"`、`"jina"`、`"default"`、`"onnx_mini_lm_l6_v2"` 等名字映射到这些类。测试里又用 `MockEmbeddingFunction` 直接塞进字典来替换默认实现，这依赖的正是「运行时查字典」而不是「静态导入」。

<figure class="wiki-viz" data-viz="chroma-ef-relate" data-kind="graph-relate" data-title="EmbeddingFunction 协议的指向关系：谁持有谁、谁调谁"></figure>

## 数据结构长什么样

### 协议类本身没有实例字段

`EmbeddingFunction` 继承 `typing.Protocol[D]`，装饰了 `@runtime_checkable`，是一份「结构性子类型」约定：任何拥有同样方法集合的类都算它的实现，不要求显式继承。协议本身不定义 `__init__` 必须存什么字段，但基类提供了一个带告警的 `__init__(self, *args, **kwargs)`：子类没实现 `__init__` 而被调用时，发 `DeprecationWarning`（「This will be required in a future version」）。

### 协议规定的方法清单

协议要求（或提供默认实现）的方法可以按「做什么」分成四组：

| 组 | 方法 | 默认行为 / 签名要点 |
|---|---|---|
| 调用 | `__call__(self, input: D) -> Embeddings` | 抽象方法；子类实现后由 `__init_subclass__` 包一层规范化与校验 |
| 查询 | `embed_query(self, input: D) -> Embeddings` | 默认 `return self.__call__(input)`；需要区分文档/查询编码的模型覆盖它 |
| 重试 | `embed_with_retries(self, input: D, **retry_kwargs)` | `retry(**retry_kwargs)(self.__call__)(input)`，重试参数由调用方决定 |
| 身份 | `name()` | 静态方法，应返回字符串；未实现时告警并返回 `NotImplemented` |
| 向量空间 | `default_space()` / `supported_spaces()` | 默认 `"l2"`；支持 `["cosine", "l2", "ip"]` |
| 配置 | `get_config()` / `build_from_config(config)` | 未实现时告警并返回 `NotImplemented`；`build_from_config` 是静态构建入口 |
| 配置更新 | `validate_config_update(old_config, new_config)` / `validate_config(config)` | 默认空操作（`return`）；用于校验配置更新与配置本身 |
| 旧版判定 | `is_legacy(self)` | `name()`、`get_config()` 或 `build_from_config(self.get_config())` 任一返回 `NotImplemented` 即为 `True` |

这些方法的默认实现里，`name`、`get_config`、`build_from_config` 三个会发 `DeprecationWarning`，说明它们「未来将成为必需」——文档字符串写的是「should be overriden」。注意目前它们不是抽象方法：不实现也能实例化，只是永远返回 `NotImplemented`，使 `is_legacy()` 判为旧版函数。

### 子类化时 `__call__` 被包成什么样

`__init_subclass__` 的写法值得逐行看：

```python
def __init_subclass__(cls) -> None:
    super().__init_subclass__()
    call = getattr(cls, "__call__")

    def __call__(self, input):
        result = call(self, input)
        assert result is not None
        return validate_embeddings(cast(Embeddings, normalize_embeddings(result)))

    setattr(cls, "__call__", __call__)
```

几个直接后果：`call` 是通过 `getattr(cls, "__call__")` 拿到的——如果子类没有自己定义 `__call__`，拿到的是 `Protocol` 上那个只写了 `...` 的占位抽象方法，调用会返回 `None` 或什么也不做，于是包装层在 `assert result is not None` 或类型校验处失败，迫使子类必须提供实现。包装函数用闭包捕获原始 `call`，所以对同一层级的子类只包一次。`normalize_embeddings` 负责把 `None` 原样返回、空输入抛 `ValueError`、把一维 `ndarray` 包成单元素列表、把二维 `ndarray` 拆成逐行列表、把 `list[float]` 包成 `np.array(..., float32)` 的单元素列表、把 `list[list[float]]` 逐行转 `float32` 数组；`validate_embeddings` 随后验证 `list/np.ndarray` 形态、非空、每个元素是 `ndarray`、不是 0 维且 `size != 0`、dtype 在白名单里。两者串在同一个返回语句里，顺序是先规范化、后校验。

这意味着协议层返回的 `Embeddings` 永远是「`ndarray` 组成的列表」，数值 dtype 多数情形是 `float32`（输入已是 `ndarray` 时原样保留其 dtype，例如 `float64`）。测试里 `LegacyCustomEmbeddingFunction` 返回 `[1, 2, 3]` 的 float32 转换结果正是这一层的产物。

### 注册表与内置类清单

`known_embedding_functions` 是一个普通的 `Dict[str, Type[EmbeddingFunction]]`，在模块导入时被填满。当前源码里能看到的关键项包括：`"cohere"`、`"openai"`、`"huggingface"`、`"huggingface_server"`、`"sentence_transformer"`、`"google_palm"`、`"google_generative_ai"`、`"google_vertex"`、`"google_gemini"`、`"google_genai"`（指向 `GoogleGeminiEmbeddingFunction` 的兼容别名）、`"ollama"`、`"instructor"`、`"jina"`、`"mistral"`、`"morph"`、`"nomic"`、`"voyageai"`、`"onnx_mini_lm_l6_v2"`、`"open_clip"`、`"roboflow"`、`"text2vec"`、`"amazon_bedrock"`、`"chroma_langchain"`、`"baseten"`、`"default"`、`"cloudflare_workers_ai"`、`"together_ai"`、`"chroma-cloud-qwen"`、`"perplexity"`。稀疏实现则放在相邻的 `sparse_known_embedding_functions` 里：`"huggingface_sparse"`、`"fastembed_sparse"`、`"bm25"`、`"chroma-cloud-splade"`、`"chroma_bm25"`。

模块还导出 `_all_classes`（一串类名字符串）与 `get_builtins()`，主要用于历史兼容；`__all__` 则把以上名字与外层导入的协议类一起重新导出，使 `from chromadb.utils.embedding_functions import EmbeddingFunction` 与从 `chromadb.api.types` 导入等价。

### 持久化配置的两种形态

集合配置里的嵌入函数块有两种 `type`。当 `ef.is_legacy()` 为真时序列化成 `{"type": "legacy"}`，不再保存名字与参数；否则序列化为 `{"name": ef.name(), "type": "known", "config": ef.get_config()}`，并立即调 `register_embedding_function(type(ef))`——这样即便这个类是从第三方模块动态定义的、之前没被注册，写入时也会尝试把它的类按名登记进当前进程的注册表。

<figure class="wiki-viz" data-viz="chroma-ef-registry-state" data-kind="collection-state" data-title="EmbeddingFunction 此刻的注册表与调用约定：字典里装着谁、方法表上有什么"></figure>

## 怎么实现的

### 定义协议与子类化包装

协议的基类声明 `class EmbeddingFunction(Protocol[D])`，`__call__(self, input: D) -> Embeddings` 是抽象方法。子类只需写 `class Foo(EmbeddingFunction[Documents]): def __call__(self, input): ...`，`__init_subclass__` 就在类创建时把 `__call__` 包成规范化版。包装层运行时做三件事：调用原实现；断言结果非 `None`；`validate_embeddings(normalize_embeddings(result))`。所以任何子类调用方拿到的都是「校验过的 `ndarray` 列表」，失败时抛 `ValueError`，比如返回空列表会命中「Expected embeddings to be a list with at least one item」。

### 查询路径与重试

`embed_query` 默认回落到 `__call__`，是个普通实例方法；需要非对称编码的实现覆盖它。集合的 `_embed(input, is_query)` 在 `is_query=True` 时调 `embed_query(input=input)`，否则调 `__call__`。`embed_with_retries` 则是 `retry(**retry_kwargs)(self.__call__)(input)`——它用 `tenacity` 的 `retry` 装饰「调用 `__call__` 这个动作」，`retry_kwargs` 由调用方传入，协议本身不给默认重试策略；同时它绕开了 `embed_query`，始终重试文档侧编码。

### 签名校验

`validate_embedding_function` 用 `inspect.signature` 比较两个参数名列表：子类的 `__call__.__class__` 上、通过 `embedding_function.__class__.__call__` 取到的类函数，与协议类的 `EmbeddingFunction.__call__`。比较的是 `parameters.keys()` 的有序列表，所以参数名必须正好是 `self`、`input`，顺序也不能换；名字不同或多了额外参数都会抛 `ValueError`，错误消息里附上协议期望的签名列表。这个函数由 `CollectionCommon.__init__` 在构造集合时对传入的 `embedding_function` 调用，集合的 `embedding_function` 字段校验器（`validate_embedding_function_field`）在 schema 场景里也会调用它，测试直接构造集合时同样经过这一关。它只管签名，不管实现是否正确。

### 注册自定义函数

`register_embedding_function` 接受可选类参数，可当装饰器用也可以直接调用。核心内部函数 `_register(cls)` 做两件事：调 `cls.name()` 拿名字；把 `known_embedding_functions[name] = cls`；任何异常被包成 `ValueError(f"Failed to register embedding function: {e}")`。它返回原类不改动。若作装饰器写法（不带参数调用），它返回 `_register` 等下一个参数。要注意它覆盖同名条目——后注册者胜出，源码里没有重复检查。

### 按名字重建与安全检查

`config_to_embedding_function(config)` 要求 `config` 含 `"name"` 字段，`name` 必须在 `known_embedding_functions` 里，值不能是 `None`；取 `ef_config = config.get("config", {})`；调 `validate_embedding_function_config_is_safe(name, ef_config)`；最后 `known_embedding_functions[name].build_from_config(ef_config)`。安全函数只在 `name` 属于 `_LOCAL_MODEL_LOADER_EMBEDDING_FUNCTIONS`（`fastembed_sparse`、`huggingface_sparse`、`sentence_transformer`）时生效：递归检查 `config.get("kwargs")` 的嵌套字典和列表，发现 `trust_remote_code` 键就抛 `ValueError("trust_remote_code is not allowed as a kwarg to prevent arbitrary remote code execution")`。对本地模型加载器而言，这个配置项会允许执行远端仓库里的代码，因此在读取集合配置时就被拒绝。

### 集合配置里的写与读对称

写配置的 `collection_configuration_to_json`：先判 `ef.is_legacy()`，真则 `{"type": "legacy"}`；否则取 `ef.name()` 与 `ef.get_config()` 组成 `known` 块，再 `register_embedding_function(type(ef))`，异常时告警并退化成 legacy。读配置的 `load_collection_configuration_from_json`（从 `chromadb/api/collection_configuration.py` 的反序列化函数）遇到 `type == "known"` 时取 `name` 到 `known_embedding_functions[ef_name]`，然后校验 `validate_embedding_function_config_is_safe` 并 `ef.build_from_config(config)`；找不到名字时抛 `ValueError("Embedding function {name} not found. Add @register_embedding_function decorator to the class definition.")`，把重建失败包成 `ValueError("Could not build embedding function ...")`。

### 创建与获取集合时的冲突判定

`validate_embedding_function_conflict_on_create` 在「函数参数里传了嵌入函数」且「`configuration` 里也带一个」时，把函数参数里的 `name()` 与配置里的 `name()` 比较；函数参数的 `name()` 为 `"default"` 时不视为冲突（视为未提供），否则名字不同就抛 `ValueError("Multiple embedding functions provided. Please provide only one. Embedding function conflict: ...")`。`validate_embedding_function_conflict_on_get` 处理持久化配置：若持久化配置里有 `persisted_ef_config` 且调用方传了嵌入函数，调用方名字又不是 `"default"`，且两者名字不同，就抛 `ValueError("An embedding function already exists in the collection configuration, and a new one is provided. If this is intentional, please embed documents separately. Embedding function conflict: ...")`。源码注释解释了「get 时用配置判断而不立即实例化」的原因：配置反序列化出错不应在 `get` 时报错，而应推迟到 `_embed` 真正要算向量时。

### 更新与覆盖配置

`overwrite_embedding_function(existing, update)` 先判旧函数是否为 legacy；若是则告警并返回旧对象，不做更新。随后比较两者的 `name()`，不同名抛 `ValueError("Cannot update embedding function: incompatible types (...)")`。同名时调用 `update.validate_config_update(existing.get_config(), update.get_config())`，再返回新函数。基类的 `validate_config_update` 默认空操作，由具体实现决定哪些字段允许变更。

### 集合端如何分派到实例

`CollectionCommon._embed` 的分支顺序有四层，理解它才能看懂自定义函数何时生效。第一层：`self._embedding_function` 非空且不是 `DefaultEmbeddingFunction`，直接用它，`is_query=True` 时调 `embed_query`，否则调 `__call__`。第二层：否则看配置里的 `config_ef = self.configuration.get("embedding_function")`，非空时同样按 `is_query` 选入口。第三层：再看 schema 里的嵌入函数覆盖或默认：`schema.keys["#embedding"]` 的 `float_list.vector_index.config.embedding_function` 优先，没有则 `schema.defaults.float_list.vector_index.config.embedding_function`；`is_query` 且对象有 `embed_query` 时调它，否则调 `__call__`。第四层：`_embedding_function` 为 `None` 抛 `ValueError("You must provide an embedding function to compute embeddings.")`，否则用 `_embedding_function`。值得注意的是第三层里 `embed_query` 是用 `hasattr` 探测的，而第一、二层直接调 `embed_query`：只有实现了协议并继承 `EmbeddingFunction` 的函数才保证有这个方法。`DefaultEmbeddingFunction` 被第一层有意排除，所以默认集合并不在集合对象上直接调用默认函数的实例，而是继续走配置或 schema；这也是配置里能写「另一套默认」的原因。

<figure class="wiki-viz" data-viz="chroma-ef-call-steps" data-kind="step-machine" data-title="子类调用 __call__ 时包装层逐帧做的四件事"></figure>

## 一次操作里数据怎么变

设用户定义了一个自定义函数类并用装饰器注册，随后把一个 `Collection` 配置为序列化再反序列化；数据流在几个对象之间这样走：

| 步 | 动作 | 数据变化 |
|---|---|---|
| 1 | `@register_embedding_function` 装饰 `MyEmbedding` | 导入时 `cls.name()` 返回 `"my_embedding"`；`known_embedding_functions["my_embedding"] = MyEmbedding`；类对象不变 |
| 2 | `MyEmbedding()` 实例化 | 走 `EmbeddingFunction.__init__` 或子类自己的 `__init__`；基类未重写时发 `DeprecationWarning` |
| 3 | 传入 `Collection(..., embedding_function=ef)` | `validate_embedding_function(ef)` 取 `ef.__class__.__call__` 的签名，比对 `["self", "input"]`；通过后 `self._embedding_function = ef` |
| 4 | 调 `ef(["hello"])` | 进入 `__init_subclass__` 包装；原 `__call__` 返回 `[1, 2, 3]` 这类 Python 列表；`normalize_embeddings` 转成 `[array([1.,2.,3.], float32)]`；`validate_embeddings` 通过；返回该列表 |
| 5 | `add(documents=["hello"])` 触发 `_embed_record_set` → `_embed` | `is_query=False`；第一层命中 `self._embedding_function`（非默认）→ 调 `__call__`；把返回的 `list[ndarray]` 交给请求的 `embeddings` 字段 |
| 6 | `query(query_texts=["hi"])` 触发 `_embed(..., is_query=True)` | 第一层命中 → 调 `ef.embed_query(input=...)`；该模型未重写时回落到 `__call__`；若重写了则走查询专用编码 |
| 7 | 写集合配置 | `collection_configuration_to_json` 发现 `is_legacy()` 为假 → 产出 `{"name": "my_embedding", "type": "known", "config": ef.get_config()}`，并 `register_embedding_function(type(ef))` 保证类在注册表里 |
| 8 | 新进程读配置 | `load_collection_configuration_from_json` 找 `known_embedding_functions["my_embedding"]` → `validate_embedding_function_config_is_safe` → `MyEmbedding.build_from_config(config)`；得到新实例，后续 `_embed` 的 `config_ef` 分支用它 |

如果第 1 步没做注册，第 7 步仍会因 `register_embedding_function(type(ef))` 在写入进程登记；但到第 8 步一旦在另一个尚未导入该类的进程里执行，字典里没有它，配置反序列化会抛「Embedding function my_embedding not found」并提示加 `@register_embedding_function`。这就是为什么自定义函数必须让类在反序列化环境里可导入、可被注册。

`embed_query` 的差异只在第 6 步体现：`is_query=True` 时 `_embed` 走 `embed_query`，该方法的默认体是 `return self.__call__(input)`。注意 `__init_subclass__` 只包装了 `__call__`，`embed_query` 不被那层包装；而 Jina 的重写实现内部自己组装请求并调用 `_convert_resp`，拿到的是 `np.stack(embeddings)` 构成的 `Embeddings`，不再经过 `__call__` 包装层的 `normalize_embeddings` 与 `validate_embeddings`。

### 一次序列化与反序列化的字段对照

把上面第 7、8 步展开成「字段到字段」的对照，可以看清为什么换模型时业务代码不用改。写入侧，`collection_configuration_to_json(config)` 先从配置参数取 `ef`（配置对象上以 `embedding_function` 这个名字登记），若为空则写 `{"type": "legacy"}`；非空时先试 `ef.is_legacy()`，为假就产出三项：`name` 取 `ef.name()` 的返回值，`type` 固定为字符串 `"known"`，`config` 取 `ef.get_config()` 的字典。随后它调 `register_embedding_function(type(ef))`，把实例背后的类登记到本进程字典，使同一进程内后续按名查找一定成功。若 `name()` 或 `get_config()` 抛异常，它告警并把该函数降级记为旧版配置。整个过程不保存 `ef` 对象本身，也不保存模型权重或向量维度，所以配置 JSON 很小、可跨语言传递、可按名字重建。

读取侧，配置反序列化以 `type` 字段先分叉：`legacy` 只发出弃用警告并把 `ef` 置空，意味着「没有可重建的函数」；`known` 则从 `name` 查 `known_embedding_functions`，查不到时错误信息会提示在类定义上加 `@register_embedding_function` 装饰器，然后调 `validate_embedding_function_config_is_safe(name, config)` 做安全检查，最后调该类的 `build_from_config(config)`。重建后的实例与写入侧那个 `ef` 是不同对象，行为一致是因为二者出自同一个类、读同一份配置。集合新建或获取时，`validate_embedding_function_conflict_on_create` 与 `validate_embedding_function_conflict_on_get` 又会在「配置里记录的 `name`」与「调用方传来的 `name()`」不一致时抛冲突错误，避免同一个集合名混用两个不同嵌入空间。

### 签名校验、规范化与校验的具体输入输出

`validate_embedding_function` 的输入是一个对象，它不调用对象，只读 `embedding_function.__class__.__call__` 的 `inspect.signature`。若子类方法写成 `def __call__(self, input)`，参数键列表为 `['self', 'input']`，与协议一致；若写成 `def __call__(self, docs)` 或 `def __call__(self, input, dimension=None)`，列表不同，构造 `Collection` 时立即抛 `ValueError`，错误消息里附带期望列表与实际列表。它不检查 `embed_query` 的参数名，也不检查返回类型，那是包装层的职责。

`normalize_embeddings` 接受五种返回形态：`list[float]`（或 `int`）变成单元素列表，元素为 `np.array(..., dtype=np.float32)`；`list[list[float]]` 逐行转 `float32` 数组；`list[ndarray]` 原样返回；一维 `ndarray` 包成单元素列表；二维 `ndarray` 拆成逐行 ndarray 列表。`None` 原样透传，空列表抛 `ValueError`。随后 `validate_embeddings` 接受 `list` 或 `np.ndarray`，要求长度至少一、每个元素都是 `np.ndarray`、不是零维、`size` 大于零，且 `dtype` 属于 `float16`、`float32`、`float64`、`int32`、`int64` 之一。因此返回字符串列表、`numpy` 布尔数组或 `float8` 都会在这一层被拦下，错误信息比在下游索引层查出维度不对要直观得多。

### 注册与重建失败时的两条错误路径

`register_embedding_function` 内部函数 `_register(cls)` 先调 `cls.name()` 再写字典，任何异常被包成 `ValueError(f"Failed to register embedding function: {e}")`；这意味着若一个类的 `name()` 返回 `NotImplemented`，注册也失败。字典写入是直接赋值，同名后来者覆盖先来者，源码里没有重名保护。`config_to_embedding_function(config)` 则要求 `config` 里有 `name` 键、该名字在字典中、对应值不是 `None`；之后用 `config.get("config", {})` 取得传给 `build_from_config` 的参数，所以 `config` 子字典可为空。它先过 `validate_embedding_function_config_is_safe`，再调类的 `build_from_config`。本地模型加载器的安全检查会递归遍历嵌套字典、元组与列表，只要出现 `trust_remote_code` 键即拒绝。

再看一次性初始化的开销：`register_embedding_function` 只有在模块导入或写配置时才执行，它不做模型加载；真正的重活（下载权重、建立 HTTP 会话、读取内存）发生在 `build_from_config` 或构造函数里。因此注册表本身很轻，可以在每次查询前检查「名字是否已注册」，而实例化可以推迟到首次用到。

<figure class="wiki-viz" data-viz="chroma-ef-layer-cache" data-kind="layer-graph" data-title="EmbeddingFunction 在各层上的副本：协议类与同一函数对象分别出现在哪几层"></figure>

## 关键取舍

### 协议用 `Protocol` 而不是抽象基类强制

`EmbeddingFunction` 继承 `typing.Protocol[D]` 并标 `@runtime_checkable`，好处是「鸭子类型」——第三方类不必显式继承也能被当作嵌入函数，工作区外的函数实现可以自由参与，不必依赖 Chroma 的基类。代价是协议本身不强制子类实现 `name`、`get_config`、`build_from_config`：这些方法在基类上有默认实现（发告警返回 `NotImplemented`），只有 `__call__` 被 `__init_subclass__` 间接要求。于是我们能看到「能跑但会被判 legacy」的中间态类：像测试里的 `CustomEmbeddingFunction`，实现了 `__call__`、`name`、`build_from_config`、`get_config` 四个方法，只是没有注册，`is_legacy()` 为假但没有进注册表。

### 数值规范化放在包装层而不是每个实现

`__init_subclass__` 把 `normalize_embeddings` 与 `validate_embeddings` 注入每个子类的 `__call__`，实现者可以返回最随意的 `list[float]`，包装层统一转成 `float32` 或保持 `ndarray`。代价是包装层用 `assert result is not None` 而不是抛异常，Python 在 `-O` 下会去掉 `assert`，此时 `None` 会继续流进 `normalize_embeddings`（其第一个分支就是 `if target is None: return None`），再经 `validate_embeddings` 对 `None` 做 `isinstance` 检查不匹配而抛 `ValueError`。另外 `__init_subclass__` 在每次子类化时运行：若定义 `class Base(EmbeddingFunction)` 再继承 `Base`，两层都会各自包一次，内层先规范化、外层再规范化，重复但结果一致。

### `DefaultEmbeddingFunction` 在集合层被特殊对待

`_embed` 第一层用 `not isinstance(self._embedding_function, DefaultEmbeddingFunction)` 排除默认函数，让配置文件或 schema 里的函数有机会覆盖默认值。这让「显式传入自定义函数」与「用默认函数但集合配置写了另一个」在优先级上一致：默认函数是一个占位，告诉集合应回退去配置或 schema 里找真正要用的那个。代价是 `isinstance` 把子类也算作默认函数，并依赖 `config_ef` 或 schema 里有对应实现。

### `embed_query` 不经过子类化包装

协议默认让 `embed_query` 调 `__call__`，因此默认情形下查询输入也享有规范化与校验。但子类一旦重写 `embed_query`，就不再受 `__init_subclass__` 包装——因为包装只替换了 `__call__`。像 Jina 的实现自己返回 `np.stack(embeddings)` 的 `Embeddings`，不调用 `__call__`。这个取舍保留了给高级模型自由实现的空间，但也意味着重写者要自己负责返回值形状与类型。

### 安全校验只覆盖三个本地加载器

`validate_embedding_function_config_is_safe` 只对 `_LOCAL_MODEL_LOADER_EMBEDDING_FUNCTIONS` 里的名字检查 `trust_remote_code`，递归搜索嵌套结构里的字典键。这是缩小攻击面的一步——阻止从集合配置里加载任意远端代码；但远程 API 类的配置（如 API key）没有在这里过滤，其他字段的任意转录也未审查。它是「已知风险点的黑名单」，而非「配置白名单」。

## 边界与常见误解

**误解一：以为 `EmbeddingFunction` 是抽象基类，必须显式继承。** 它能被当作抽象基类使用，但 `Protocol` 是结构子类型，不要求显式继承。

**误解二：以为定义了 `name()` 就自动被注册。** `known_embedding_functions` 只在模块导入内置类时填充，外加显式 `register_embedding_function` 的调用。`test_custom_ef_registration` 明确断言未装饰的 `custom_embedding_function` 不在字典里。

**误解三：以为 `embed_query` 存在就是必需的。** 它有默认实现，回落到 `__call__`；多数内置函数并不重写。只有训练时区分文档与查询的模型（如 Jina）才重写它。

**误解四：以为 `__call__` 返回什么都能收。** `validate_embeddings` 要求是列表或数组、非空、元素为 `ndarray`、`ndim != 0`、`size != 0`、dtype 在 `float16/float32/float64/int32/int64` 白名单。返回字符串列表、空列表或 `None` 都会抛 `ValueError`。

**误解五：以为 `embed_with_retries` 会重试 `embed_query`。** 它的实现是 `retry(**retry_kwargs)(self.__call__)(input)`，只重试 `__call__`；查询侧若要重试需另行处理。

**误解六：以为 `is_legacy()` 只看类是否继承协议。** 它看 `name()`、`get_config()`、`build_from_config(self.get_config())` 三个返回值是否为 `NotImplemented`。三者都不未实现时，即使没有注册也算非 legacy。

**误解七：以为注册表是进程间同步的。** `known_embedding_functions` 是模块级普通字典，只在当前进程内存在；跨进程使用时需要在每个进程里导入并注册相应类。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `chromadb/api/types.py` | `EmbeddingFunction` / `__init_subclass__` / `embed_query` / `embed_with_retries` | 协议定义与非对称编码默认入口、子类 `__call__` 规范化包装 |
| `chromadb/api/types.py` | `name` / `build_from_config` / `get_config` / `is_legacy` / `default_space` / `supported_spaces` | 身份、配置与空间默认值，legacy 判定依据 |
| `chromadb/api/types.py` | `normalize_embeddings` / `validate_embeddings` / `validate_embedding_function` | 向量形态规范化与校验、`__call__` 签名检查 |
| `chromadb/utils/embedding_functions/__init__.py` | `known_embedding_functions` / `register_embedding_function` / `config_to_embedding_function` | 名称到类的注册表、装饰器与按配置重建 |
| `chromadb/api/models/CollectionCommon.py` | `_embed` / `_embed_record_set` / `_embed_search_string_queries` | 集合调用协议的四层分派 |
| `chromadb/api/collection_configuration.py` | `collection_configuration_to_json` / `validate_embedding_function_conflict_on_create` / `overwrite_embedding_function` | 配置序列化重建、创建/获取冲突与更新校验 |
| `chromadb/utils/embedding_functions/config_validation.py` | `validate_embedding_function_config_is_safe` / `_LOCAL_MODEL_LOADER_EMBEDDING_FUNCTIONS` | 本地模型加载器禁止 `trust_remote_code` |
| `chromadb/test/ef/test_custom_ef.py` | `CustomEmbeddingFunction` / `CustomEmbeddingFunctionWithRegistration` / `test_custom_ef_registration` | 未注册/注册两态与返回值规范化行为 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/api/types.py` 的 `EmbeddingFunction` 与 `chromadb/utils/embedding_functions/__init__.py`。
- [Chroma 文档：嵌入函数](https://docs.trychroma.com/docs/embeddings/embedding-functions)：内置与自定义嵌入函数的使用方式。
- [Python 官方文档：typing.Protocol](https://docs.python.org/3/library/typing.html#typing.Protocol) 与 [PEP 544](https://peps.python.org/pep-0544/)：结构子类型、`@runtime_checkable` 与 `__init_subclass__` 的背景。
- [tenacity 文档](https://tenacity.readthedocs.io/)：`retry` 装饰器参数，对应 `embed_with_retries` 的重试机制。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量列写入路径若是内置的定长向量，就不需要这样一层协议；一旦要支持「文本列直接建向量索引」，Chroma 的分法值得借用：把「输入 → 向量」做成可替换对象，存储与索引只认 `Embeddings`，并且把「如何把嵌入函数存进目录并在重开时重建」也收在同一协议里。主核的 catalog 若采用同构设计，可以在 schema 里存 `name + config`，由注册表重建。

对 AI 工程有四条可迁移的启示。其一，**把协议与校验放在一处**：`__init_subclass__` 让所有实现的返回值都过同一道规范化与验证，避免了每个厂商实现各写一套。其二，**持久化「工厂信息」而不是实例**：存名字与可序列化配置，读取时重建，避免了模型对象不可序列化的问题；注册表是可重建的前提，进程启动时要确保类可导入。其三，**非对称编码要进接口**：`embed_query` 默认回落 `__call__` 的设计让老实现零成本兼容，又给新模型留了入口。其四，**对会执行代码的配置要有阻断**：`trust_remote_code` 这类键一旦来自不受信任的集合配置，就是任意代码执行，安全校验要在反序列化的入口就做。
