---
project: cognita_main
feature: topic03
title: 模型实例的键设计与参数隔离
page_type: feature
schema_version: 2
refs:
  - path: backend/modules/model_gateway/model_gateway.py
    symbols: [ModelGateway, MAX_CACHE_SIZE, get_llm_from_model_config, get_reranker_from_model_config, get_embedder_from_model_config, get_audio_model_from_model_config]
  - path: backend/types.py
    symbols: [ModelConfig]
  - path: backend/modules/model_gateway/reranker_svc.py
    symbols: [InfinityRerankerSvc, compress_documents]
  - path: backend/modules/query_controllers/base.py
    symbols: [_get_llm, _get_contextual_compression_retriever]
  - path: backend/modules/parsers/multi_modal_parser.py
    symbols: [MultiModalParser]
---

# 模型实例的键设计与参数隔离

## 先讲个场景

你在前端把同一个 LLM 的温度从 0.1 调到 0.9，想让回答更发散。重启服务后发了几次，语气还是稳稳的，像刚才那次一模一样。你去查请求日志，`temperature` 确实是 0.9。问题不在你没传对——网关拿到 0.9 之后压根没用它第二次。

这是本页最安静的一个坑：`get_llm_from_model_config` 先算缓存键 `(model_config.name, stream)`。这个模型名和这个流式开关的组合，进程里已经建过一个 `ChatOpenAI` 了。方法直接返回那个旧对象，旧对象的 `temperature` 还是第一次构造时的 0.1。**参数传进来了、也校验通过了、就是没到能生效的那一步。**

第二个场景方向相反。你在配置里把同一个 reranker 的 `top_k` 从 3 改成 10，重启，再跑一次检索。这回候选文档确实多了一大截。差别不在玄学——reranker 的键是 `(model_name, top_k)`，参数进了键，所以它老老实实建了一个新的 `InfinityRerankerSvc`；而 LLM 那边，温度没进键，旧实例原地不动。**两类模型平均三行代码的缓存逻辑，一个隔离、一个串味，判据不在「参不参数」，而在「参数是不是实例字段」。**

第三个场景是流式开关。`stream` 从 `False` 改成 `True`，前端拿到的是逐块回来的事件流，后台缓存里这时躺着两个同名模型的 `ChatOpenAI`。这回隔离是对的：流式与非流式是两个构造形态不同的客户端，必须分开建。看懂这三件事，你就看懂了本页要评判的那套键设计——它不是四种键随便拼的，而是每种键都得对得上「哪些参数会改变已建实例的行为」这道题，答错的只有一道，但答错的那道偏偏是最常用的 LLM。

## 一句话职责

`ModelGateway` 的四个取实例方法各用一种缓存键把「同名模型的不同请求」分到不同实例：embedder 与 audio 用模型名字符串当键，LLM 用 `(模型名, stream)` 二元组、reranker 用 `(模型名, top_k)` 二元组；**唯一真正隔离了运行期参数的是 reranker 的 `top_k` 与 LLM 的 `stream`，LLM 的 `temperature`、`max_tokens` 并不在键里，改了也命中旧实例**。

## 机制是什么

### 它解决什么

**第一，把「每次请求一个新客户端」压成「进程内每种键建一次」。** `ChatOpenAI`、`OpenAIEmbeddings` 构造时都要建 httpx 连接池、装配认证头。问答链上一次请求同时要 embedder 和 LLM，检索侧还要 reranker。没有缓存的话构造开销乘以请求数，全部付在用户延迟上。键就是「什么算同一个实例」的定义。

**第二，把「行为不同的两个构造形态」在键上分开。** 这是键设计的正面义务：只要某个参数被存进实例字段、或决定了构造出的对象行为，它一旦发生变化，旧实例就是错的答案，必须在键里体现出来。`streaming` 改变 `ChatOpenAI` 的响应形态，`top_k` 改变 `InfinityRerankerSvc` 截断候选的方法，两者都满足「值变行为变」，所以都在键里。

**第三，把「不该分开的请求」合在一起。** 反过来，如果两个请求构造出的实例行为完全一样——比如同一个 embedder 被建集合和建向量存储各用一次——分开建就是浪费连接池。键相同则共用一个对象，顺带保证这两个调用方看到的是同一个嵌入行为，不会因为各自构造参数略有出入而悄悄不一致。

### 它不解决什么

- **不隔离 LLM 的生成参数。** `temperature` 与 `max_tokens` 是构造参数、在实例建好后改不了，但它们不在键里。同名同 `stream` 的第二次调用带着不同的参数回来，直接命中第一次的实例。想换温度只能重启进程，或者换一个模型名。
- **不隔离 provider 级配置。** `base_url`、`api_key`、`default_headers` 都从注册表里的 provider 配置读，键里没有它们。进程运行期间改 YAML 或换环境变量，缓存命中的实例纹丝不动。
- **不感知淘汰。** 四个缓存都是 `cachetools.Cache` 基类，上限 50 条、先进先出，命中的实例哪怕刚刚用过也会被后来者挤掉。键设计决定「谁和谁算同一个」，淘汰决定「这个键还剩不剩活人」，两件事分开看。

### 上下游是谁

- **上游**：调用方传进来的 `ModelConfig`（含 `name`、`type`、`parameters`）以及方法签名上的 `stream`、`top_k`。注册路径造出来的 `ModelConfig` 只填了 `name` 与 `type`，`parameters` 是空字典；请求 DTO 里那份 `model_configuration` 才可能带 `parameters`。
- **下游**：`query_controllers/base.py` 的 `_get_llm` 把请求里的 `model_configuration` 与 `request.stream` 转交给 `get_llm_from_model_config`；上下文压缩检索器在装配时用 `retriever_config.top_k` 调 `get_reranker_from_model_config`；`MultiModalParser` 在构造时用自己那份 `model_configuration` 取一个视觉 LLM（不传 `stream`，恒为 `False`）。
- **邻居**：`InfinityRerankerSvc` 把 `top_k` 存成 pydantic 字段并在 `compress_documents` 里用它截断——这是它必须进键的全部理由；`ChatOpenAI` 的 `temperature`、`max_tokens`、`streaming` 也都是构造参数，区别只在前两个没有进 LLM 的键。

## 数据结构长什么样

### 四种键并排看

| 缓存 | 键的形状 | 方法签名里有的参数 | 键里实际包含 | 漏掉的参数 |
|---|---|---|---|---|
| `_embedder_cache` | `model_name: str` | 只有 `model_name` | 名字 | 无可调参数，`check_embedding_ctx_length` 由 provider 标签定 |
| `_llm_cache` | `(model_config.name, stream)` | `model_config`、`stream=False` | 名字 + 流式开关 | `parameters` 里的 `temperature`、`max_tokens` |
| `_reranker_cache` | `(model_name, top_k)` | `model_name`、`top_k=3` | 名字 + 截断数 | 无 |
| `_audio_cache` | `model_name: str` | 只有 `model_name` | 名字 | 无，表单在服务类里定死 |

一句话概括这张表：**键里的是「会影响已建实例行为、又能从方法签名里拿到」的参数，键外的是「进了实例但没进键」的参数。** 流式开关和 `top_k` 恰好两个都在键里、行为也确实在实例上；温度卡在中间——它进了实例、改不了、却没进键。

### LLM 键的两个分量各管什么

`cache_key = (model_config.name, stream)`。第一个分量是吊牌上印的字：`provider/model_id` 全名，它唯一决定了去哪家供应商、用哪个模型、那家供应商的 `base_url` 是什么。第二个分量 `stream` 是方法签名的第二个参数，默认 `False`，控制器从请求体里把 `request.stream` 原样传进来。

这个二元组有两个直接后果。第一，**同名同流式必命中**：键的两个分量相同，后面的 `parameters` 再怎么变都绕不过 `if cache_key not in self._llm_cache` 这道判断。第二，流式与非流式天然是两个实例：键不同，就再构造一个，只差 `streaming=` 这一个构造参数，模型名、温度上限、`base_url` 全相同。所以「流式版和普通版回答内容不一致」不可能是键导致的——它们是构造参数相同、生成方式不同的两个对象，内容差异只应来自服务端流式路径本身。

<figure class="wiki-viz" data-viz="cognita-cache-keys" data-kind="struct-layout" data-title="LLM 与 reranker 的缓存键字段：LLM 用 (模型名, stream)、reranker 用 (模型名, top_k)，温度不在键里"></figure>

### `parameters` 字段的形状与来路

`ModelConfig` 是个只有三字段的 DTO：`name`（必填字符串）、`type`（可空枚举，带一条作者自己写下的 TODO，说它本不该是可空的）、`parameters`（可选字典，默认空字典工厂）。注意它和隔壁的 `EmbedderConfig`、`ParserConfig` 不一样——那两个类各有一个 `model_validator`，在校验前把显式传的 `None` 弹掉，好让默认值接管；`ModelConfig` 没有这个校验器，所以 `parameters=None` 在它身上是合法的，网关取的时候用 `model_config.parameters or {}` 兜了一层。

`parameters` 在网关里只有 LLM 这一条路在读：`temperature` 缺省 0.1、`max_tokens` 缺省 1024。embedder、reranker、audio 三条路完全不看这个字段——reranker 的 `top_k` 走方法签名，embedder 的开关走 provider 名字符串，audio 的六键表单在服务类里。**「`parameters` 是个通用参数袋」这个直觉只在 LLM 上成立，换到另外三类模型它就是个没人读的字段。**

还有一个来源细节：注册路径 `ModelConfig(name=model_name, type=model_type)` 造出来的对象 `parameters` 恒为空字典。真正可能带参数的，是请求侧那份 `model_configuration`——前端或调用程序在建问答请求时塞进来的那份。于是出现了本页最怪的一个局面：**参数唯一的来源是请求，而请求恰好是会被缓存挡在门外的那一路。** 第一次请求的参数决定实例终身，之后的参数无论对错都只影响日志。

### reranker 键里的 `top_k` 与实例字段的对应

`InfinityRerankerSvc` 是个 pydantic 模型，四个声明字段：`model`、`top_k`、`base_url`、`api_key`（可空，默认 `None`）。`top_k` 被存成实例字段，`compress_documents` 排序后用 `[: self.top_k]` 截断返回列表。两个不同的 `top_k` 若共用一个实例，截断长度会被两个调用方互相覆盖——先建的那个说了算。所以 `cache_key = (model_name, top_k)` 不是风格选择，是被实例字段逼出来的正确键。

对比之下 LLM 的 `temperature` 也是实例字段、建好后改不了，按同样的逻辑它也该进键。代码没这么写。**同一份文件里，reranker 按「实例字段进键」的规则做对了，LLM 按「只把签名参数进键」的规则做错了**——矛盾的根源不在疏忽某一行，而在两处方法签名长得不一样：一处把可调参数放在签名里（`top_k`），一处把它藏在 `ModelConfig.parameters` 这个字典里（`temperature`）。签名里的参数天然会被人想到放进键，字典里的参数不会。

## 怎么实现的

### 第一步：LLM 先算键，再决定走哪条路

```python
cache_key = (model_config.name, stream)
if cache_key not in self._llm_cache:
    ...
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
return self._llm_cache[cache_key]
```

顺序值得逐字读：键在最前面算出来，`parameters` 在 miss 分支里才被读。也就是说**命中路径连 `parameters` 的字典都不会碰**。第二次调用哪怕把 `parameters` 换成另一个对象、把温度从 0.1 改成 0.9，只要名字和 `stream` 不变，`cache_key in self._llm_cache` 为真，直接 `return` 第一次造的那个 `ChatOpenAI`。`parameters.get("temperature", 0.1)` 这行只有在全进程第一次取这个模型时（或被淘汰后第一次）才有机会执行。

这里还有一个容易被忽略的分工：`streaming=stream` 直接用方法签名的 `stream`，不从 `parameters` 里读。流式是「结果怎么送回来」而不是「生成什么」，所以它该进键、也确实进了键。温度和 max_tokens 是生成参数，同样该进键，却没进。**键漏的不是某个不起眼的小参数，而是 LLM 这一类模型最主要的那两个可调项。**

### 第二步：reranker 把 `top_k` 放在签名里，于是它进了键

```python
def get_reranker_from_model_config(self, model_name: str, top_k: int = 3):
    cache_key = (model_name, top_k)
    ...
    self._reranker_cache[cache_key] = InfinityRerankerSvc(
        model=model_id,
        api_key=api_key,
        base_url=provider_config.base_url,
        top_k=top_k,
    )
    return self._reranker_cache[cache_key]
```

`top_k` 有自己的方法签名参数、自己的默认值 3、自己的构造传参。它走的是一条完整的「签名参数 → 键 → 实例字段」链路，每一步都在代码里明着写。调用方 `query_controllers/base.py` 在装配上下文压缩检索器时，把 `retriever_config.top_k` 显式传进来。换句话说，reranker 的参数隔离不是靠网关聪明，而是靠调用方把参数放在了签名里——参数一旦以签名的形式存在，人写键的时候很难漏掉它。

这解释了为什么两类模型的表现完全相反：**决定参数是否进键的不是「参数重不重要」，而是「参数在接口上长什么样」**。签名参数进键、字典参数不进键，这是本页这套代码最真实的一条规则。

### 第三步：embedder 与 audio 是「没有可调项」的键

```python
self._embedder_cache[model_name] = OpenAIEmbeddings(
    openai_api_key=api_key,
    model=model_id,
    openai_api_base=provider_config.base_url,
    check_embedding_ctx_length=(provider_config.provider_name == "openai"),
)
```

embedder 的键只有一个名字字符串。它的构造参数四项里，三项由 provider 配置唯一决定（钥匙、模型名切分、地址），第四项 `check_embedding_ctx_length` 由 provider 名字符串等于 `"openai"` 决定。名字定了，这四项就全定了，没有第二个自由度可言，所以单字符串键足够。

audio 同理：键是名字字符串，构造参数是钥匙、地址、模型名三样，切出来的模型名由名字唯一决定；服务类内部那张表单（`temperature` 0.1、`response_format` 写死 `"json"`、`language` 写死 `"en"`、`stream` 写死字符串 `"true"`）没有任何外部可调入口。三类对象的共同点是：**构造参数要么由名字唯一决定，要么由 provider 配置唯一决定，没有一个是从调用方手里传进来的运行期变量。** 没有自由度，就没有隔离问题。

### 第四步：命中路径只碰一次字典，参数在门外

四个方法共用同一个骨架：先算键（或直接用名字）、查缓存、miss 才查注册表、取钥匙、切模型名、构造、写回、再读出来返回。命中时只有两行有效代码：`in` 判断为真，跳过整个分支，`return cache[key]`。

这条骨架的推论是本页的核心：**命中路径不读注册表、不读环境变量、不读 `parameters`**。它只认键。所以「改温度没生效」「运行中换 API key 没反应」「改了 YAML 的 `base_url` 没变化」——这三件事在代码里是同一回事：键没变，旧对象原样返回，参数根本没有进函数体的机会。想让新参数生效，要么换键（改流式开关、改 `top_k`），要么等对象被淘汰，要么重启进程。

### 第五步：淘汰按插入顺序，不认谁刚用过

四个缓存都是 `Cache(maxsize=50)`，`MAX_CACHE_SIZE` 硬编码 50。`cachetools.Cache` 基类的 `__getitem__` 只是查内部字典，不重排顺序；`popitem` 取内部字典的第一个键，也就是最早插进来的那一个。所以容量满时被挤掉的是资格最老的键，与它刚才还热不热无关。这和上一页讲的 FIFO 结论一致，这里只补一句与键的关系：**被淘汰的键下次再来会走一次完整 miss——参数这时才重新有机会生效。** 也就是说，温度改了之后不立即生效、过一阵又突然生效了（如果恰好被挤掉），不是什么玄学，是 FIFO 给了一次重新构造的机会。

还有一个倍增关系：LLM 一个模型名在 `stream` 两种取值下各占一条，所以 50 的条目数在流式与非流式混用时只够 25 个模型名。reranker 一个模型名在不同 `top_k` 下各占一条，同理。键的分得越细，有效容量越小——这是隔离的代价，隔离越正确，容量吃得越多。

### 第六步：没有锁，重复构造靠运气收场

四个取实例方法没有任何同步原语。两个线程同时取同一个键，都看到 miss，都走一遍构造，各建一个客户端，先后写回缓存，最后都读回「最后写入的那个」。返回值一致，代价是白建一个对象。FastAPI 把同步端点丢进线程池，所以问答与建集合同时发生时这个窗口是真实的。不过这段代码能跑，靠的是 GIL 把字典操作保护得足够细，外加「重复构造一个客户端不算错」这个宽容前提。**键设计在这里是帮手而不是帮倒忙：因为大家算的是同一个键，最后读回的是同一个对象，不会出现两边各拿一个实例长期并存的局面。**

## 一次操作里数据怎么变

走两次真实请求。第一次是问答请求带 `temperature=0.1`、`stream=False`；第二次同一个模型带 `temperature=0.9`、`stream=True`。中间不重启、不改配置。

| 步 | 发生了什么 | `_llm_cache` 的形状 | 命中的是谁 |
|---|---|---|---|
| 0 | 进程启动，缓存为空 | `currsize=0` | — |
| 1 | 第一次问答：`cache_key=("local-ollama/qwen2:1.5b", False)`，miss | 不变 | — |
| 2 | 查注册表、取钥匙 `"EMPTY"`、切出 `model_id`、读 `parameters` 得温度 0.1 | 不变 | — |
| 3 | 构造 `ChatOpenAI(temperature=0.1, max_tokens=1024, streaming=False)` 并写入 | `currsize=1` | 新实例 |
| 4 | 返回缓存里读出的那个对象 | 不变 | 第 3 步的实例 |
| 5 | 第二次问答改温度 0.9、`stream` 仍为 `False`：键不变，命中 | 不变 | **第 3 步的实例，温度还是 0.1** |
| 6 | 第三次请求 `stream=True`：键的第二分量变了，miss | `currsize=2` | — |
| 7 | 重新构造，`temperature` 这次读到 0.9（若请求带了），`streaming=True` | `currsize=2` | 新实例 |
| 8 | 后续 `stream=True` 的请求全部命中第 7 步的实例 | 不变 | 第 7 步的实例 |

第 5 步是全表要记住的一行：温度改了、键没变、旧实例原样回来。注意第 7 步的温度「碰巧」生效了——不是因为流式开关和温度绑定，而是因为换 `stream` 顺带逼出了一次重新构造，`parameters` 这才被第二次读到。**如果你在生产里观察到「改流式开关后温度像是生效了」，那是重新构造的副作用，不是参数隔离起作用了。**

<figure class="wiki-viz" data-viz="cognita-stream-key" data-kind="state-diff" data-title="stream 从 False 改为 True 前后：只有缓存键的第二分量变了，模型名与 base_url 不变"></figure>

### reranker 的同名对照

把同一套流程搬到 reranker 上，结果立刻不同。`top_k=3` 第一次取，建实例并写入 `(模型名, 3)`；`top_k=10` 第二次取，键不同，miss，建第二个实例。两个实例的 `model`、`base_url`、`api_key` 全同，只有 `top_k` 字段不同。`compress_documents` 在各自实例上用各自的 `top_k` 截断，所以两个调用方各拿各的长度，互不覆盖。**这才是参数隔离该有的样子——它在同一个文件里以正确版本存在过，只是没被抄到 LLM 那条路上。**

### 容量逼近上限时：隔离的账单

`MAX_CACHE_SIZE=50` 是每个缓存各自的上限。LLM 键带 `stream`，所以一个模型两种流式形态占两条；reranker 键带 `top_k`，一个模型三种截断数占三条。键分得越细，50 条能装的模型名越少。一旦装满，FIFO 把最早插入的键弹出，下次再取它就是一次 miss——构造开销重新付一遍，参数也在这时被重新读一遍。

<figure class="wiki-viz" data-viz="cognita-cache-evict" data-kind="curve-plot" data-title="缓存上限与重复取实例的创建开销：实例数逼近 50 时旧条目被 FIFO 淘汰、创建次数回升"></figure>

这张图要表达的不是「50 这个数字好不好」，而是隔离与容量之间的汇率：**每多一个进键的参数维度，50 条的有效覆盖就缩一圈。** LLM 现在的键有两个分量，意味着 25 个模型名是它的实际上限在混用流式时；如果哪天把 `temperature` 也进了键，实际就变成「温度取值个数 × 2」条一个模型名，50 条连十个模型都装不满。这大概也是当初没把温度放进键的隐含理由——不是忘了，是装不下，或者说，作者没算这笔账。

## 关键取舍

### 取舍一：只把签名参数进键，字典参数留在门外

代价是**LLM 的 `temperature`、`max_tokens` 改了不生效**。这是用户可感知的、且没有任何报错的一类失效——请求 200、日志里参数是对的、答案却用旧温度。

补救办法在代码层面很简单：把 `temperature`、`max_tokens` 读出来拼进键，或者干脆把 `frozenset(parameters.items())` 作为键的一部分。代价是键的分裂速度：同一模型名因为温度不同变成多个实例，50 条上限迅速吃紧，而且每个新实例是一套新的 httpx 连接池。作者选了「键少、容量够、参数不隔离」这一侧。**在一个四类模型的参数可调性差异极大的系统里，这个选择对 embedder、audio、reranker 都是对的，唯独对 LLM 错了**——因为只有 LLM 的参数藏在字典里。

### 取舍二：流式开关进键，哪怕它看起来像个小布尔

代价是同一个模型常驻两个实例，连接池翻倍、有效容量减半。放弃它的替代方案是「流式只是调用时的一个选项，实例内部切换」——但 `ChatOpenAI` 的 `streaming` 是构造参数，建好后改不了。LangChain 的客户端没有「这次流式、下次不流式」的运行期开关。所以哪怕代价真实，这个键也是被构造形态逼出来的。**判断一个参数该不该进键不能看它大不大，要看它改了之后已建实例的行为变不变。** 布尔的 `stream` 一字之差，行为完全不同；温度从 0.1 到 0.9 也完全不同。两件事的地位其实一样，代码却只认了前一件。

### 取舍三：reranker 用签名传 `top_k`，LLM 用字典传参数

代价是**同一份代码里出现两种参数传递风格，导致两种隔离结果**。把 `top_k` 放进签名是接口设计的选择：它让参数在类型上可见、在默认值上有地方写、在键里天然出现。把 `temperature` 放进 `parameters` 字典是 DTO 顺手的选择：存什么都行，读的时候才知道有没有。两种选择单独看都说得通，合在一起就是本页的全部矛盾。

换成统一风格会怎样？若 LLM 也把 `temperature`、`max_tokens` 提为签名参数（带默认值 0.1 与 1024），键里加这两个分量，隔离立刻正确，代价是接口变宽、调用方要显式传、容量要重新算。若 reranker 也把 `top_k` 塞进字典，隔离立刻消失，四个缓存的键规则反而统一了——统一在「不隔离」上。**统一风格不是目的，统一到正确的一侧才是。** 这份代码统一在了手边最方便的那一侧。

## 边界与常见误解

**误解一：以为改 `temperature` 会得到新实例。** 与字面相反：`get_llm_from_model_config` 的键是 `(model_config.name, stream)`，`temperature` 与 `max_tokens` 只在 miss 分支里被 `parameters.get(...)` 读一次。第二次调用同名同 `stream`、参数再不同，都命中第一次造的 `ChatOpenAI`，温度恒为第一次的值。想换温度，要么重启进程，要么等这个键被 FIFO 淘汰，要么换一个模型名——或者顺手改 `stream` 触发一次重新构造，但那附带改变了流式形态，不是干净办法。

**误解二：以为 `stream` 只是「这次怎么送回来」，不影响实例。** `streaming` 是 `ChatOpenAI` 的构造参数，建好后改不了，所以 `stream` 必须进键。流式与非流式各是一个实例，这件事代码做对了。误解的反面也成立：`max_tokens` 同样是构造参数、改不了，却没进键——**同一个标准，两个待遇，区别只在参数在签名里还是在字典里。**

**误解三：以为 `parameters` 是四类模型通用的参数入口。** 只有 LLM 读它。embedder 的开关由 provider 名字符串决定，reranker 的 `top_k` 走方法签名，audio 的表单在服务类里硬编码。往 embedder 的 `parameters` 里塞东西，网关看都不看。

**误解四：以为同名同参数必定是同一个实例，永远成立。** 50 条上限到顶后，FIFO 弹出最早插入的键。下次再取同一个键，就是 miss，重新构造，参数这时才被重新读。所以「改温度过一会儿突然生效了」完全可能发生——不是命中了新参数，而是旧实例被挤掉了。

**误解五：以为 `top_k` 改了要重启才生效。** reranker 的 `top_k` 进键，改了立刻是新键、新实例。它是四个取实例方法里唯一做到参数隔离的运行期参数。不生效的那类参数只有藏在 `parameters` 字典里的 LLM 参数。

**误解六：以为注册出来的 `ModelConfig` 自带请求侧的参数。** 注册路径只填 `name` 与 `type`，`parameters` 是空字典。带参数的 `ModelConfig` 只来自请求 DTO。搞反这一点，就会对着注册表找「为什么我的温度没传过去」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `backend/modules/model_gateway/model_gateway.py` | `get_llm_from_model_config` | 本页主角：`(模型名, stream)` 键；`parameters` 只在 miss 时读；温度与 `max_tokens` 不进键 |
| `backend/modules/model_gateway/model_gateway.py` | `get_reranker_from_model_config` | 对照组：`(模型名, top_k)` 键，签名参数正确进键 |
| `backend/modules/model_gateway/model_gateway.py` | `get_embedder_from_model_config` | 单字符串键；`check_embedding_ctx_length` 由 provider 标签决定 |
| `backend/modules/model_gateway/model_gateway.py` | `get_audio_model_from_model_config` | 单字符串键；无运行期可调参数的严格形状 |
| `backend/modules/model_gateway/model_gateway.py` | `MAX_CACHE_SIZE` | 四个缓存共用的 50 条上限；键分得越细有效容量越小 |
| `backend/types.py` | `ModelConfig` | 只有 `name`、`type`、`parameters` 三字段；无 `None` 弹跳校验器，靠 `or {}` 兜底 |
| `backend/modules/model_gateway/reranker_svc.py` | `InfinityRerankerSvc` | `top_k` 是实例字段，被 `compress_documents` 用作截断长度——必须进键的全部理由 |
| `backend/modules/model_gateway/reranker_svc.py` | `compress_documents` | 按相关性降序排序后 `[: self.top_k]` 截断；重排由实例的 `top_k` 决定 |
| `backend/modules/query_controllers/base.py` | `_get_llm` | 把请求侧的 `model_configuration` 与 `stream` 转交给网关；参数在这里进门 |
| `backend/modules/query_controllers/base.py` | `_get_contextual_compression_retriever` | 把 `retriever_config.top_k` 显式传进签名——reranker 隔离的上游 |
| `backend/modules/parsers/multi_modal_parser.py` | `MultiModalParser` | 用恒为默认 `stream=False` 的那条路取视觉 LLM；其 `parameters` 同样只影响第一次构造 |

## 参考

- [cachetools 文档](https://cachetools.readthedocs.io/en/latest/)：`Cache` 基类的字典语义与 FIFO 淘汰——本页容量账的判据来源，命中不重排、满了弹最早插入者。
- [LangChain ChatOpenAI 集成](https://python.langchain.com/docs/integrations/chat/openai/)：`temperature`、`max_tokens`、`streaming` 都是构造参数，实例建好后不可改——这决定了它们该不该进键的判据。
- [Python functools.lru_cache 文档](https://docs.python.org/3/library/functools.html#functools.lru_cache)：标准库的线程安全缓存做法与本页手写缓存的差别，可对照读其键必须为全部参数的约束。

## 与主核 / AI 的关系

主核没有「模型客户端缓存」这个概念——它自己就是被调用的一方。但键设计这道题对任何要缓存「带参数的构造物」的系统都成立：

1. **键必须覆盖所有会改变行为的构造参数。** 判断标准只有一句话：这个参数改了，已建实例的行为会不会不同？会就必须进键——不管它大小、值不值钱、在签名里还是在字典里。本页的错误 exactly 在这里：布尔的 `stream` 进了键，数值型的 `temperature` 没进。
2. **参数的传递风格决定隔离的成败，要统一到签名侧。** 藏在字典里的参数在写键时最容易被忘掉；提为签名参数（哪怕只是内部接口）会让它自然出现在键的候选名单里。给 agent 设计工具参数通道时同理：关键的、影响行为的参数给一个显式的字段和默认值，别埋进一个什么都能装的字典。
3. **隔离的代价是容量，要提前算汇率。** 每进键一个维度，缓存的有效覆盖就缩一圈。50 条上限下，先算「最坏情况下一个逻辑对象要占几条」，再决定键的粒度——粒度太粗是串味，太细是装不下，两头都难受。
4. **命中路径不碰参数这件事要写进注释或测试里钉住。** 这份代码的温度失效没有任何日志、没有任何报错，纯粹靠「第二次调用没进构造分支」。没有一条测试钉住它，它就会一直以「用户以为没生效」的形态待在生产里。凡是「静默不生效」的行为，都该有一条断言把它变成显式契约。
