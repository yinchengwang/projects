---
project: cognita_main
feature: topic02
title: 模型网关的四类模型注册与缓存
page_type: feature
schema_version: 2
refs:
  - path: backend/modules/model_gateway/model_gateway.py
    symbols: [ModelGateway, MAX_CACHE_SIZE, create_cache, _register_models, _get_api_key]
  - path: backend/types.py
    symbols: [ModelType, ModelConfig, ModelProviderConfig]
  - path: backend/modules/model_gateway/reranker_svc.py
    symbols: [InfinityRerankerSvc, compress_documents]
  - path: backend/modules/model_gateway/audio_processing_svc.py
    symbols: [AudioProcessingSvc, get_transcription]
  - path: backend/server/routers/internal.py
    symbols: [get_enabled_models]
  - path: models_config.sample.yaml
    symbols: [model_providers, audio_model_ids]
---

# 模型网关的四类模型注册与缓存

## 先讲个场景

你给 cognita 接一个自建的推理服务，改的是 `models_config.yaml`。这条路径上有三个坑，一个比一个安静。

第一个坑在你重启后三秒内就炸，但炸的理由和你想的不一样：

```
ValueError: Environment variable INFINITY_API_KEY not set. Cannot initialize the model gateway.
```

你新加的 provider 是一个内网 vLLM，压根不做鉴权，所以你没写 `api_key_env_var`。可它不是一个可省略的字段——`ModelProviderConfig` 里它声明成 `str`，没有默认值，省了就是 pydantic 报 missing。想通过校验，你要显式写一行 `api_key_env_var: ""`。空串是这段代码里的「不需要钥匙」标记，而缺键是「配置不完整」，两者被判成完全不同的两件事。

第二个坑更安静。你改好了 YAML，进程起来了，前端模型下拉框里也确实多了新模型。然后你注意到一件事：**音频模型从来不在那个下拉框里**。你把 `model_type=audio` 拼进 `/v1/internal/models` 的查询参数，拿到的是一个 400：`Invalid model type: ModelType.audio`。可你明明在 YAML 里注册了 `audio_model_ids`，`ModelGateway` 也明明有个 `get_audio_models()` 方法。这个不一致就横在路由层——它只判了三个类型。

第三个坑要等你去看日志才浮出来。同一个 collection，第一天你调了三十次问答，日志里 `ChatOpenAI` 的构造只出现过一次。第二天你把一个模型的 `temperature` 从 0.1 改成 0.7，重启，然后发现答案的语气毫无变化。你去翻缓存，键是 `(model_config.name, stream)`——**参数不在键里**。整套缓存的设计前提是「一个模型名对应一个客户端实例」，而 LangChain 的客户端的构造参数恰恰会改变行为。

三个坑背后是同一份代码：`backend/modules/model_gateway/model_gateway.py`，三百五十行，一个类、四个缓存、一张名字映射表。这一页讲清它怎么把一份 YAML 编译成这三样东西，以及为什么「缺钥匙」在启动期报、「模型名没注册」在调用点报、「参数变了没人管」则根本不报。

## 一句话职责

`ModelGateway` 是 cognita 里唯一的模型实例工厂：它在模块被 `import` 的瞬间读一次 `models_config.yaml`，把每个 provider 的四个模型 ID 列表展开成 `provider_name/model_id` 形式的全名，建立起「全名 → provider 配置」的字典和一个按类型分好的四个扁平列表；运行期只暴露八个方法——四个 `get_*_models()` 返回列表，四个 `get_*_from_model_config()` 按类型特定的缓存键取（或建）一个 LangChain / Infinity / faster-whisper 客户端，**不做健康检查、不管重试、不校验参数组合，也不保证同一模型名只对应一个实例**。

## 机制是什么

### 它解决什么

**第一，把「配置里的模型」变成「代码里的名字」。** YAML 里的 `qwen2:1.5b` 是一个部署内的短名，同一个短名在两家供应商那里可能都存在。代码里到处传的是 `local-ollama/qwen2:1.5b` 这种全名。前缀不是装饰：取实例时要用它把 provider 的 `base_url`、`api_key_env_var`、`default_headers` 一起捞回来。**所以全名是唯一的寻址手段，`model_name_to_provider_config` 就是那张地址簿。**

**第二，把「一个供应商」的多能力声明压成一段。** 一个 OpenAI 兼容端点常常同时提供 chat 与 embedding，一个 Infinity 端点同时提供 embedding 与 rerank。如果按「一类模型一个配置块」组织 YAML，同一个 `base_url` 要写三遍，改一次要改三处。`ModelProviderConfig` 的解法是一段里并排四个列表，注册时用一张四行的 `model_mappings` 表把每个列表分发到对应的类型。**新增一类能力不需要动 YAML 的结构，只需要多一个列表名。**

**第三，把「每次请求都新建客户端」变成「进程内建一次」。** `ChatOpenAI` 构造时要读参数、建 httpx 客户端、可能做一次能力探测；`OpenAIEmbeddings` 还会因为 `check_embedding_ctx_length` 去走一次 token 化路径。问答链上一次请求可能同时用到 embedder（建 vector store）和 LLM（生成），检索侧还要 reranker。**没有缓存的话，每个 HTTP 请求都要付三份构造开销**，而这三份开销的内容在两次请求之间完全一样。

### 它不解决什么

- **不做参数级别的隔离**。LLM 的缓存键只有 `(name, stream)`，`temperature`、`max_tokens`、`default_headers` 都不在键里。同一个模型名配两套参数，第二次取到的是第一次建的那个实例。reranker 稍微好一点，`top_k` 进了键。
- **不做实例可用性判断**。缓存里的值是一个活对象，它内部持有的连接可能已经断了、API key 可能已经被吊销。网关不探测、不重建，取到就返回。
- **不做模型能力校验**。你在 `llm_model_ids` 里写一个只支持 embedding 的模型名，注册阶段照过；要等到 LangChain 真的发一次 chat completion 才会拿到供应商的 400。
- **不做并发保护**。四个 `Cache` 是裸的 `cachetools.Cache`，没有锁。取实例的方法是「查 → 建 → 写 → 再读」，两个线程同时 miss 就会各建一个客户端。

### 上下游是谁

- **上游**：`settings.MODELS_CONFIG_PATH` 指向的那份 YAML。字段校验不在这里（那是 `Settings` 的事，它只把路径转成绝对路径），这里只负责 `open()` 与 `yaml.safe_load`。同一份 YAML 的三种来源在仓里都能看到：`models_config.sample.yaml`（本地样例）、`truefoundry.yaml` 里内联的 `model_providers` 段（部署期生成）、`deployment/deploy.py` 里拼出来的 `MODEL_CONFIG` 字符串。
- **下游七个模块、十一处调用**：`indexer.py` 取 embedder 建向量；`server/routers/collection.py` 取 embedder 建集合；`server/routers/internal.py` 取三个列表做模型下拉（音频那个没人取）；`query_controllers/base.py` 三处（取 embedder 建 vector store、取 LLM 生成、取 reranker 做压缩）；`parsers/multi_modal_parser.py` 取 LLM 做视觉调用；`parsers/audio_parser.py` 取 audio 服务；`parsers/web_parser.py` 取 provider 配置给爬虫的抽取策略。
- **邻居**：`reranker_svc.py` 的 `InfinityRerankerSvc` 与 `audio_processing_svc.py` 的 `AudioProcessingSvc` 被这里直接构造，它们不是 LangChain 的标准组件——前者继承 `BaseDocumentCompressor`，后者是一个裸类。**四类模型里只有两类是 LangChain 对象，另外两类是本仓自己写的薄封装。**

## 数据结构长什么样

### 一份 provider 段与它的九个字段

样例配置里三个 provider，正好覆盖三种形态：

```yaml
model_providers:
  - provider_name: local-ollama
    api_format: openai
    base_url: http://ollama-server:11434/v1/
    api_key_env_var: ""
    llm_model_ids:
      - "qwen2:1.5b"

  - provider_name: local-infinity
    api_format: openai
    base_url: http://infinity-server:7997/
    api_key_env_var: INFINITY_API_KEY
    embedding_model_ids:
      - "mixedbread-ai/mxbai-embed-large-v1"
    reranking_model_ids:
      - "mixedbread-ai/mxbai-rerank-xsmall-v1"

  - provider_name: faster-whisper
    api_format: openai
    base_url: http://faster-whisper:8000
    api_key_env_var: ""
    audio_model_ids:
      - "Systran/faster-distil-whisper-large-v3"
```

九个字段（五个标量 + 四个列表）的分工不是均等的：

| 字段 | 类型 | 谁在读 | 说明 |
|---|---|---|---|
| `provider_name` | `str`（必填） | 全名拼接的左半边 | 它同时是「供应商标签」和「全名的一部分」，两个职责绑在一个字符串上 |
| `api_format` | `str`（必填） | 没有任何读取点 | 声明了、必填、但全仓没有一处 `if ... api_format`。它是给未来留的位 |
| `base_url` | `Optional[str]` | 四类客户端的 `base_url` / `openai_api_base` | 唯一真正决定流量去哪的字段 |
| `api_key_env_var` | `str`（必填） | 启动期校验 + `_get_api_key` | 存的是**环境变量名**，不是钥匙本身 |
| `default_headers` | `Dict[str, str]` | 只传给 `ChatOpenAI` | 四类里只有 LLM 支持自定义头 |
| 四个 `*_model_ids` | `List[str]` | `_register_models` | 空列表与缺键等价，都得到空列表 |

### 三样运行期结构

`__init__` 跑完之后，对象上多了这些东西：

| 名字 | 形状 | 内容 | 谁在用 |
|---|---|---|---|
| `provider_configs` | `List[ModelProviderConfig]` | YAML 顺序原样 | 只在 `__init__` 里用一次，之后没有任何读取点 |
| `model_name_to_provider_config` | `Dict[str, ModelProviderConfig]` | 全名 → 那份 provider 配置 | 四个取实例方法的第一道判断 |
| `embedding_models` / `llm_models` / `reranker_models` / `audio_models` | 四个 `List[ModelConfig]` | 每个元素只有 `name` 与 `type` | `/v1/internal/models` 的返回体 |
| `_embedder_cache` / `_llm_cache` / `_reranker_cache` / `_audio_cache` | 四个 `Cache(maxsize=50)` | 全名（或全名+参数的元组）→ 活客户端 | 四个取实例方法 |

注意 `provider_configs` 是**用完即弃**的中间产物：它被 `_initialize_models` 遍历一次，此后再没有任何代码读它。它仍然挂在对象上，但全仓除了 `__init__` 里那个 `for` 之外没有第二个读取点。这意味着「一共有几个 provider」这个信息在运行期实际上只剩一张没人用的列表——所有对外可见的结构（四个列表、那张映射）都已经被拍平成「每个模型名一条」，provider 这个层级消失了。

### 四个缓存键，三种形状

| 缓存 | 键 | 值的类型 | 键为什么这样设计 |
|---|---|---|---|
| `_embedder_cache` | `model_name: str` | `OpenAIEmbeddings` | 嵌入行为只由模型决定，没有运行期可调参数 |
| `_llm_cache` | `(model_config.name, stream)` | `ChatOpenAI` | 流式与非流式是**两个不同的 LangChain 客户端形态**，必须分开建 |
| `_reranker_cache` | `(model_name, top_k)` | `InfinityRerankerSvc` | `top_k` 存在实例字段上，不同 `top_k` 不能共用 |
| `_audio_cache` | `model_name: str` | `AudioProcessingSvc` | 表单参数在 `__init__` 里定死，没有外部可调项 |

<figure class="wiki-viz" data-viz="cognita-gateway-providers" data-kind="array-segments" data-title="一个 provider 段如何并行贡献四类模型：四个 *_model_ids 列表各占一段，注册时按类型分发"></figure>

### `ModelConfig` 只有三个字段，而 `type` 其实是字符串

```python
class ModelConfig(ConfiguredBaseModel):
    name: str
    type: Optional[ModelType] = None
    parameters: Optional[Dict[str, Any]] = Field(default_factory=dict)
```

`ModelType` 是一个 `str` 枚举，四个成员：`chat`、`embedding`、`reranking`、`audio`。`type` 标注成 `Optional` 带着一条 TODO 注释——作者自己写着「这不该是 Optional」，理由是这些 DTO 层与服务层共用了同一个类。

真正的细节在基类：`ConfiguredBaseModel` 的 `model_config` 是 `ConfigDict(use_enum_values=True)`。这个开关让 pydantic 在解析时**把枚举成员落成它的字符串值**。所以注册出来的 `ModelConfig.type` 不等于 `ModelType.chat`，而等于字符串 `"chat"`。`/v1/internal/models` 把它 `model_dump()` 出去时，前端拿到的是一个普通字符串，而不是枚举名。**判断「这个模型是不是 chat」要写成 `== "chat"` 或 `== ModelType.chat`，两者在 `str` 枚举上都能成立，但 `is` 会失败。**

<figure class="wiki-viz" data-viz="cognita-gateway-map" data-kind="graph-relate" data-title="全名到 provider 配置的映射：provider_name 与 model_id 拼成键，四个列表拿到的是不含 base_url 的 ModelConfig"></figure>

## 怎么实现的

### 第一步：四个缓存先于一切建好

类体里没有类属性，四个缓存全部在 `__init__` 的头四行建出来：

```python
MAX_CACHE_SIZE = 50
create_cache = lambda: Cache(maxsize=MAX_CACHE_SIZE)

self._embedder_cache = create_cache()
self._llm_cache = create_cache()
self._reranker_cache = create_cache()
self._audio_cache = create_cache()
```

这里有三个决定值得逐个看。`create_cache` 是一个 `lambda` 而不是 `def`，只因为它只有一行；它存在的唯一理由是让「四个缓存尺寸相同」这件事在代码里只写一遍。`Cache` 类来自 `cachetools`，是那个库的基类而不是 `LRUCache` 或 `TTLCache`——后面会专门讲这个选择的后果。`maxsize` 计的是**条目数**：`Cache` 默认的 `getsizeof` 恒返回 1，所以五十个缓存项就是五十个客户端对象，无论每个对象内部占多少内存。

一条容易忽略的推论：**缓存里装的是活连接**。`ChatOpenAI` 内部持有一个 httpx 客户端，`OpenAIEmbeddings` 也是。被淘汰不只是丢一个引用，还会让那套连接池等着被 GC 回收。所以五十这个数字同时是「内存上限」和「连接池上限」——如果真有一天要调，它不是个随便的阈值。

### 第二步：整份 YAML 在 `__init__` 里一次读完

```python
logger.info(f"Loading models config from {settings.MODELS_CONFIG_PATH}")
with open(settings.MODELS_CONFIG_PATH) as f:
    data = yaml.safe_load(f)
logger.info(f"Loaded models config: {data}")
```

`open()` 没带 `encoding`，所以用的是平台默认编码。在 Linux 容器里是 UTF-8，在 Windows 开发机上可能是 GBK——如果 YAML 里有中文注释，同一份文件在两种环境下会有不同的行为。`safe_load` 是正确选择（`load` 会构造任意 Python 对象）。

那条 `Loaded models config: {data}` 的日志把整份配置打进了 INFO 级别。它打的是结构不是密钥——`api_key_env_var` 存的是变量名，钥匙本身在环境变量里。但 `base_url` 与 `default_headers` 会原样出去，`default_headers` 里如果有租户标识或内部 token，这行日志就是泄露路径。

往下还有一行关键的容错：

```python
self.provider_configs = [
    ModelProviderConfig.model_validate(item)
    for item in data.get("model_providers", [])
]
```

`data.get("model_providers", [])` 意味着**顶层键名写错时程序不会报错**。把 `model_providers` 写成 `model_provider`，`data` 就是一个普通字典，`.get` 返回空列表，`provider_configs` 为空，四个列表全空，`model_name_to_provider_config` 是空字典。网关照常构造成功，前端模型下拉框空着。要等到用户建 collection 时选不到嵌入模型，才会有人往回查——而那时离真正的原因隔着一次重启和一份 YAML。

### 第三步：`provider_configs` 逐条转成 pydantic 模型

`model_validate` 在列表推导里逐条跑。`ModelProviderConfig` 的两个必填字段是 `provider_name` 与 `api_format`，`api_key_env_var` 也是必填的 `str`。所以三种 YAML 事故在这一次推导里就炸：

- 漏了 `provider_name` → pydantic 报 `Field required`。
- 漏了 `api_format` → 同样报 missing。注意**这个字段没有任何读取点**，但它仍然强制你写。这是「声明的字段即使不用也要填」的典型代价。
- 漏了 `api_key_env_var` → 同样报 missing。这是第一章那个坑的来源。

反过来，多写的键是**静默丢弃**的。`ConfiguredBaseModel` 只设了 `use_enum_values`，`extra` 保持 pydantic 默认的 `ignore`。所以把 `llm_model_ids` 写成 `llm_model_id`（少一个 s），pydantic 不会报错，那个列表取默认空值，这个 provider 的 LLM 就凭空消失了。这和上一页讲的 `Settings` 开 `extra="allow"` 是两种相反的失手方式：那边是把错键留下来当属性，这边是把错键悄悄扔掉。**两种都不会报错，都只表现为「某个东西不生效」。**

### 第四步：`_initialize_models` 一个循环干两件事

```python
for provider_config in self.provider_configs:
    if provider_config.api_key_env_var and not os.environ.get(
        provider_config.api_key_env_var
    ):
        raise ValueError(
            f"Environment variable {provider_config.api_key_env_var} not set. "
            f"Cannot initialize the model gateway."
        )
    self._register_models(provider_config)
```

顺序是**先验钥匙、再注册**。所以一个 provider 的模型要么全进表、要么一个都不进，不存在「注册了一半」的中间态。

判据本身有三层细节。`provider_config.api_key_env_var` 在真值位置，空串是假——所以 `api_key_env_var: ""` 的 provider 整段跳过，不需要任何环境变量。`not os.environ.get(name)` 用的是 `os.environ.get` 而不是 `os.environ[name]`，取不到返回 `None`，取到空串返回 `""`，两者都是假，**所以「变量存在但是空串」与「变量不存在」被当成同一件事**。这与 `docker-compose.yaml` 的写法直接相关：它写的是 `INFINITY_API_KEY=${INFINITY_API_KEY}`，宿主机上没设这个变量时 Compose 会传一个空字符串进去，容器里看到的是「存在但为空」，照样抛这个 `ValueError`。

代价是**一个用不上的 provider 也能拦住整个进程**。只想用本地 embedding、不配 whisper 的部署，如果样例 YAML 里那三段没删，`faster-whisper` 那段会因为 `api_key_env_var: ""` 而放过——这一条恰好不炸。反过来，`local-infinity` 那段要 `INFINITY_API_KEY`，你如果压根不用 Infinity，必须把它整段删掉，否则进程起不来。**「不要某个 provider」的唯一表达方式是把它从 YAML 里删掉，没有开关。**

### 第五步：`_register_models` 的四行映射表

```python
model_mappings = {
    ModelType.embedding: ("embedding_model_ids", self.embedding_models),
    ModelType.chat: ("llm_model_ids", self.llm_models),
    ModelType.reranking: ("reranking_model_ids", self.reranker_models),
    ModelType.audio: ("audio_model_ids", self.audio_models),
}

for model_type, (attr_name, model_list) in model_mappings.items():
    model_ids = getattr(provider_config, attr_name, [])
    for model_id in model_ids:
        model_name = f"{provider_config.provider_name}/{model_id}"
        self.model_name_to_provider_config[model_name] = provider_config
        model_list.append(ModelConfig(name=model_name, type=model_type))
```

这张表把「枚举成员 → 属性名 + 目标列表」三样东西绑在一行里。它的价值在新增类型时体现：`ModelType` 加一个成员，这里加一行，其余代码不动。注意映射表里存的是**列表对象的引用**而不是列表名，所以 `model_list.append` 直接改的是 `self.llm_models` 那一个对象。

`getattr(provider_config, attr_name, [])` 的第三个参数是死代码：那四个属性在 `ModelProviderConfig` 上都有 `default_factory=list`，永远存在，`getattr` 不会走默认值分支。真正决定「这个类型有没有模型」的是 YAML 里那个列表空不空。

字典字面量的迭代顺序就是插入顺序，所以注册顺序恒为 **embedding、chat、reranking、audio**。这个顺序有一个可见后果：如果两个 provider 都声明了**同一个全名**（比如都叫 `local/qwen`），`model_name_to_provider_config` 里后注册的赢，但两个 `ModelConfig` 会**都留在列表里**。于是前端下拉框出现两个同名条目，取实例时永远命中后一个 provider 的 `base_url`。列表与映射在这一刻不一致，而且没有任何报错。

`ModelConfig(name=..., type=model_type)` 这里传进去的是枚举成员，但 `use_enum_values=True` 会在校验时把它落成字符串。所以列表里的 `type` 是 `"chat"` 而不是 `ModelType.chat`。

### 第六步：名字拼接是全篇唯一的键生成规则

`f"{provider_config.provider_name}/{model_id}"` 这一行生成了全篇所有的键。它有两个后果，都是真实存在的。

第一，**`model_id` 自己可以带斜杠**。样例里 TrueFoundry 那段的写法是 `llm_model_ids: ["openai-main/gpt-4o-mini", ...]`，而 `provider_name` 是 `truefoundry`，拼出来是 `truefoundry/openai-main/gpt-4o-mini`——两段斜杠。这不是缺陷，是刻意的：TrueFoundry 的模型名本身就是 `<账号>/<模型>` 的形状，网关只需要在最左边保证「第一段是 provider 标签」。

第二，**反解析必须把第一段之后的所有段都留下**。三个取实例方法用 `model_id = "/".join(model_name.split("/")[1:])`，audio 那个用 `_, model = model_name.split("/", 1)`。对两段和三段的名字，两者结果相同。差别只在**不含斜杠的名字**上：`"/".join("qwen".split("/")[1:])` 得到空串 `""`，而 `"qwen".split("/", 1)` 只有一个元素，解包两个变量会抛 `ValueError: not enough values to unpack`。这条差异不可达，因为四个取实例方法都在前面先查了注册表，没注册的名字到不了这一步；但如果哪天有人把那段校验挪走，audio 这条路会以解包错误的形式炸，而另外三条会带着空模型名去发请求。

```python
if model_name not in self._embedder_cache:
    if model_name not in self.model_name_to_provider_config:
        raise ValueError(
            f"Model {model_name} not registered in the model gateway."
        )
    provider_config = self.model_name_to_provider_config[model_name]
    api_key = self._get_api_key(provider_config)
    model_id = "/".join(model_name.split("/")[1:])
```

四个方法共用同一个骨架：先查缓存，miss 再查注册表，未注册抛 `ValueError`，注册了就去取钥匙、切出 `model_id`、构造客户端、写回缓存、最后**从缓存里读出来返回**。最后那句「写回再读出」不是为了炫技：它是为了让返回值恒等于缓存里当前的那个对象，在并发下至少保证「大家拿到的都是最后一次写入的那个」。

### 第七步：`_get_api_key` 的三种返回值

```python
def _get_api_key(self, provider_config: ModelProviderConfig) -> str:
    if not provider_config.api_key_env_var:
        return "EMPTY"
    return os.environ.get(provider_config.api_key_env_var, "")
```

三个分支对应三种状态：

| `api_key_env_var` | 环境变量 | 返回值 | 含义 |
|---|---|---|---|
| `""` | 无关 | 字面量 `"EMPTY"` | 这个端点不要鉴权 |
| `"INFINITY_API_KEY"` | 有值 | 那个值 | 正常路径 |
| `"INFINITY_API_KEY"` | 缺或空 | `""` | 启动期已拦，运行期到不了 |

`"EMPTY"` 这个字面量哨兵值得单说。它不是 `None`、不是空串，是一个**看起来像密钥的普通字符串**。有些 OpenAI 兼容服务要求 `Authorization` 头必须存在但内容任意，所以传一个占位串能过；另一些服务会校验这个头，那就得真的配钥匙。**网关无法区分这两种服务，只能把这个决定交给 `api_key_env_var` 写不写。**

下游拿到的后果是具体的：`InfinityRerankerSvc` 里是 `if self.api_key:`，字符串 `"EMPTY"` 是真值，于是它会给 Infinity 发 `Authorization: Bearer EMPTY`；`AudioProcessingSvc` 同理。`OpenAIEmbeddings` 与 `ChatOpenAI` 接受这个值并原样放进请求头。所以「不鉴权」这条路的实际表现是「发一个假密钥」，能不能通过完全取决于服务端。

### 第八步：取嵌入模型时的那个字符串耦合

```python
self._embedder_cache[model_name] = OpenAIEmbeddings(
    openai_api_key=api_key,
    model=model_id,
    openai_api_base=provider_config.base_url,
    check_embedding_ctx_length=(provider_config.provider_name == "openai"),
)
```

四个构造参数里，前三个都是「配置的直接映射」，第四个是一个**把 provider 标签当条件**的分支。`check_embedding_ctx_length` 是 LangChain 的一个开关：开着时它会先用 tiktoken 把文本切成 token 再截断，以适配上下文长度；关着时直接交给服务端处理。原版 OpenAI 端点需要这个处理，兼容端点往往不需要、甚至没有对应的 tiktoken 编码表，开着就会在客户端抛编码器找不到的错。

问题在于判据是 `provider_config.provider_name == "openai"`——比的是**标签**，不是 `api_format`，也不是 `base_url` 的域名。所以：

- 把 provider 命名成 `openai` 的自建代理 → 打开，符合意图。
- 把 provider 命名成 `openai-proxy` 或 `local-ollama` 的真 OpenAI 兼容服务 → 关闭，可能是对的。
- 把 provider 命名成 `openai` 但指向一家非 OpenAI 实现 → 打开，可能炸。

**一个纯展示用的名字承担了行为开关的职责**，这是全篇最脆的一处耦合。它和 `api_format` 那个字段形成对照：后者声明了、必填、没人读；前者没声明、没人以为它有语义、却决定了一条真实分支。

### 第九步：取 LLM 时参数从 `ModelConfig` 里来

```python
parameters = model_config.parameters or {}
self._llm_cache[cache_key] = ChatOpenAI(
    model=model_id,
    temperature=parameters.get("temperature", 0.1),
    max_tokens=parameters.get("max_tokens", 1024),
    streaming=stream,
    api_key=api_key,
    base_url=provider_config.base_url,
    default_headers=provider_config.default_headers,
)
```

唯一一个吃 `ModelConfig.parameters` 的类型。四个参数各有默认：`temperature` 缺省 0.1（不是 LangChain 自己的 0.7），`max_tokens` 缺省 1024。`streaming` 来自方法签名而不是 `parameters`，这是刻意的——流式是「怎么送回来」而不是「生成什么」，所以它进缓存键。

`parameters or {}` 里的 `or` 是必要的：`ModelConfig.parameters` 的类型是 `Optional[Dict[str, Any]]`，显式传 `None` 是合法的（虽然 `default_factory` 会给空字典）。这一层兜底避免了 `None.get(...)`。

`default_headers` 是四类里**只有 LLM 支持**的能力。样例里 TrueFoundry 那段用它带 `X-TFY-METADATA`，把一次请求标记成 `Cognita-LLM-Request` 供网关侧做归属统计。这个字段在 embedder、reranker、audio 三条路上被完全丢弃——如果你以为它是「这个 provider 的所有请求都加这些头」，那就是误解。

至于 `parameters` 不在缓存键里这件事，它在下一章会以「改了 temperature 没生效」的形式出现，细节留给 `a03` 那一页（讲键设计与参数隔离的正是它）。

### 第十步：取 reranker 时 `top_k` 进了键

```python
cache_key = (model_name, top_k)
...
self._reranker_cache[cache_key] = InfinityRerankerSvc(
    model=model_id,
    api_key=api_key,
    base_url=provider_config.base_url,
    top_k=top_k,
)
```

`InfinityRerankerSvc` 是一个 pydantic 模型（继承 `BaseDocumentCompressor`），四个声明字段 `model`、`top_k`、`base_url`、`api_key`。这一点决定了它的构造方式：**它是按字段名传的，`api_key=None` 也合法**。网关总是传一个字符串（真的或 `"EMPTY"`），所以 `compress_documents` 里那个 `if self.api_key:` 永远成立。

`top_k` 之所以必须进键，是因为它被存成了实例字段：`compress_documents` 末尾用 `[: self.top_k]` 截断。两个调用方要不同的 `top_k`，共用一个实例就会互相干扰。**这是四类里唯一一次「运行期参数进缓存键」的正确示范**，而 LLM 那条路恰好没这么做——两处代码的判据不一致，不是疏忽，是两种权衡的产物。

顺带一提 `compress_documents` 的返回：它把 `relevance_score` 写进每个文档的 `metadata`，然后返回**重排后的文档对象本身**。所以这次调用不产生新文本，只是在原有 Document 上盖了一个分数字段、换了一下顺序。

### 第十一步：取 audio 时表单在构造期定死

```python
_, model = model_name.split("/", 1)
self._audio_cache[model_name] = AudioProcessingSvc(
    api_key=api_key,
    base_url=provider_config.base_url,
    model=model,
)
```

`AudioProcessingSvc.__init__` 里预置了一张表单：

```python
self.data = {
    "model": self.model,
    "temperature": 0.1,
    "response_format": "json",
    "language": "en",
    "timestamp_granularities": "segment",
    "stream": "true",
}
```

六个键全部硬编码。`language: "en"` 是最实际的一条限制——**转写语言固定为英文**，想转中文得改代码。`stream: "true"` 是字符串而不是布尔的 `True`，因为这张表单最终被 `aiohttp.FormData` 逐项 `str(value)` 塞进 multipart 请求体，全是文本字段。`temperature` 在转写里通常无意义，写在这里是照抄 OpenAI 的接口形状。

这也解释了为什么 `_audio_cache` 的键只是一个字符串：没有第二个可调参数能进键，构造参数完全由模型名与环境决定。

### 第十二步：淘汰是「先插入先出」，不是 LRU

这是全篇最容易被误判的一条。`create_cache` 建的是 `Cache(maxsize=50)`，不是 `LRUCache`。两者的差别在 `cachetools` 的基类实现里：

- `Cache.__getitem__` 直接查内部字典，**不做任何顺序调整**。
- `Cache` 自己没有定义 `popitem`，所以继承 `MutableMapping.popitem`，它取的是 `next(iter(self))`——内部字典的第一个键，也就是最早插入的那个。
- `Cache.__setitem__` 在插入新键前执行 `while self.__currsize + 1 > maxsize: self.popitem()`。

三条合起来的行为是：**容量满了就把最早插入的键挤出去，命中的次数完全不影响谁被淘汰**。`LRUCache` 会在每次 `__getitem__` 里把键移到末尾，`Cache` 不会。

后果在真实负载下很具体。假设你有三类模型在同一个 embedding 缓存里——一个 chat 高频用、一个 embedder 每个索引作业用一次——如果 chat 那个是先建出来的，那么第五十一个新模型进来时，被挤掉的就是它。下一个请求再取它，缓存 miss，重建一个 httpx 客户端。**热点对象被淘汰、冷对象留下，这是 FIFO 的固有行为，不是 bug，但如果按 LRU 的直觉去读代码就会误判。**

还有一个更细的：`Cache.__setitem__` 在键已存在时**只更新值，不动位置**。所以一个早期插入的键即使被反复重写，仍然排在最前面、仍然最先被淘汰。`while` 循环里 `popitem()` 可能连续弹多次（当 `maxsize` 被改成比 1 小的值时第一次就抛 `ValueError: value too large`），五十这个值下每次只弹一个。

### 第十三步：没有锁，也没有 `lru_cache`

四个缓存是裸字典语义，取实例的方法没有任何同步原语。对比一下标准库的 `functools.lru_cache`：它是线程安全的（内部有锁），而这里的 `Cache` 不是。`lru_cache` 也用不上——它的键必须是全部位置参数的哈希，而这里四类模型的键形状不同，还要在 miss 之后走一段带 `raise` 的构造逻辑，装饰器表达不了。

并发下的实际行为是这样的：两个请求同时取同一个 embedder，都看到 `model_name not in self._embedder_cache`，都进构造分支，各自建一个 `OpenAIEmbeddings`（各带一套连接池），然后先后写回缓存，最后都执行 `return self._embedder_cache[model_name]` 读回最后写入的那个。**返回值是一致的，代价是白建了一个客户端**，那个客户端会随引用计数掉到零被回收。更糟的窗口在 `Cache.__setitem__` 的淘汰循环里：两个线程同时触发淘汰，`popitem` 可能对同一个键操作两次，`__delitem__` 里 `del self.__data[key]` 抛 `KeyError`。

这个窗口是可达的：建 collection 的路由（`routers/collection.py`）与查询控制器的 `_get_vector_store`（`query_controllers/base.py`）在同一个进程里都会走 `get_embedder_from_model_config`，而 FastAPI 把同步端点丢进线程池执行，两个用户同时建集合与提问就会撞上。**这段代码能正常工作，靠的是「同一个模型名的构造开销允许重复」与「字典操作被 GIL 保护得足够细」这两件运气**，而不是靠设计。

### 第十四步：模块级单例把一切都锁在 `import` 期

文件最后一行是 `model_gateway = ModelGateway()`。这一行意味着：读 YAML、验钥匙、注册四个列表、建四个空缓存，全部发生在**第一次 import 这个模块**的时候。仓里有七个模块 `from backend.modules.model_gateway.model_gateway import model_gateway`（`indexer.py`、`routers/collection.py`、`routers/internal.py`、`query_controllers/base.py`、三个解析器），其中前四个都挂在启动链上，所以任何一条真实启动路径都会在几十毫秒内撞上这次构造。

代价和 `Settings` 那页是同一类但更重：**没有 `get_model_gateway()` 工厂，就没有「每个测试用例一份干净网关」的入口**。测试要么 monkeypatch 模块属性，要么让 `MODELS_CONFIG_PATH` 指向一份专门的测试 YAML。后者还要求那份 YAML 里的每个 provider 的 `api_key_env_var` 在当前进程环境里都有值——否则 `import` 直接抛。

收益也是同一类：**配置错误的报错时机被钉在启动的第一个毫秒**。一份写错的 YAML 不会让一个「半套模型可用」的进程跑起来然后在某个下午返回 500。

## 一次操作里数据怎么变

拿两个真实的请求走完：同一个 collection 的第一次问答，与第二次问答。中间不加任何配置改动。

| 步 | 发生了什么 | `_llm_cache` 的形状 | `model_name_to_provider_config` |
|---|---|---|---|
| 0 | 进程启动，YAML 里 `local-ollama` 声明了一个 LLM | `Cache(maxsize=50, currsize=0)` | `{"local-ollama/qwen2:1.5b": <provider>}` |
| 1 | 请求进来，`base.py` 调 `_get_llm(model_config, stream=False)` | 不变 | 不变 |
| 2 | `cache_key = ("local-ollama/qwen2:1.5b", False)`，`in` 判假 | 不变 | 不变 |
| 3 | 查注册表：键在字典里，取出 provider 配置 | 不变 | 被读一次 |
| 4 | `_get_api_key` 看到 `api_key_env_var: ""`，返回 `"EMPTY"` | 不变 | 不变 |
| 5 | `"/".join(...)` 切出 `model_id = "qwen2:1.5b"` | 不变 | 不变 |
| 6 | `ChatOpenAI(...)` 构造，`temperature=0.1`、`max_tokens=1024`、`streaming=False` | 不变 | 不变 |
| 7 | 写回缓存，再读出来返回 | `currsize=1`，一个键 | 不变 |
| 8 | 第二次请求，同一模型、同一 `stream` | 不变 | 不变 |
| 9 | `cache_key in self._llm_cache` 判真 | 不变 | **完全没被读** |
| 10 | 直接返回缓存里的那个对象 | 不变 | 不变 |

第 9 步是这张表最该记住的一行：**命中路径只碰一次缓存字典，不碰配置、不碰环境变量、不碰注册表**。所以「进程起来之后改环境变量里的 API key」是无效操作——对象已经建好了。想换钥匙只能重启。

### 首次取用：一次 miss 的账单

一次 miss 做五件事：算键、查注册表、读环境变量、切模型名、构造客户端。前四件都是内存操作，第五件是全部开销所在。

`ChatOpenAI` 的构造会解析 `base_url`、装配认证头、建一个 httpx 客户端（默认连池上限按 LangChain 的默认值），还会校验 `model` 与 `base_url` 的搭配。`OpenAIEmbeddings` 的构造更重一点，因为它要把 `model` 映射到一个 tiktoken 编码表——**这是为什么 `check_embedding_ctx_length=False` 在自建服务上有意义：它跳过了那次映射**。

这些开销在 miss 路径上付一次，之后每次命中都是零。

### 第二次取用：hit 只碰一次字典

命中路径只有两行有效代码：`if cache_key not in self._llm_cache` 与 `return self._llm_cache[cache_key]`。第二次 `in` 判真，`return` 直接取值。

注意 `Cache.__contains__` 的实现是 `key in self.__data`，没有副作用；`__getitem__` 在基类 `Cache` 里也没有副作用（`LRUCache` 会移动键位置，这里不会）。所以命中路径真的只是两次字典查找。

<figure class="wiki-viz" data-viz="cognita-gateway-caches" data-kind="collection-state" data-title="四个 Cache 在运行一段时间后的占用：容量各 50、互不共享、淘汰按插入顺序"></figure>

### 第 51 个键进来时谁被挤掉

假设 `_llm_cache` 已经装满了五十个键，现在取第 51 个不同的键：

1. `cache_key not in self._llm_cache` 判真。
2. 查注册表、取钥匙、切名字、构造第 51 个 `ChatOpenAI`。
3. `self._llm_cache[cache_key] = ...` 进入 `Cache.__setitem__`。
4. `currsize(50) + 1 > maxsize(50)` → 真，执行一次 `popitem()`。
5. `MutableMapping.popitem` 取 `next(iter(self.__data))`——**最早插入的那个键**，与它被用过多少次无关。
6. `currsize` 回到 49，`50 + 1 > 50` 判假，循环结束，写入新键，`currsize` 回到 50。

被挤掉的那个客户端不报错、不关闭连接、不打日志。下一次有人取它时重新构造。**如果你观察到的现象是「某个模型每隔一会儿就要重新初始化一次」，那不是泄漏，是 FIFO 在正常工作。**

### 三处对照值得记住

**第一，四个缓存各自独立淘汰。** embedder 满了不会碰 LLM，reranker 满了不会碰 audio。这是四个 `Cache` 而不是一个共享 `Cache` 的唯一理由：一类模型的容量压力不该传染到另一类。代价是**总上限是 4×50=200 个客户端**，而且没有任何跨类型去重——同一个 provider 的 `base_url` 会被四个不同的客户端各解析一遍。

**第二，`stream` 让同一个模型的实例数翻倍。** 一个模型如果既被流式问答用、又被非流式用，缓存里就有两个 `ChatOpenAI`。这不是浪费——`streaming` 是构造参数，改不了；但意味着五十的有效容量在混合负载下只有二十五个模型。

**第三，注册表与缓存是两个生命周期。** `model_name_to_provider_config` 在 `__init__` 里定型，之后**只读**；四个缓存在运行期增删。所以「为什么这个模型在列表里但取不到实例」这个问题的答案永远在缓存之外的注册表里——两者的键集合一开始是同一个（每个注册的模型名），之后缓存会因淘汰而变小。

## 关键取舍

### 取舍一：用「名字字符串」做唯一键，而不是对象引用

代价是**同名冲突不可检测**。两个 provider 声明同一个 `provider_name` 与同一个 `model_id`，拼出来的全名一样，`model_name_to_provider_config` 后写覆盖先写，但两个 `ModelConfig` 都在列表里。前端显示两条一模一样的选项，取实例时永远用后一个的 `base_url`。代码里没有任何一处检查这种冲突。

换成「注册时发现重复就抛异常」会怎样？这在多租户部署里是合理的，但在 cognita 当前的配置形态下会误伤：`deployment/deploy.py` 生成的配置里 `truefoundry` 与 `local-infinity` 各声明一套，如果哪天两家都提供 `mixedbread-ai/mxbai-embed-large-v1`，全名是 `truefoundry/mixedbread-ai/...` 与 `local-infinity/mixedbread-ai/...`，不冲突。真正的冲突只发生在 `provider_name` 也相同时，那基本是复制粘贴事故。**用「名字即身份」换掉一套冲突检测**，代价是把判重推给了运维。

### 取舍二：四个独立缓存，而不是一个带类型前缀的缓存

代价是**总容量翻四倍且无法整体调节**。`MAX_CACHE_SIZE` 是一个模块级常量，四个缓存都读它，想给 LLM 多留一些、给 audio 少留一些是做不到的。

换成「一个 `Cache(maxsize=200)` + `(type, key)` 复合键」会怎样？代码上更省，但淘汰语义会坏掉：FIFO 下，一批 embedding 的集中注册会把所有 LLM 客户端挤出去，而那批 embedding 之后可能再也用不到。**用四倍的内存上限换掉「一类模型的流量冲击另一类」**，在一个四类模型使用频率差异极大的系统里是明显划算的。

### 取舍三：启动期硬失败，不做惰性可用性检查

代价是**一个用不上的 provider 也能拦住整个进程**。只想用本地 embedding 的部署，必须把 Infinity 与 whisper 那两段从 YAML 里删掉，否则 `INFINITY_API_KEY` 缺失就是启动失败。

换成「取实例时才检查钥匙」会怎样？启动变宽松了，但失败点从「部署时」挪到了「用户第一次提问时」。那时进程已经跑起来、collection 已经建好、前端已经拿到模型列表，报错会以一次 500 的形式出现在某个用户的屏幕上。**用「部署期一次硬失败」换掉「运行期随机失败」**，这个交易与上一页 `Settings` 的选择是同一个思路，只是这次代价更具体：你无法在同一个进程里既启用 Infinity 又容忍它的钥匙缺失。

### 取舍四：`Cache` 而不是 `LRUCache`

代价是**热点模型也会被淘汰**。FIFO 不认识「谁被用得最多」，只认识「谁先进来」。一个每分钟被调一千次的 LLM，只要它是最早注册的几个之一，第五十一个模型进来时照样被挤掉。

换成 `LRUCache` 会怎样？只需改一个类名，`popitem` 就变成「最久未用」。代价是每次 `__getitem__` 都要动一次有序字典（`move_to_end`），命中路径从「两次字典查找」变成「一次字典查找 + 一次链表移动」。在一个每秒数百次命中的路径上这是可测的开销。**用「命中路径零成本」换掉「淘汰策略更聪明」**——作者选了前者，而这个选择在模型数量远小于 50 的典型部署里根本不触发淘汰，所以是合理的最优化。

## 边界与常见误解

**误解一：以为缺 API key 会在取实例时报错。** 实际 `_initialize_models` 在 `import` 期就抛 `ValueError`，进程起不来；取实例路径只查「这个名字注册过没有」，**完全不读环境变量以外的钥匙状态**。所以运行期想换钥匙只能重启进程。

**误解二：以为 `api_key_env_var` 可以省略。** 它在 `ModelProviderConfig` 里是必填 `str`，没有默认值，省了 pydantic 在 `model_validate` 阶段报 `Field required`。不需要鉴权的端点必须显式写 `api_key_env_var: ""`——空串才是「不要钥匙」的表达。

**误解三：以为 `api_key_env_var: ""` 表示「没有钥匙」。** 实际 `_get_api_key` 返回的是字面量 `"EMPTY"`，一个非空字符串。它会被原样塞进 `Authorization: Bearer EMPTY`。所以「不鉴权」这条路的真实语义是「发一个假密钥，指望服务端忽略它」。

**误解四：以为 `api_format: openai` 会决定用哪个客户端实现。** 全仓没有一处读取这个字段。四个取实例方法硬编码了客户端类：embedder 与 LLM 用 `langchain_openai`，reranker 用 `InfinityRerankerSvc`，audio 用 `AudioProcessingSvc`。**「这个 provider 走 OpenAI 协议」这件事是靠类的选择表达的，不是靠配置字段**。

**误解五：以为音频模型也会出现在 `/v1/internal/models` 里。** 那个路由只判三个类型：`embedding` → `get_embedding_models()`，`chat` → `get_llm_models()`，`reranking` → `get_reranker_models()`，其余全部落进 `else` 返回 400 `Invalid model type`。`get_audio_models()` 这个方法定义了、注册了数据、但**没有任何路由调用它**。所以音频模型只能在解析器里按名字直接取。

**误解六：以为四个缓存是 LRU。** `create_cache` 建的是 `cachetools.Cache`，`__getitem__` 不重排顺序，`popitem` 取内部字典的第一个键，也就是**最早插入**的那个。命中次数不影响淘汰顺序。要 LRU 得换 `LRUCache`，代码里没换。

**误解七：以为 `WebParser` 也走这个网关取模型。** 它调的是 `model_gateway.get_model_provider_config(model_config.name)`，但 `ModelGateway` 上**没有这个方法**——四个 `get_*_from_model_config` 之后直接是模块级的 `model_gateway = ModelGateway()`。所以网页解析器只要配上 `llm_extraction_config`，就会在构造抽取策略时抛 `AttributeError`。这是全仓唯一一处对网关的调用走了一条不存在的路。

**误解八：以为 `ModelConfig.type` 是 `ModelType` 枚举。** `ConfiguredBaseModel` 开着 `use_enum_values=True`，pydantic 在解析时把枚举成员落成它的字符串值。所以列表里拿到的 `type` 是 `"chat"`、`"embedding"` 这样的普通字符串。`== ModelType.chat` 成立（`str` 枚举与字符串比较相等），`is ModelType.chat` 不成立。

**误解九：以为 YAML 里写错字段名会报错。** `ConfiguredBaseModel` 没有改 `extra`，保持 pydantic 默认的 `ignore`。`llm_model_id`（少一个 s）被静默丢弃，那个列表取默认空值，这个 provider 的 LLM 从列表里消失，没有任何日志。

<figure class="wiki-viz" data-viz="cognita-gateway-reject" data-kind="flow-chart" data-title="两处拒绝发生在两个时刻：启动期的缺 API key，与取实例时的未注册"></figure>

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `backend/modules/model_gateway/model_gateway.py` | `MAX_CACHE_SIZE` | 四个缓存共用的条目上限，硬编码 50 |
| `backend/modules/model_gateway/model_gateway.py` | `create_cache` | 建 `Cache(maxsize=50)` 的 lambda，决定 FIFO 而非 LRU |
| `backend/modules/model_gateway/model_gateway.py` | `ModelGateway` | 读 YAML、注册四类、四个取实例方法、四个缓存 |
| `backend/modules/model_gateway/model_gateway.py` | `_register_models` | 四行 `model_mappings` 表；全名拼接；映射与列表双写 |
| `backend/modules/model_gateway/model_gateway.py` | `_get_api_key` | `"EMPTY"` 哨兵与环境变量读取 |
| `backend/types.py` | `ModelType` | 四个类型成员，`str` 枚举 |
| `backend/types.py` | `ModelConfig` | `name` / `type` / `parameters` 三字段，`type` 落成字符串 |
| `backend/types.py` | `ModelProviderConfig` | 九个字段，`api_format` 与 `api_key_env_var` 必填 |
| `backend/modules/model_gateway/reranker_svc.py` | `InfinityRerankerSvc` | pydantic 压缩器，四字段含 `top_k` |
| `backend/modules/model_gateway/reranker_svc.py` | `compress_documents` | `/rerank` 往返、按 `relevance_score` 降序、写回 metadata |
| `backend/modules/model_gateway/audio_processing_svc.py` | `AudioProcessingSvc` | 构造期定死的六键表单，`language` 硬编码 `en` |
| `backend/modules/model_gateway/audio_processing_svc.py` | `get_transcription` | 流式逐行读、剥 `data: ` 前缀 |
| `backend/server/routers/internal.py` | `get_enabled_models` | `/v1/internal/models`，只判三个类型 |
| `models_config.sample.yaml` | `model_providers` | 三种 provider 形态的样例：无鉴权、要 key、纯音频 |

## 参考

- [cachetools 文档](https://cachetools.readthedocs.io/en/latest/)：`Cache` 与 `LRUCache` 的差别——基类不做访问重排，`popitem` 取内部字典首键，这正是本文第十二步的判据来源。
- [LangChain ChatOpenAI 集成](https://python.langchain.com/docs/integrations/chat/openai/)：`temperature`、`max_tokens`、`streaming`、`default_headers` 这些构造参数的实际含义，以及哪些能在实例建好后改（答案是不能）。
- [LangChain OpenAIEmbeddings](https://python.langchain.com/docs/integrations/text_embedding/openai/)：`check_embedding_ctx_length` 开关的作用——它决定了文本是先被 tiktoken 切 token 再截断，还是直接交给服务端。
- [Infinity 推理服务](https://github.com/michaelfeil/infinity)：`/rerank` 接口的请求与响应形状，`return_documents: false` 时只回 `index` 与 `relevance_score`。
- [cognita 官方仓库](https://github.com/truefoundry/cognita)：`backend/modules/model_gateway/` 与 `models_config.sample.yaml`、`truefoundry.yaml` 三处配置形态的对照来源。

## 与主核 / AI 的关系

主核没有「模型网关」这个概念——它自己就是被调用的一方。但这一页的四个决定对任何要接外部推理服务的系统都成立：

1. **「不需要某个能力」必须有一个显式的表达方式。** 这里用 `api_key_env_var: ""` 表达「不要钥匙」，用「从 YAML 里删掉整段」表达「不要这个 provider」。缺键不是表达，是事故。给 agent 设计模型配置时，每个可选能力都该有一个「显式关闭」的写法，否则「没配」与「配错」在代码里长得一模一样。
2. **启动期的硬失败要用在「配错就必然跑不起来」的事上，而不是「某条路会失败」的事上。** 这里为一个可能根本用不到的 provider 缺钥匙就拒绝启动。在模型数量少、配置由运维手写的前提下这是对的；一旦配置变成一百个 provider 的目录，这个策略就必须改成「按需校验 + 启动期只报 WARN」。
3. **缓存键必须覆盖所有会改变行为的构造参数。** LLM 的键漏了 `parameters`，reranker 的键含了 `top_k`——同一份代码里两种判据。判断标准很简单：**这个参数改了，两个实例的行为会不会不同？** 会不同就必须进键。
4. **展示用的名字不能承担行为开关。** `check_embedding_ctx_length=(provider_name == "openai")` 让一个纯标签决定了 token 化路径。这类耦合在配置被人改名的那一刻静默失效，而且失效方向不可预测。要开关就给它一个独立的布尔字段。
5. **FIFO 与 LRU 的差别只在「哪个键被淘汰」上，而这恰好是缓存唯一的可观察行为。** 写缓存时先问「我要的是最近最少用还是最早不用」，别默认 `Cache` 就是 LRU——这个词在 `cachetools` 里是两个类。
