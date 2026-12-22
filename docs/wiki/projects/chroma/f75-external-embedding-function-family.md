---
project: chroma
feature: external-embedding-function-family
title: 外部厂商 EmbeddingFunction 家族：同一个协议下，各家用 SDK、REST 或本地推理出向量
page_type: feature
schema_version: 2
refs:
  - path: chromadb/utils/embedding_functions/openai_embedding_function.py
    symbols: [OpenAIEmbeddingFunction, __init__, __call__, build_from_config, get_config, validate_config_update, validate_config]
  - path: chromadb/utils/embedding_functions/cohere_embedding_function.py
    symbols: [CohereEmbeddingFunction, __call__, default_space, supported_spaces, get_config]
  - path: chromadb/utils/embedding_functions/jina_embedding_function.py
    symbols: [JinaEmbeddingFunction, _build_payload, _convert_resp, embed_query, __call__]
  - path: chromadb/utils/embedding_functions/__init__.py
    symbols: [known_embedding_functions, register_embedding_function, config_to_embedding_function]
  - path: chromadb/api/types.py
    symbols: [EmbeddingFunction, __init_subclass__, embed_query, build_from_config, get_config]
  - path: chromadb/api/collection_configuration.py
    symbols: [collection_configuration_to_json, load_collection_configuration_from_json, validate_embedding_function_conflict_on_get]
---

# 外部厂商 EmbeddingFunction 家族：同一个协议下，各家用 SDK、REST 或本地推理出向量

## 先讲个场景

团队要在 Chroma 里同时比较三个模型：OpenAI 的 `text-embedding-3-small`、Cohere 的 `embed-multilingual-v2.0`、以及自托管的 Jina 服务。业务侧只想写 `collection.query(query_texts=[...])`，不关心请求是用 `openai` SDK 的 `embeddings.create` 发的、还是 `httpx` 的 `post` 发的、还是 `cohere.Client.embed` 发的。Chroma 把这几十家厂商各做成一个 `EmbeddingFunction` 子类：它们共享同一个方法约定（`__call__`、`name`、`get_config`、`build_from_config`），但在请求构造、鉴权、返回解析、`default_space` 上各写各的实现。这一页讲清这个「家族」的共同骨架与分歧点：为什么 `openai` 和 `cohere` 的 `__init__` 都在构造 `client`，`jina` 却手写 `httpx.Client` 和 `_build_payload`；为什么 `nomic`/`mistral`/`morph` 的 `__call__` 只有几行、`cohere` 却要处理纯文本与纯图像两种分支；`api_key_env_var` 与直传 `api_key` 的取舍；用 `default_space()`/`supported_spaces()` 告诉集合「这个模型默认配哪种距离」。最后回答接入新厂商要新写什么：一个新类、四个方法族、一张配置 Schema，以及决定是包 SDK 还是用 httpx 拼请求。

还要把「家族」和「协议」的边界说清楚。`OpenAIEmbeddingFunction`、`CohereEmbeddingFunction`、`JinaEmbeddingFunction` 各自继承 `EmbeddingFunction[Documents]` 或 `EmbeddingFunction[Embeddable]`，但彼此之间没有继承关系，也没有共享的基类来放 HTTP 公共代码；它们只是都进了 `known_embedding_functions` 同一张表，都实现 `__call__`/`name`/`get_config`/`build_from_config`。因此「家族」是约定俗成的集合而非类层级：新实现不会因为起了某个父类名就自动获得任何行为，注册表也只认 `name()` 返回的字符串。读源码时把这三个文件并排看，会看到三个几乎一样的 `api_key_env_var` 取环境变量、三个几乎一样的 `get_config`、三个几乎一样的「禁改 model_name」——重复是刻意的取舍，换来的是每家都能独立增删字段而不牵连别人；接入新厂商最容易出错的地方恰恰是把某家的参数名当成通用约定（例如 Mistral 的 `inputs` 不是 OpenAI 的 `input`，Cohere 的 `input_type` 不是 Jina 的 `task`）。

## 一句话职责

每个外部厂商类实现 `EmbeddingFunction` 协议：在 `__init__` 里拿模型名、可选的服务地址与鉴权信息，延迟导入该厂商的客户端库（或直接建 `httpx.Client`）；在 `__call__` 里把输入列表编码成一次远端调用并返回 `list[np.ndarray]`（或交由基类包装层规范化），在 `embed_query` 中为支持查询/文档非对称编码的模型（Jina、Nomic）换用不同载荷；在 `name`、`get_config`、`build_from_config`、`validate_config` 里支持按名重建与配置校验；在 `default_space`、`supported_spaces` 里声明距离空间。它们不共享请求代码，只共享协议。

## 机制是什么

### 它解决什么

**第一，把「模型来自哪家」变成可替换的类。** `known_embedding_functions` 字典把 `"openai"`、`"cohere"`、`"jina"`、`"google_gemini"`、`"google_palm"`、`"voyageai"`、`"huggingface"`、`"huggingface_server"`、`"ollama"`、`"nomic"`、`"mistral"`、`"morph"`、`"together_ai"`、`"perplexity"`、`"amazon_bedrock"`、`"cloudflare_workers_ai"`、`"chroma-cloud-qwen"` 等名字映射到实现类。集合里存的是实例，配置 JSON 里存的是名字与配置字典，重建时由 `build_from_config` 恢复；业务代码只认 `EmbeddingFunction` 接口。要注意：`known_embedding_functions` 里是模块导入时登记的内置厂商类，第三方自己搭的 HTTP 适配器不会仅因名字像厂商就自动出现——必须通过 `@register_embedding_function` 装饰或等价直接调用把它写进字典，再在配置的 `known` 分支里由 `name` 查到它。

**第二，统一输入/输出形态。** 无论内部用 SDK 返回的 `response.data[i].embedding`、httpx 的 `response.json()["data"]`、还是 `texts=[...]` 关键字参数，`__call__` 最终返回 `list[ndarray]`（多为 `float32`）；基类 `__init_subclass__` 包在 `__call__` 外围的 `normalize_embeddings`/`validate_embeddings` 再做兜底。集合端因此不需要知道每家 SDK 的差异。

**第三，把「鉴权凭据放哪」统一成惯例。** `api_key` 直传可用但会发 `DeprecationWarning`（不会被持久化到集合配置），推荐的是 `api_key_env_var`：默认值各厂商不同（OpenAI 是 `CHROMA_OPENAI_API_KEY`、Cohere 是 `CHROMA_COHERE_API_KEY`、Jina 是 `CHROMA_JINA_API_KEY`），若环境里同时存在厂商通用变量（`OPENAI_API_KEY`、`COHERE_API_KEY`、`JINA_API_KEY`）则优先用通用变量名。`get_config()` 记录的是环境变量名而不是值，配置因此不含密钥。

**第四，为配置重建与更新提供一致的四件套。** 每个类的 `get_config` 把「模型名 + 环境变量名 + 可序列化选项」导出，`build_from_config` 以这些键重建，`validate_config` 调 `validate_config_schema(config, "<name>")` 按 JSON Schema 校验，`validate_config_update` 通常对 `"model_name" in new_config` 抛 `ValueError("The model name cannot be changed after the embedding function has been initialized.")`，即建好后不允许换模型名。

### 它不解决什么

**其一，不统一传输行为。** 有的类用厂商 SDK（`openai.OpenAI`、`cohere.Client`、`voyageai.Client`、`Together`、`mistralai` 的 `client.embeddings.create`、`ollama.Client`），有的用 `httpx.Client` 手工 POST（Jina、HuggingFace 服务、Together、Morph/Perplexity 不等）；重试、超时、批处理大小、HTTP 错误处理各自为政——如 Jina 用 `timeout=60` 并把无 `data` 的响应 `raise RuntimeError(resp.get("detail", "Unknown error"))`，Together 用 `response.raise_for_status()` 后取 `data["data"]`。

**其二，不保证输入类型相同。** 有的只接受字符串列表（`nomic`、`mistral`、`instructor` 会检查 `isinstance(item, str)`，否则 `ValueError`）；OpenAI 默认只处理文本；Cohere 与 Jina 接受 `Embeddable`（文本和图像），Cohere 对纯图像把 ndarray 转成 PNG 再 base64 成 `data:image/png;base64,...`，混合文本与图像直接抛 `ValueError`。

**其三，不统一向量空间。** 多数 `default_space()` 返回 `"cosine"`，但 Cohere 对 `embed-multilingual-v2.0` 返回 `"ip"`（内积），对 `embed-english-v2.0`、`embed-english-light-v2.0` 只支持 `["cosine"]`。同一模型也可以支持 `["cosine","l2","ip"]` 三种，集合建索引时取用的距离以集合配置为准。

**其四，不在各厂商类里重复包一层查询入口。** `embed_query` 只有部分类覆写（Jina、Nomic）；多数类不区分查询/文档，`_embed(is_query=True)` 会调用基类默认的 `embed_query`，回落到 `__call__`。Cohere 在 `__call__` 内部固定 `input_type="search_document"`（文本）或 `"image"`，没有按 `is_query` 分支。

### 上下游是谁

上游是 `CollectionCommon._embed`：当 `self._embedding_function` 非空且非 `DefaultEmbeddingFunction` 时直接用它（`is_query` 决定调 `embed_query` 还是 `__call__`）；构造集合时 `validate_embedding_function` 检查其 `__call__` 签名 `(self, input)`。下游是各家 SDK 或 HTTP 服务：`openai.OpenAI` 的 `embeddings.create(model=..., input=...)`、`cohere.Client.embed(texts=..., model=..., input_type="search_document")`、`voyageai.Client.embed(texts=..., model=..., input_type=..., truncation=...)`、`mistralai` 的 `embeddings.create(model=..., inputs=...)`、`httpx` 发往 `_api_url` 的 JSON。注册表把它们按 `name()` 收集，`build_from_config` 把它们重新造出来。

所有边上标签写的都是源码里的字段名、方法名或环境变量名，没有空泛的「依赖」「关联」。

<figure class="wiki-viz" data-viz="chroma-external-family-layers" data-kind="layer-graph" data-title="外部厂商嵌入函数家族：协议层、SDK 封装层与 REST 直连层各自承担什么"></figure>

## 数据结构长什么样

### 每个类共有的四个方法族

| 族 | 方法 | 家族内做法 |
|---|---|---|
| 身份 | `name()` 静态方法 | 返回字符串：`"openai"`、`"cohere"`、`"jina"`、`"voyageai"`、`"nomic"`、`"mistral"`、`"morph"`、`"together_ai"`、`"perplexity"`、`"huggingface"`、`"huggingface_server"`、`"ollama"`、`"baseten"`、`"amazon_bedrock"`、`"cloudflare_workers_ai"`、`"chroma-cloud-qwen"`、`"google_gemini"`、`"google_generative_ai"`、`"google_palm"`、`"google_vertex"` 等 |
| 配置 | `get_config()` / `build_from_config(config)` / `validate_config(config)` / `validate_config_update(old, new)` | 前者导出可 JSON 序列化字典；后者用 `config.get("...")` 取回；校验用 `validate_config_schema(config, name)`；更新多数禁止改 `model_name` |
| 空间 | `default_space()` / `supported_spaces()` | 默认 `"cosine"`；Cohere 对多语言 v2 用 `"ip"`；支撑集多为 `["cosine","l2","ip"]` |
| 调用 | `__call__(self, input)` 与部分类的 `embed_query(self, input)` | 调厂商 SDK 或 HTTP，返回 `list[np.ndarray]` |

### `__init__` 共同的鉴权与环境变量优先级

以 OpenAI、Cohere、Jina 为例，构造参数都有 `api_key: Optional[str] = None` 与 `api_key_env_var: str = "CHROMA_*_API_KEY"`。若 `api_key is not None` 就先 `warnings.warn(... DeprecationWarning)` 说明直传密钥不会持久化、建议改用环境变量。然后二级取环境变量名：
```text
if os.getenv("OPENAI_API_KEY") is not None: self.api_key_env_var = "OPENAI_API_KEY"
else: self.api_key_env_var = api_key_env_var
self.api_key = api_key or os.getenv(self.api_key_env_var)
if not self.api_key: raise ValueError(f"The {self.api_key_env_var} environment variable is not set.")
```
所以配置里保存的 `api_key_env_var` 是最终生效的那个名字，而不是默认前缀；机器上同时有 `CHROMA_OPENAI_API_KEY` 与 `OPENAI_API_KEY` 时会记成通用名。几家实现只有变量前缀不同（`CHROMA_COHERE_API_KEY`/`COHERE_API_KEY`、`CHROMA_JINA_API_KEY`/`JINA_API_KEY`）。

### OpenAI 的构造参数与客户端选择

`OpenAIEmbeddingFunction.__init__` 有 `api_key`、`model_name="text-embedding-ada-002"`、`organization_id`、`api_base`、`api_type`、`api_version`、`deployment_id`、`default_headers`、`dimensions`、`api_key_env_var` 一串参数；先 try import `openai`（缺则 `ValueError` 带安装提示）。拿到密钥后组 `client_params = {"api_key": self.api_key}`，有 organization/base_url/default_headers 才加进字典，`self.client = openai.OpenAI(**client_params)`。若 `api_type == "azure"`：要求 `api_version`、`deployment_id`、`api_base` 均非空，否则各自 `ValueError`；然后用 `openai.AzureOpenAI(api_key, api_version, azure_endpoint=api_base, azure_deployment=deployment_id, default_headers=...)` 覆盖 `self.client`。字段 `self.dimensions` 仅在 `model_name` 含 `"text-embedding-3"` 时进入请求；`get_config()` 返回的键包括 `api_key_env_var`、`model_name`、`organization_id`、`api_base`、`api_type`、`api_version`、`deployment_id`、`default_headers`、`dimensions`，不含 `api_key`。

### Cohere 的构造与默认空间

`CohereEmbeddingFunction.__init__` 只有 `api_key`、`model_name="large"`、`api_key_env_var="CHROMA_COHERE_API_KEY"`；依赖导入除 `cohere` 外还需要 `PIL.Image`（`importlib.import_module("PIL.Image")`）。`self.client = cohere.Client(self.api_key)`。`default_space()` 按模型名分叉：`"embed-multilingual-v2.0"` 返回 `"ip"`，否则 `"cosine"`；`supported_spaces()` 对两个英文 v2 模型只返回 `["cosine"]`，对多语言 v2 只返回 `["ip"]`，对其他模型返回三种。`get_config()` 只有 `api_key_env_var` 与 `model_name` 两键。

### Jina 的构造与实例上三样可调字段

`JinaEmbeddingFunction.__init__` 参数包括 `model_name="jina-embeddings-v2-base-en"`、`task`、`late_chunking`、`truncate`、`dimensions`、`embedding_type`、`normalized`、`query_config`。它用 `httpx.Client()` 建会话并在 `headers.update({"Authorization": f"Bearer {self.api_key}", "Accept-Encoding": "identity"})`，`self._api_url = "https://api.jina.ai/v1/embeddings"`。`query_config` 类型 `JinaQueryConfig(TypedDict)` 只有一个键 `task: str`，在查询时覆盖基础载荷中的同名字段。`get_config()` 导出除密钥外的全部字段（含 `query_config`）。

### 其他厂商的向量形态

`TogetherAIEmbeddingFunction` 的 `__call__` 校验输入非空、是列表且全是字符串，然后 `self._session.post(ENDPOINT, json={"model": self.model_name, "input": input})`，`raise_for_status()` 后取 `data["data"]` 中每项的 `embedding` 组成列表返回；不做 numpy 转换，交给基类包装层。`MistralEmbeddingFunction` 与 `MorphEmbeddingFunction` 走 `self.client.embeddings.create`，`Morph` 传 `encoding_format` 并把结果逐个 `np.array(..., dtype=np.float32)`；`Mistral`、`Nomic` 用 `np.array(data.embedding)` 不显式指定 dtype。`VoyageAIEmbeddingFunction` 用 `voyageai.Client(api_key=...)`，调用带 `input_type` 与 `truncation`。`GoogleGenerativeAiEmbeddingFunction`、`GooglePalmEmbeddingFunction`、`GoogleVertexEmbeddingFunction` 在同一 `google_embedding_function.py` 文件里，各自有 `google_generative_ai`、`google_palm`、`google_vertex` 三个名字；`GoogleGeminiEmbeddingFunction` 使用 `google-genai` 的 `genai` 模块，可由 `vertexai` 开关切换 Gemini 或 Vertex，`name()` 返回 `"google_gemini"`。

### `get_config` 返回字典的逐家对照

把四家的 `get_config()` 返回值并排，能看到这个家族「配置可序列化但不含密钥」的统一性，以及字段数量迥异的自由：

| 厂商类 | `get_config()` 的键（全部或主要） |
|---|---|
| `OpenAIEmbeddingFunction` | `api_key_env_var`、`model_name`、`organization_id`、`api_base`、`api_type`、`api_version`、`deployment_id`、`default_headers`、`dimensions` |
| `CohereEmbeddingFunction` | `api_key_env_var`、`model_name` |
| `JinaEmbeddingFunction` | `api_key_env_var`、`model_name`、`task`、`late_chunking`、`truncate`、`dimensions`、`embedding_type`、`normalized`、`query_config` |
| `VoyageAIEmbeddingFunction` | `api_key_env_var`、`model_name`、`input_type`、`truncation` |
| `HuggingFaceEmbeddingFunction` | `api_key_env_var`、`model_name` |
| `HuggingFaceEmbeddingServer` | `url`、`api_key_env_var` |
| `AmazonBedrockEmbeddingFunction` | `model_name`、`session_args`、`kwargs` |
| `CloudflareWorkersAIEmbeddingFunction` | `api_key_env_var`、`model_name`、`account_id`、`gateway_id`、`api_url` 等部署定位字段 |
| `TogetherAIEmbeddingFunction` | `api_key_env_var`、`model_name` |
| `PerplexityEmbeddingFunction` | `api_key_env_var`、`model_name`、`dimensions` |
| `OllamaEmbeddingFunction` | `url`、`model_name`、`timeout` |
| `OpenCLIPEmbeddingFunction` | `model_name`、`checkpoint`、`device` |
| `RoboflowEmbeddingFunction` | `api_key_env_var`、`api_url` |

共性：没有一家把 `api_key` 写进配置；字段都是 JSON 可序列化的字符串、数字、布尔、字典型配置（`default_headers`、`session_args`、`query_config`）。`build_from_config` 逐键 `config.get(...)`，所以旧版配置缺少新增的可选键时按 `None` 处理，不等于报错。`validate_config_schema(config, "<厂商名>")` 的 Schema 位于 `chroma/utils/embedding_functions/schemas/` 对应 JSON 文件，描述每个键的类型与是否必填。

<figure class="wiki-viz" data-viz="chroma-external-family-flow" data-kind="flow-chart" data-title="外部厂商函数的请求与解析分叉：SDK 还是 httpx、纯文本还是图像、重试与错误处理"></figure>

## 怎么实现的

### OpenAI：SDK 封装与请求参数的最小面

`OpenAIEmbeddingFunction.__call__(input)` 先判空：`if not input: return []`（会由基类包装层的 `normalize_embeddings` 判空而最终抛 `ValueError`，因为空列表不是合法返回——即空输入在 OpenAI 这里先返回空列表，随后在包装层被拦下）。参数 `embedding_params = {"model": self.model_name, "input": input}`；只有 `self.dimensions is not None and "text-embedding-3" in self.model_name` 才加 `"dimensions"`。随后 `response = self.client.embeddings.create(**embedding_params)`，返回 `[np.array(data.embedding, dtype=np.float32) for data in response.data]`。`build_from_config(config)` 从 config 读九个键，要求 `api_key_env_var` 与 `model_name` 非空（否则断言失败），再以关键字构造新实例——于是配置 JSON 往返后客户端重建。`validate_config_update` 见到 `"model_name"` 就抛错；`validate_config` 调 `validate_config_schema(config, "openai")`。

### Cohere：文本与图像两条分支

`CohereEmbeddingFunction.__call__(input)` 用 `all(is_document(item) for item in input)` 分流：全文本时直接 `self.client.embed(texts=[str(item) for item in input], model=self.model_name, input_type="search_document").embeddings`，逐条转 float32 ndarray；全图像时逐个检查 `isinstance(image_np, np.ndarray)`，用 `PIL.Image.fromarray`、保存为 PNG 到 `BytesIO`、`base64.b64encode(...).decode("utf-8")` 组成 `data:image/png;base64,...`，调 `client.embed(images=base64_images, model=..., input_type="image")`；既非全文本也非全图像时若两者都有抛「mixed of text documents and images unsupported」，否则抛「Input must be a list of text documents (str) or a list of images (numpy arrays)」。所以 Cohere 一次调用只能处理同质输入，且 `input_type` 固定为文档或图像，查询侧缺省仍走同一个 `__call__`（`is_query` 通过基类 `embed_query` 变成 `__call__`，载荷不区分）。

### Jina：手写载荷、字段覆写与按索引排序

`JinaEmbeddingFunction._build_payload(input, is_query)` 先建 `{"input": [], "model": self.model_name}`；若全部是文档则直接赋 `payload["input"] = input`；否则逐项：文本项转成 `{"text": item}`，图像项（若检查到 `is_image`）用 PIL 转 PNG、base64（不含 data URI 前缀），组成 `{"image": base64}`，非文本非图像项直接跳过（不报错）；然后把 `task`、`late_chunking`、`truncate`、`dimensions`、`embedding_type`、`normalized` 中非 `None` 的逐项写进载荷；最后 `if is_query and self.query_config is not None:` 把 `query_config` 的每个键值写入载荷覆盖（例如 `task` 换成检索查询任务）。`__call__` 调 `_build_payload(input, is_query=False)` 再 POST；`embed_query` 以 `is_query=True` 同样 POST 后调 `_convert_resp(resp, is_query=True)`。

`_convert_resp` 在 `"data" not in resp` 时抛 `RuntimeError(resp.get("detail", "Unknown error"))`；否则取 `resp["data"]`，`sorted(..., key=lambda e: e["index"])` 按返回项的 `index` 排序（服务端可能乱序），再逐项 `np.array(result["embedding"], dtype=np.float32)`。`embed_query` 与 `__call__` 都设 `timeout=60`；会话在构造时已更新 `Authorization` 头。因为它重写了 `embed_query`，这段实现不经基类 `__init_subclass__` 对 `__call__` 的包装（`embed_query` 不是 `__call__`），返回的列表直接给集合。

### Nomic 的查询配置与任务类型

`NomicEmbeddingFunction` 自带 `NomicQueryConfig(TypedDict)`（任务类型）与 `task_type` 字段；`__call__` 检查全为字符串后调 `self.embed.text(model=self.model, texts=input, task_type=self.task_type)`，`embed_query` 则用查询配置里的任务类型。`name()` 为 `"nomic"`，`get_config()` 含 `model`、`task_type`、`query_config`、`api_key_env_var`。这是「同一模型、文档与查询用不同任务前缀」在另一家的实现方式。

### 其余厂商：同构但不共享代码

- **Mistral**：`self.client.embeddings.create(model=self.model, inputs=input)`（键名是 `inputs` 而非 `input`），返回 `np.array(data.embedding)`；只接受文本。
- **Morph**：先判空返回 `[]`；组 `{"model": self.model_name, "input": input, "encoding_format": self.encoding_format}` 调 `self.client.embeddings.create(**embedding_params)`，结果转 `float32`。
- **Perplexity**：`self._client.embeddings.create(input=..., model=..., dimensions=...)`，每条 `decode_embedding(emb.embedding)`。
- **VoyageAI**：`self._client.embed(texts=input, model=self.model_name, input_type=self.input_type, truncation=self.truncation)`，`embeddings.embeddings` 逐条 `np.float32`。
- **HuggingFace 推理 API / 自有服务**：`HuggingFaceEmbeddingFunction` 打 `https://api-inference.huggingface.co/pipeline/feature-extraction/{model_name}`；`HuggingFaceEmbeddingServer` 打 `self.url`，构造时要求 URL 非空；两者都用 `httpx.Client()` 与 `Authorization`。
- **Ollama**：把 URL 解析回 `scheme://netloc` 作为 `_base_url`，建 `Client(host=..., timeout=timeout)`。
- **Amazon Bedrock**：用 `boto3` session 创建 `self._client`（`session.client(...)`），`get_config` 含 `model_name`、`session_args`、`kwargs`。
- **Cloudflare Workers AI**：可选 Gateway URL 或直连 URL 拼 `_api_url`，`httpx.Client()`，缺响应字段抛 `RuntimeError(resp.get("detail", "Unknown error"))`。
- **TogetherAI**：`self._session.post(ENDPOINT, json={"model": self.model_name, "input": input})`，自行检查输入非空/是列表/全是字符串，再 `response.raise_for_status()`。
- **Chroma Cloud Qwen**：`_api_url` 来自 `get_chroma_embed_url()`，载荷 `{"instructions": instruction, "texts": input}`，按任务从 `self.instructions` 取指令，再 `_parse_response`。
- **Baseten、Instructor、OpenCLIP、Roboflow、Text2Vec、SentenceTransformer**：各自封装 SDK 或本地模型，`name()` 返回小写类名风格标识（如 `"instructor"`、`"open_clip"`、`"sentence_transformer"`）。

### 配置校验与冲突判定

每家的 `validate_config(config)` 都是 `validate_config_schema(config, "<name>")` 的薄封装，JSON Schema 定义在 `chromadb/utils/embedding_functions/schemas/` 下，列出必填与类型；`validate_config_update` 多数只禁改 `model_name`（HuggingFace 服务器版禁改 `url`；Jina 允许改 `query_config` 等其他字段，因为同一模型可换任务）。集合构造时 `validate_embedding_function_conflict_on_create/get` 用 `name()` 比较是否冲突，配置里存的是名字与 `get_config()`，重建时 `known_embedding_functions[name].build_from_config(config)` 恢复实例，这些函数在集合层与 `DefaultEmbeddingFunction` 路径完全等价。

### 注册与按名重建的家族关系

`register_embedding_function` 只在类定义装饰或显式调用时写字典；内置厂商在 `embedding_functions/__init__.py` 模块导入时已全部登记，并导出到 `__all__`。`GoogleGenaiEmbeddingFunction` 作为 `GoogleGeminiEmbeddingFunction` 的向后兼容别名存在，两者 `name()` 都是 `"google_gemini"`；`google_genai` 键在 `known_embedding_functions` 里指向 `GoogleGeminiEmbeddingFunction`。`config_to_embedding_function(config)` 走通用路径：查字典（不认识的名字抛错）、安全检查只对 `fastembed_sparse`、`huggingface_sparse`、`sentence_transformer` 三个本地加载器拒 `trust_remote_code`，然后调 `build_from_config`。

<figure class="wiki-viz" data-viz="chroma-external-family-envelope" data-kind="struct-layout" data-title="外部厂商嵌入函数的配置信封结构：name、type、config 与各厂商 config 字段的形状"></figure>

## 一次操作里数据怎么变

以 `OpenAIEmbeddingFunction` 为例，从构造到一次查询的数据流如下（省略值，只看对象变化）：

| 步 | 位置 | 数据 |
|---|---|---|
| 1 | `OpenAIEmbeddingFunction(model_name="text-embedding-3-small", dimensions=256)` | `__init__` 读 `OPENAI_API_KEY`（或 `CHROMA_OPENAI_API_KEY`），缺则 `ValueError`；存 `self.api_key`、`self.model_name`、`self.dimensions`，建 `openai.OpenAI(api_key=...)` 客户端 |
| 2 | 列表收集到 `known_embedding_functions["openai"]` | 模块导入时已登记；自定义类须 `@register_embedding_function` 且 `name()` 返回 `"openai"` 不会自动注册 |
| 3 | `Collection(..., embedding_function=ef)` | `validate_embedding_function(ef)` 检查 `ef.__class__.__call__` 签名等于 `(self, input)`；`_embedding_function = ef` |
| 4 | `collection.add(documents=["a","b"])` → `_embed_record_set` → `_embed(is_query=False)` | 直接命中第一层：`ef(input=["a","b"])` |
| 5 | `OpenAIEmbeddingFunction.__call__` | `embedding_params = {"model": "text-embedding-3-small", "input": ["a","b"], "dimensions": 256}`；SDK 发请求；返回 `[ndarray(float32), ndarray(float32)]` |
| 6 | 基类包装层 | `normalize_embeddings` 见已是 `list[ndarray]` 原样；`validate_embeddings` 通过；结果交给集合的 `AddRequest.embeddings` |
| 7 | `collection.query(query_texts=["q"])` → `_embed(is_query=True)` | 第一层：OpenAI 类没重写 `embed_query`，基类回落 `__call__`；载荷只有 `model`/`input`（`dimensions` 有则带） |
| 8 | `collection_configuration_to_json` | `ef.is_legacy()` 为假 → `{"name": "openai", "type": "known", "config": {"api_key_env_var": "OPENAI_API_KEY", "model_name": "text-embedding-3-small", ..., "dimensions": 256}}`；不含 `api_key`；同时 `register_embedding_function(type(ef))` |
| 9 | 新进程反序列化 | 查 `known_embedding_functions["openai"]` → `validate_embedding_function_config_is_safe` → `OpenAIEmbeddingFunction.build_from_config(config)`，从环境变量再取密钥、重建客户端；`dimensions` 等参数恢复 |

如果把第 1 步换成 Jina，第 7 步的差异就显现出来：`is_query=True` 时集合调 `ef.embed_query(input)`，它用 `_build_payload(input, is_query=True)` 覆盖 `query_config` 中的 `task`，返回 `_convert_resp` 排序后的列表；写入侧则用 `is_query=False` 的基础任务。Cohere 则没有这条查询分支，文本侧所有调用都是 `input_type="search_document"`。

### 一个外部嵌入类从构造到查询的五步

把上面「OpenAI」的步骤再横向写一遍，但这次每写出一个位置就同时标出它在别家对应的字段名，方便对照：

1. **构造**——OpenAI 用 `client_params` 组装 `api_key`、可选 `organization`、`base_url`、`default_headers`，调 `openai.OpenAI(**client_params)`；Cohere 更短，直接 `cohere.Client(self.api_key)`；Jina 不建 SDK 客户端，而是 `self._session = httpx.Client()` 后 `headers.update({"Authorization": f"Bearer {self.api_key}", "Accept-Encoding": "identity"})`。三家共同的字段只有 `api_key_env_var`：
   ```text
   self.api_key = api_key or os.getenv(self.api_key_env_var)
   if not self.api_key: raise ValueError(f"The {self.api_key_env_var} environment variable is not set.")
   ```
2. **入集合**——`Collection(..., embedding_function=ef)` 走 `CollectionCommon.__init__` 的 `validate_embedding_function(ef)`：读 `ef.__class__.__call__` 的签名与 `(self, input)` 比对，通过后把对象存进 `self._embedding_function`；同时 `CollectionCommon.__eq__` 比较两个集合时把 `_embedding_function` 也算进去。这里不检查是哪家厂商，只看签名。
3. **首次 `_embed`**——`CollectionCommon._embed` 第一层 `if self._embedding_function is not None and not isinstance(self._embedding_function, DefaultEmbeddingFunction)`：命中后 `is_query=False` 调 `self._embedding_function(input=input)`，`is_query=True` 调 `.embed_query(input=input)`。所以 OpenAI/Cohere 没写 `embed_query` 时落到协议默认的实现，其正文是 `return self.__call__(input)`；Jina 写了独立 `embed_query`，于是查询与文档各走各的 `_build_payload`。
4. **返回向量**——三家 `__call__` 返回都是 `list[np.ndarray]`，OpenAI 显式 `dtype=np.float32`，Cohere 显式 `np.float32`，Jina 显式 `dtype=np.float32`；随后基类的 `__init_subclass__` 包装层对 `__call__` 做 `normalize_embeddings` 与 `validate_embeddings`，通过这些即承认是合法 `Embeddings`。如果返回的是 `np.ndarray` 二维或 `list[list[float]]`，包装层也会接受，但显式逐条 `np.array([...], dtype=np.float32)` 更直接、更容易通过 dtype 白名单。
5. **写入集合配置**——`collection_configuration_to_json` 调 `ef.is_legacy()`，假则构造 `ef_config = {"name": ef.name(), "type": "known", "config": ef.get_config()}` 并 `register_embedding_function(type(ef))`；`get_config()` 出来的字典就是第 3 节表格里那些键，**没有** `api_key`。读取侧 `validate_embedding_function_conflict_on_get` 比较传入函数的 `name()` 与配置记录的 `name`，不同则抛冲突错误；相同才继续走 `known_embedding_functions[ef_name].build_from_config(config)`。

如果把第 1 步换成 Jina，第 7 步的差异就显现出来：`is_query=True` 时集合调 `ef.embed_query(input)`，它用 `_build_payload(input, is_query=True)` 覆盖 `query_config` 中的 `task`，返回 `_convert_resp` 排序后的列表；写入侧则用 `is_query=False` 的基础任务。Cohere 则没有这条查询分支，文本侧所有调用都是 `input_type="search_document"`。

### 重建环境的另一种走法：只拿到配置字典

第 9 步在另一台机器上可能只有 `ef_config` 这个三键字典。用 OpenAI 时：查 `known_embedding_functions["openai"]` → `OpenAIEmbeddingFunction.build_from_config(config)` → 重新读 `config.get("api_key_env_var")` 指定的环境变量、重新构造 `openai.OpenAI(api_key=..., base_url=..., default_headers=...)` 或 Azure 客户端。`model_name` 与 `dimensions` 原样回填，因为这两项决定向量空间与长度。如果新进程环境里没有对应变量，异常发生在构造时：`ValueError("The OPENAI_API_KEY environment variable is not set.")`。换 Cohere 时 `build_from_config` 只读 `api_key_env_var` 与 `model_name` 两项，要求两者非空，再调 `CohereEmbeddingFunction(api_key_env_var=..., model_name=...)`；`default_space()` 随即按模型名恢复为 `"cosine"` 或 `"ip"`。换 Jina 时九个键逐个 `config.get` 传给构造函数，`query_config` 原样作为字典恢复，这使「文档任务与查询任务不同」能跨进程保留。

最后一条值得单独记住：这些 `build_from_config` 都**不**再调 `validate_config_schema`。如果配置来自不可信且损坏的存储，缺 `model_name` 可能在构造阶段触发 `AssertionError` 或后续 SDK 报错；健壮的调用方应在重建前先跑 `ef_class.validate_config(config)`。`load_collection_configuration_from_json` 在 `known` 分支里先调 `validate_embedding_function_config_is_safe(ef_name, ef_config)` 再 `build_from_config`，这条安全检查针对本地模型加载器的 `trust_remote_code`，而不是通用 Schema 校验，因此不要把「安全检查通过」理解成「配置结构已校验」。

<figure class="wiki-viz" data-viz="chroma-external-family-judge" data-kind="matrix-grid" data-title="按调用能力给各家做一页对照"></figure>

仓库里还有一个贯穿全家的细节值得单独写：**各家 `build_from_config` 基本都只在 `config` 上做 `config.get` 取值 + 断言 `api_key_env_var` 与 `model_name` 不为 `None`，不会再次走 `validate_config`**。因此「从集合配置反序列化时能否尽早报错」取决于反序列化链条上有没有先调 `validate_embedding_function_config_is_safe` 与 `validate_config_schema`；少了那一步，缺字段的配置要到 `__init__` 里取 `os.getenv` 失败才报错，错误信息从「Schema 缺必填键」变成「环境变量未设置」，排查成本高很多。这是接入新厂商时容易复用错地方的防御——把「重建」当成「校验」。

## 关键取舍

### SDK 优先还是 httpx 直连

OpenAI、Cohere、Voyage、Mistral、Nomic、Morph、Ollama、Bedrock 都优先用官方 SDK：重试、超时、认证头、代理等交给库，代码最短、行为随 SDK 升级。Jina、HuggingFace、Together、Cloudflare、Chroma Cloud 用 `httpx` 直接拼载荷：省一个依赖，能精确控制 `timeout=60`、自定义 `_build_payload`、按 `query_config` 改写字段，以及处理非标准响应（`index` 排序、`detail` 错误）。代价是每家自写错误处理，且超时与重试策略不统一；Jina 用 `raise_for_status()` 前未显式处理非 JSON 响应，`Together` 用 `raise_for_status()` 后直接 `json()`。

### 密钥只存名字不存值

避免把 `api_key` 写进配置 JSON 是第一目标，因此 `get_config` 永不含 `api_key`；`api_key` 仍保留为构造参数以支持非环境变量场景，但会发弃用告警。副作用是重建环境必须设同一个环境变量；把集合搬到另一台机器时 `api_key_env_var` 指的名字要在新机器上存在。OpenAI 额外保留 `organization_id`、`api_base`、`api_type`、`api_version`、`deployment_id`、`default_headers` 进 `get_config`（这些不是密钥），使 Azure 部署的配置可重建。

### 文档与查询的对称性各厂商不同

协议层提供 `embed_query`，但只有 Jina、Nomic 等把「查询用不同任务」做成默认路径；Cohere、OpenAI 实现不区分。要区分而厂商类不支持时，要么换用支持 `task_type` 的封装（Nomic），要么在应用层自己定制子类覆写 `embed_query`，但要注意覆写的方法不经过 `__init_subclass__` 的校验包装，返回形态自行把关。

### 距离空间由模型声明

`default_space` 与 `supported_spaces` 是给集合参考的，不代表所有实现都用 `"cosine"`：Cohere 对多语言 v2 模型用内积；Jina 在默认空间上返回 `"cosine"`；Nomic、Mistral、Morph 等多数实现默认 `"cosine"`。如果创建集合时手动指定了 `"l2"` 或 `"ip"`，实际距离以集合配置为准，但模型向量的归一化与推荐空间不一致时检索质量会受影响（例如不做归一化的内积模型配余弦等价于点积的归一化版本）。

### 配置更新的严格与宽松

`validate_config_update` 对 `model_name` 的禁改是多数实现的共同选择：换模型意味着向量空间变化，已有索引不可比，必须新建集合。但 Jina 允许在同一模型下改 `query_config`、`dimensions`、`normalized`（会影响查询行为），HuggingFace 服务器版禁改 `url`（换服务即换模型端点），Roboflow 的注释说 API URL 可以改于是 `pass`。宽松还是严格取决于字段是否改变向量语义。

## 边界与常见误解

**误解一：换名字就等于换模型。** `name()` 只标识类，如 `"openai"` 与 `"google_gemini"`；具体模型由 `model_name` 字段决定。两个都用 `"openai"` 类的实例若 `model_name` 不同，向量不可比；配置里 `model_name` 被禁改正是为此。

**误解二：Cohere 和 Jina 都能随便混文本与图像。** Cohere 明确不支持混合（抛 `ValueError`），Jina 的 `_build_payload` 在混合输入时逐项编码为 `{"text":...}` 与 `{"image":...}`，能接受；但既非文本也非图像的对象在 Jina 被静默忽略（不报错），这一点不同实现做法不一。

**误解三：`api_key` 参数没用。** 可用但发弃用警告且不会进配置；持久化由 `api_key_env_var` 承担。两者都传时 `self.api_key = api_key or os.getenv(self.api_key_env_var)`，直传值优先。

**误解四：`default_space` 是固定 `"cosine"`。** Cohere 依 `model_name` 返回 `"ip"` 或 `"cosine"`，`supported_spaces` 也会收窄到单元素；Jina 虽默认 `"cosine"` 但 `supported_spaces` 返回三种。不要硬编码判断。

**误解五：所有厂商类都支持 `embed_query`。** 只有部分类覆写；未覆写的类在同一路径上调用 `__call__`。要用非对称编码请确认该类实现或自行继承覆写。

**误解六：`validate_config_schema` 会校验所有字段的语义。** 它是基于 JSON Schema 的结构校验（类型、必填、枚举），不做「模型名是否真实存在」「密钥是否有效」这类在线校验；重建时认证错误或服务端错误才暴露。

**误解七：`config_to_embedding_function` 会把所有名字的 `trust_remote_code` 都禁掉。** 安全检查只在名字属于 `fastembed_sparse`、`huggingface_sparse`、`sentence_transformer` 时生效；对远程厂商类配置没做这类过滤，只校验 Schema。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `chromadb/utils/embedding_functions/openai_embedding_function.py` | `OpenAIEmbeddingFunction` | SDK 封装、Azure 分支、`dimensions` 仅对 text-embedding-3 生效 |
| `chromadb/utils/embedding_functions/cohere_embedding_function.py` | `CohereEmbeddingFunction` | 文本/图像二分、`input_type` 固定、`default_space` 按模型名 |
| `chromadb/utils/embedding_functions/jina_embedding_function.py` | `JinaEmbeddingFunction` / `JinaQueryConfig` | `_build_payload`、`_convert_resp` 按 `index` 排序、`embed_query` 覆写 |
| `chromadb/utils/embedding_functions/__init__.py` | `known_embedding_functions` / `register_embedding_function` / `config_to_embedding_function` | 	name → class 字典、重建入口 |
| `chromadb/utils/embedding_functions/openai_embedding_function.py` 等 | `get_config` / `build_from_config` / `validate_config_update` | 配置四件套各家实现 |
| `chromadb/api/types.py` | `EmbeddingFunction` / `__init_subclass__` / `embed_query` | 协议与非对称编码默认回落 |
| `chromadb/api/collection_configuration.py` | `collection_configuration_to_json` / `load_collection_configuration_from_json` / `validate_embedding_function_conflict_on_get` | 序列化/重建/冲突规则 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`chromadb/utils/embedding_functions/` 下的各厂商实现。
- [OpenAI 文档：Embeddings](https://platform.openai.com/docs/api-reference/embeddings)：`embeddings.create` 的 `model`、`input`、`dimensions` 参数。
- [Cohere 文档：Embed](https://docs.cohere.com/docs/embeddings)：`cohere.Client.embed` 的 `texts`、`images`、`input_type`。
- [Jina 文档：Embeddings](https://jina.ai/embeddings/)：请求载荷中的 `input`、`task`、`dimensions` 与响应 `data[].index`。
- [VoyageAI 文档](https://docs.voyageai.com/docs/embeddings)：`input_type`、`truncation` 参数。
- [Hugging Face 推理 API](https://huggingface.co/docs/inference-providers/tasks/feature-extraction)：feature extraction 端点。
- [Cohere 文档：Embed](https://docs.cohere.com/reference/embed)：`embed` 接口的 `texts`、`images`、`model`、`input_type` 参数说明。
- [Chroma 文档：嵌入函数](https://docs.trychroma.com/docs/embeddings/embedding-functions)：内置厂商函数与集合配置的用法。

## 与主核 / AI 的关系

主核（`engine/db/`）若要内置向量列的嵌入能力，可从这一家族学到三点。其一，**各自封装、共享协议**：几十个类互不继承对方、也不共享 HTTP 公共基类，但都实现 `__call__`/`name`/`get_config`/`build_from_config`/`validate_config_update`/`default_space`/`supported_spaces`，都经 `register_embedding_function` 进 `known_embedding_functions`；集合只依赖协议与注册表。

其二，**输入形态不一**：Cohere 严格二分纯文本或纯图像，混合报 `ValueError`；Jina 逐项编码文本和图像（其余对象被忽略）；Nomic/Mistral/Instructor 只接受字符串列表；OpenAI 只处理文本。

其三，**向量空间不一**：多数 `default_space()` 返回 `"cosine"`，Cohere 对 `embed-multilingual-v2.0` 返回 `"ip"`；`supported_spaces()` 依据模型收窄到 `["cosine"]` 或 `["ip"]` 或保持三种。

其四，**配置只存引用**：`get_config` 返回 `api_key_env_var`（环境变量名）与模型参数，从不含 `api_key` 值；重建 `build_from_config(config)` 在目标环境重新读环境变量并建客户端。`validate_config_update` 多数禁改 `model_name`，HuggingFace 服务器版禁改 `url`，Jina 允许改 `query_config` 等。

其五，**非对称编码是可选能力**：`embed_query` 只有部分类重写（Jina、Nomic），未重写的走基类回落 `__call__`；因此集合端同一查询入口对不同厂商的实际载荷可能不同，也可能相同。

这里原先列过的「给主核 / AI 工程」讨论已移到页面末尾的「与主核 / AI 的关系」一节；本节只保留家族自身的取舍。

对 AI 工程的启示：多家供应商适配最易失控的是「每家都重新发明错误处理与重试」。Chroma 把这点留在各实现里，所以集成新厂商时至少要回答：鉴权是否只从环境变量取、请求是否批量、超时与重试由谁负责、错误如何转成异常、返回顺序是否可靠、查询与文档是否用不同任务、文档与查询长度是否超上限、空输入与混合模态怎么处理。把这些做成新厂商类的清单，比复制某个现有实现更可靠。另一个细节：`build_from_config` 里各家都用 `assert` 兜底「必填键缺失」，在生产环境的 `-O` 下断言会被去掉，真正保证配置合法的是先用 `validate_config_schema` 校验再重建。
