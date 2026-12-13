---
project: hipporag_main
feature: l-l-m-s-q-lite
title: LLM 后端路由与 SQLite 响应缓存
page_type: feature
schema_version: 2
refs:
  - path: src/hipporag/llm/__init__.py
    symbols: [_get_llm_class]
  - path: src/hipporag/llm/base.py
    symbols: [BaseLLM, LLMConfig, normalize_generation_token_params]
  - path: src/hipporag/llm/openai_gpt.py
    symbols: [CacheOpenAI, cache_response, _validate_azure_request_model]
  - path: src/hipporag/llm/gateway_llm.py
    symbols: [OpenAICompatibleGatewayLLM]
  - path: src/hipporag/llm/gateways.py
    symbols: [GATEWAYS, GatewaySpec, find_gateway, find_gateway_by_base_url, chat_max_tokens_key]
  - path: src/hipporag/information_extraction/openie_openai.py
    symbols: [OpenIE]
---

# LLM 后端路由与 SQLite 响应缓存

## 先讲个场景

你第一次跑在线 OpenIE：五百篇文档，每篇先跑一趟命名实体抽取、再跑一趟三元组抽取，线程池开到八个，账单像流水一样涨。跑到第三百多篇时中途断了——网络抖动，或者你手动停了进程。第二天你不想重新花一遍已经花过的钱，于是把同一份语料、同一份配置重新喂进去。这一回，进度条上出现了奇怪的一幕：已处理过的那三百多篇几乎瞬间刷完，`num_cache_hit` 在涨，`billable_prompt_tokens` 停在 0 附近不动，只有断口之后的新篇目才在真正烧 token。

你把 `temperature` 从默认的 0 改成 0.7，想看看抽取结果会不会变——结果是全部未命中，又从头烧一遍。你把请求换到一个自建的兼容端点（`llm_base_url` 指向你的网关，`llm_name` 还是原来的模型名）——又全部未命中，哪怕上游模型其实是同一个。你把 `llm_name` 改成 `orcarouter/<某模型>` 的前缀写法——这次连端点地址都不用你填，系统自己找了网关地址，还把前缀从发出去的请求里剥掉了。

这几件事背后是同一套机制：**先按 `llm_name` 的前缀选一个后端实现，再让那个实现决定请求里带什么参数；然后在 `infer` 外面包一层装饰器，把「这次请求到底是什么」哈希成一个键，去本地的 SQLite 里查——查到就免费用，查不到才真去调远端并把结果存下来。** 这一页讲的就是这一整条链：前缀瀑布怎么分发、五种实现各自怎么构造、`cache_response` 装饰器怎么组装键、怎么加锁、怎么决定命中与未命中、以及上层怎么把一次命中翻译成「逻辑 token 照记、计费 token 归零」。

## 一句话职责

`_get_llm_class(config)` 是唯一的路由入口：它按 `llm_name` 的前缀顺序把请求分给五种 `BaseLLM` 实现之一（命名网关、Bedrock Mantle、Bedrock、Transformers，最后是默认的 `CacheOpenAI`），其中三种实现在 `infer` 上挂了同一个 `cache_response` 装饰器——装饰器把生成参数、消息全文、实现类、端点与 Azure 设置拼成 `key_data` 做 SHA256，去 `save_dir/llm_cache/` 下对应的 SQLite 文件里查行，命中时原样返回存档的文本与元数据并把第三个返回值 `cache_hit` 置为 `True`，未命中时在同一把 key 锁内调用远端并回写，`cache_hit` 置为 `False`；调用方传 `store=True` 时则绕过缓存直通远端。

## 机制是什么

### 它解决什么

**第一个问题：同一段抽取 prompt 要能在五种完全不同的后端上跑。** OpenIE 的两个阶段（先抽实体、再抽三元组）只认 `llm_model.infer(messages=..., **kwargs)` 这一个调用面，返回 `(message, metadata, cache_hit)`。它不知道背后是官方 OpenAI、Azure 资源、某个命名网关、AWS Bedrock，还是本地 Transformers 权重。把「换后端」收敛成「换一个实现了同一签名的对象」，上层就不需要对每种供应商写一遍适配。

**第二个问题：重试和重跑不能重复计费。** 在线抽取是按量付费的长任务，一次中断重跑、一次参数微调回滚、一次同语料增量补抽，都会产生大量与上次字节级相同的请求。本地 SQLite 缓存把「相同请求」定义成一个可计算的键，让第二次调用零成本。这也是为什么进度条要同时报逻辑 token 与计费 token 两套数：逻辑数回答「问了多少」，计费数回答「花了多少」，缓存命中正是把两者分开的那个开关。

**第三个问题：不同端的参数名与必填项各不相同。** 有的端点只认 `max_tokens`，有的只认 `max_completion_tokens`，有的认 `max_output_tokens`；Azure 还要求模型名与部署名严格一致、不许 `extra_body` 里再塞一个 `model`。这类差异不能靠上层传参解决——上层只传一个统一的 `max_new_tokens`，归一化的活留给每一层去做。再加上命名网关只需要模型名带个前缀就能自动补齐端点与密钥环境变量，普通用户的心智负担被压到只剩填一个 `llm_name`。

### 它不解决什么

**不做语义级去重，只做字节级（经归一后）的精确匹配。** 键是整表结构哈希：消息顺序、提示模板里的一个空白、生成参数的任何一位变化都会让键完全不同，然后整行缓存失效。它不会说「这两条 prompt 差不多，复用旧答案吧」。这对抽取场景是对的——prompt 差一个字，结果就可能不同，宁可多花一次钱，也不能把旧答案张冠李戴。

**不跨实现类、跨端点共享缓存。** 实现类的完整限定名和端点明文都进键，所以同一个模型经官方端点问过一次、再经自建兼容端点问同样的问题，仍然是一次未命中——这是有意的保守：不同端点背后的模型版本、量化方式、系统提示注入都可能不同，共享缓存等于默认它们等价。

**不缓存失败。** 远端调用抛异常、返回空文本、缺 usage、正文不是字符串时，装饰器不会写库，异常直接往上抛。那意味着错误请求下次还会重发、还会再失败一次；缓存只记成功响应。同样，`generate` 抛错时本地 Transformers 那条自有缓存路径也不会写库。

**不保证缓存文件无限增长的上限。** SQLite 文件只会被 `INSERT OR REPLACE` 往里加行，从不删除、不做容量回收。`llm_cache` 目录是个只进不出的账本：跑得越久，文件越大；`save_dir` 换了，缓存也就跟着换了一份、旧账本留在原地。

### 上下游是谁

- **上游**：只有一份 `BaseConfig`。`HippoRAG` 与 `StandardRAG` 都在构造期调 `_get_llm_class(self.global_config)`（经 `_construct_or_cleanup` 包裹）拿到 LLM 对象；离线模式下 `HippoRAG` 则改走注入的模型或离线 OpenIE 类，不经过这个路由器。
- **中间层**：`llm/__init__.py` 的 `_get_llm_class` 做前缀分发；`gateways.py` 提供命名网关注册表与 token 参数名决策；`openai_utils.py` 提供 Azure 设置解析、base_url 校验与密钥读取（实际调用点在 `CacheOpenAI` 与网关实现里）。
- **下游**：在线 `OpenIE` 的 `ner` 与 `triple_extraction` 两个方法，是 `cache_hit` 最主要的消费者；`HippoRAG._current_openie_provenance` 还借 `find_gateway` 给 OpenIE 状态文件补端点字段，那是身份绑定那一页的事，这里只点到为止。
- **邻居**：`bedrock/` 的 `BedrockLLM` 与 `Transformers/` 的 `TransformersLLM` 不用装饰器，各自内嵌一份 `LLM_Cache`——键构成相近但不相同，这是同形不同源的两个平行实现。

<figure class="wiki-viz" data-viz="hipporag-llm-layers" data-kind="arch-layers" data-title="BaseLLM、CacheOpenAI、gateways 与配置层的依赖"></figure>

## 数据结构长什么样

### BaseLLM 的契约面与 LLMConfig 的动态字典

`BaseLLM` 是个抽象基类，全篇真正有代码的只有三样。一是构造：`global_config` 为 `None` 时用默认 `BaseConfig()`，并把 `llm_name` 从配置里抄到实例属性上（之后子类还会各自抄 `llm_base_url` 等字段）。二是三个推理方法：同步的 `infer`、异步的 `ainfer`、批量的 `batch_infer`——基类实现全部是同一句 `raise NotImplementedError`，消息里带上具体类名，所以子类忘了覆盖哪个方法，报错时能直接看到是哪个类没实现。三是 `close`：基类空实现，文档字符串写明「Provider implementations may override this no-op」——但实际上在线路径里 `CacheOpenAI.close` 与网关实现都真的覆盖了它去关客户端。

比契约面更重要的是它旁边那个 `LLMConfig`。它是个把普通字典包装成「点号访问」的 dataclass：内部 key 是 `_data`，`__getattr__` 先放行 `_ipython_` 与 `_repr_` 两类前缀（避开 Jupyter 与调试器的探测）、再查字典，查不到就打一条 error 日志并抛 `AttributeError`；`__setattr__` 把除 `_data` 本身以外的所有赋值都转发到字典里；`__getitem__`、`__setitem__`、`__delitem__`、`__contains__` 让它同时能当字典用。关键方法就两个：`batch_upsert` 批量灌键，`to_dict`——**注意它直接返回 `_data` 本身而不是拷贝**，谁拿到返回值谁就能改动配置本体，这是这套代码里最容易被忽视的一处别名关系。各实现 `_init_llm_config` 装配的正是这样一个字典：`llm_name`、`llm_base_url`、`generate_params`（嵌套字典，真正的请求参数都在这里）。

### cache 表与缓存文件命名

装饰器路径的落盘形态极其简单，一张表三列：

| 列 | 类型 | 内容 |
|---|---|---|
| `key` | TEXT PRIMARY KEY | `key_data` 的 SHA256 十六进制摘要（64 字符） |
| `message` | TEXT | 远端返回的正文字符串原样 |
| `metadata` | TEXT | 写入时 `json.dumps(metadata)` 的文本，读出时 `json.loads` 还原 |

文件放在 `save_dir/llm_cache/` 下，文件名由 `llm_name` 里把 `/` 换成 `_` 再拼 `_cache.sqlite`：比如 `gpt-4o-mini` 就是 `gpt-4o-mini_cache.sqlite`，网关模型 `orcarouter/<vendor>/<model>` 则拼成全名。**每种后端实现各占一个文件**，因为它们构造时各自算自己的 `cache_file_name`——装饰器共用的是逻辑，文件并不共用。锁文件也贴着缓存文件走：库锁是缓存文件名加 `.lock`，key 锁是缓存文件名再点上哈希前两位再加 `.lock`，文件系统上会看到一排 `.lock` 文件在干活时出现、干完消失。

两个不用装饰器的实现（Bedrock、Transformers）落盘形态同形：也是一张三列表、也叫 `<llm_name 替换后>_cache.sqlite`，但文件由各自内嵌的 `LLM_Cache` 持有，而且旁边还有一把以缓存文件路径为基的库锁。差别在键的构成后面再说。

### key_data 的十一格

一次缓存命中的全部定义都在一个字典 `key_data` 里，它的格子分两类：归一后的生成参数（可变数量）与写死的身份字段。

| 格 | 来源 | 说明 |
|---|---|---|
| 生成参数诸键 | `llm_config.generate_params` 与调用方 `kwargs` 归一合并 | 含 `model`、温度、种子与归一后的上限键（哈希阶段叫 `_max_tokens`） |
| `messages` | `infer` 的第一个位置参数或 `messages=` 关键字 | 整表进键，含每条的 role 与 content |
| `_cache_schema` | 写死 `3` | 键布局版本，改布局必须升号 |
| `_provider_class` | 实现类的模块名加限定名 | 同一端点换实现类即失效 |
| `_endpoint` | `azure_endpoint` 或 `llm_base_url` | 明文进哈希（最终只存摘要），换端点即失效 |
| `_azure_api_version` | 配置字段，普通路径为 `None` | 只影响键的形状 |
| `_azure_chat_deployment` | 配置字段，普通路径为 `None` | 非 Azure 时恒为 `None` |

不在键里的东西同样重要：`max_retries`、超时、`high_throughput` 这些连接层参数不进键，`save_dir` 只决定文件落点不进键，API key 从不进键——同一端点换一把 key 仍会命中同一行。`llm_name` 原文也只有在它进了 `generate_params.model` 之后才间接算数。

<figure class="wiki-viz" data-viz="hipporag-llm-cache-key" data-kind="struct-layout" data-title="cache key_data 里参与哈希的字段"></figure>

## 怎么实现的

### 第一步：_get_llm_class 的前缀瀑布

路由函数的本体只有十二行，顺序就是全部语义：

```python
def _get_llm_class(config: BaseConfig):
    gateway = find_gateway(config.llm_name)
    if gateway is not None:
        return OpenAICompatibleGatewayLLM(config, gateway)
    if config.llm_name.startswith('bedrock-mantle/'):
        return BedrockMantleLLM(config)
    if config.llm_name.startswith('bedrock/'):
        return BedrockLLM(config)
    if config.llm_name.startswith('Transformers/'):
        return TransformersLLM(config)
    return CacheOpenAI.from_experiment_config(config)
```

先泼一盆冷水：**这个函数名带 `class`，但它返回的全部是已构造好的实例，不是类对象。** 网关分支直接把命中的 `GatewaySpec` 一起传进去，省得实现内部再查一遍；默认分支走的是 `CacheOpenAI.from_experiment_config` 类方法，它在里面拼好 `cache_dir`（`save_dir` 下的 `llm_cache`）并把 `max_retry_attempts` 作为 `max_retries` 传入后才 `cls(...)` 构造。前缀也全部是原文直比，没有大小写归一、没有别名表：`bedrock-mantle/` 必须排在 `bedrock/` 前面，否则会先被后者截走——顺序错一位，Mantle 的请求就会打到另一条完全不同的路径上。

文档字符串缺席这件事本身也有信息量：这个文件没有给路由写任何说明，全部契约都压在代码顺序与下游各实现的自校验里。这意味着读它时能读到的就是全部，读不到的只能去每个实现类里找。

### 第二步：网关命中的前缀是怎样被剥掉的

命名网关的注册表在 `gateways.py`，是个冻结的元组，两条而已：

```python
GATEWAYS = (
    GatewaySpec("orcarouter/", "OrcaRouter", "https://api.orcarouter.ai/v1", "ORCAROUTER_API_KEY", supports_max_completion_tokens=True),
    GatewaySpec("atlascloud/", "Atlas Cloud", "https://api.atlascloud.ai/v1", "ATLASCLOUD_API_KEY", supports_max_completion_tokens=False),
)
```

`GatewaySpec` 是个 `frozen=True` 的 dataclass，五个字段依次是前缀、展示名、默认端点、密钥环境变量名、以及「这家文档里输出上限的参数名是新是旧」。文件顶部的注释把克制写得很明白：任何 OpenAI 兼容端点都能走 `llm_base_url` 加 `llm_api_key_env` 的通用路径，命名网关只是快捷方式，新条目只在通用路径表达不了的时候才加；条目按加入顺序排列，注册不等于背书。

`find_gateway` 就是对这个元组做一次 `startswith` 扫描，命中返回、没有就返回 `None`。`OpenAICompatibleGatewayLLM` 拿到的是已选好的 `spec`（它自己没有 `spec` 时也会反手调 `find_gateway(self.llm_name)` 补查，查不到才抛 ValueError），然后做三件生效于请求的事：**把前缀从模型名上剥掉**——发出去的 `model` 是 `llm_name` 去掉 `<prefix>` 剩下的部分，这就是「快捷方式与显式填端点发同一请求」的实现点；**端点缺省补齐**——`llm_base_url` 取配置值或网关默认地址，再过一遍 `validate_openai_base_url` 的格式校验；**密钥缺省补齐**——环境变量名先取配置里显式填的 `llm_api_key_env`，没有才用登记表里的默认名，读不到值直接 ValueError 点名要哪个变量。

`_init_llm_config` 里网关的生成参数同样先剥前缀再放 `model`，上限键先写成 `max_completion_tokens`——注意这只是装配阶段的暂存名，真正发请求时 `infer` 会再用 `chat_max_tokens_key` 归一到该网关文档支持的名字（Atlas Cloud 登记的是 `False`，所以最终发 `max_tokens`）。

### 第三步：CacheOpenAI 构造时 Azure 与普通端点的分岔

默认实现的构造是最长的一段，分岔点在 `azure_endpoint` 是否为 `None`。为真时走 Azure：调 `resolve_azure_openai_settings` 把「资源端点 + api_version + deployment」解析成一组干净的设置，`request_model_name` 改成解析出的 deployment（没有就回落到 `llm_name`），客户端建成 AzureOpenAI；为假时走普通 OpenAI 兼容路径：`llm_base_url` 先校验成合法的 base URL（禁止带查询参数、禁止填成完整的 operation URL），客户端建成 OpenAI。两条路共用同一份 `DefaultHttpxClient(timeout=5 * 60)`——只要 `high_throughput` 为真就建（默认即真），异常时先把这个 httpx 客户端关掉再上抛。

几个构造期就锁死的细节值得记住。缓存文件名只由 `llm_name` 决定，与端点无关——同一模型换端点仍写同一文件，只是键里多带了端点格，所以文件层面共存、行层面隔离。`max_retries` 的取值取决于怎么构造它：经 `from_experiment_config` 时是配置的 `max_retry_attempts`（默认 5），直接裸构造时走 `kwargs.get("max_retries", 2)` 的默认 2。`_init_llm_config` 装配生成参数时按「配置非空才写入」的规则挑键：`model` 写 `request_model_name`，上限写 `max_completion_tokens`，`seed` 与 `temperature` 只在非 `None` 时写入——这决定了后面哈希时这些键是「缺席」而不是「值为 None」，两者形状不同。

Azure 这条解析支线里还藏着一道部署名校验：每次发请求前，`_validate_azure_request_model` 会检查参数里的 `model` 是否等于构造期解析出的 `request_model_name`，以及 `extra_body` 里是否偷偷塞了 `model` 键，任一不符直接 ValueError。作用是防「配置写 A 部署、请求却偷换 B 模型」的静默错位。

### 第四步：生成参数归一 normalize_generation_token_params

这是五个实现共用的一步，定义在 `BaseLLM` 所在的 `base.py`，服务于「上层统一传一个上限名、各端点只认自己的名字」这件事。别名表写死四个，顺序是 `max_new_tokens`、`max_completion_tokens`、`max_output_tokens`、`max_tokens`：

```python
def normalize_generation_token_params(default_params, call_kwargs, target_key):
    params = dict(default_params)
    call_kwargs = dict(call_kwargs)
    explicit_aliases = [alias for alias in MAX_TOKEN_ALIASES if alias in call_kwargs]
    if len(explicit_aliases) > 1:
        raise ValueError(f"Pass only one max-token parameter, got {explicit_aliases}.")
    default_values = [params.pop(alias) for alias in MAX_TOKEN_ALIASES if alias in params]
    max_tokens = call_kwargs.pop(explicit_aliases[0]) if explicit_aliases else (default_values[0] if default_values else None)
    params.update(call_kwargs)
    if max_tokens is not None:
        params[target_key] = max_tokens
    return params
```

读它的诀窍是盯住「删除」而不是「写入」：先把默认参数里所有别名键全部弹出、按别名表顺序收进一个列表，调用方若显式给了别名就用调用方的值、否则用列表里第一个（即别名表顺序最靠前的那个默认键的值）而不是字典插入顺序的第一个。调用方其余参数用 `update` 覆盖默认项。最后若算出的上限非 `None`，以目标键名写回。四个别名同时出现至多允许一个显式——给了两个就 ValueError 点名，这比「后者覆盖前者」的宽容策略严格得多，目的是让拼写含混在调用期就暴露而不是在服务端以 400 的形式暴露。

目标键名由每个实现自己定：哈希阶段统一写 `_max_tokens`（第五步），真正发请求时由 `chat_max_tokens_key` 决定（第十一步），Bedrock 的自有路径写 `max_tokens`，Transformers 写 `max_new_tokens`。同一个数值在四处会以四个不同的名字出现，归一函数是唯一知道「它们是一回事」的地方。

### 第五步：key_data 的组装顺序与 Azure 模型校验

装饰器的前半段是纯粹的数据装配，一步不许错序：

```python
gen_params = getattr(self, "llm_config", {}).generate_params if hasattr(self, "llm_config") else {}
key_data = normalize_generation_token_params(gen_params, kwargs, "_max_tokens")
_validate_azure_request_model(global_config, request_model_name, key_data)
key_data["messages"] = messages
key_data["_cache_schema"] = 3
key_data["_provider_class"] = f"{self.__class__.__module__}.{self.__class__.__qualname__}"
key_data["_endpoint"] = getattr(global_config, "azure_endpoint", None) or getattr(global_config, "llm_base_url", None)
key_data["_azure_api_version"] = getattr(global_config, "azure_api_version", None)
key_data["_azure_chat_deployment"] = getattr(global_config, "azure_chat_deployment", None)
```

`messages` 的取法是「位置参数优先、其次同名关键字」，两者都没有就 ValueError——这是装饰器能套在任意签名的 `infer` 上的原因：它只认第一个位置参数是消息表。`gen_params` 的读法有个小陷阱：若对象根本没有 `llm_config` 属性，取空字典；若有 `llm_config` 但里面没有 `generate_params`，会走 `LLMConfig.__getattr__` 那条「打 error 日志并抛 AttributeError」的路——报错点在装饰器里，栈里却看不到哪个实现没装配好。

Azure 校验在这里先跑一遍（发请求前在 `infer` 本体里还会再跑一遍）。它只对 `azure_endpoint` 非空的配置生效，查的是归一参数里的 `model` 与构造期解析出的 `request_model_name` 是否相等——注意装饰器此时还没组装 `messages`、模型键的真实值来自 `_init_llm_config` 时写下的那个。这道双检不在主路径省时间，图的是「命中缓存时也要保证不是拿旧部署的答案充当新部署」。

最后两个 Azure 格子在非 Azure 配置下是 `None`，端点格在两者皆空时也可能为 `None`——键的形状允许缺值，哈希对象不要求齐全。

### 第六步：store=True 的逃生门

组装完 `key_data` 之后、算哈希之前，装饰器插入了本函数最短的一段：

```python
if key_data.get("store") is True:
    message, metadata = func(self, *args, **kwargs)
    return message, metadata, False
```

语义是「这次请求明说不要留痕就直通」：不查库、不写库、连哈希都不算，第三元 `False`——与未命中的返回值同形，所以上层无法区分「直通」和「刚请求完」。判据用的是 `is True` 的严格恒等，传 `1`、传字符串 `"true"` 都不算数。谁会用它：Bedrock Mantle 的实现把 `store=False` 写进了默认生成参数，这样它默认走正常缓存、但若上层显式传 `store=True` 仍能覆盖成直通——`False` 是默认值而不是锁。直调用它来做调试或一次性试探时，请注意这个布尔与计费侧的 `num_cache_hit` 无关，它在账本里长得和一次普通未命中一模一样。

### 第七步：双锁查表与命中返回

逃生门之后才是缓存本体：

```python
key_str = json.dumps(key_data, sort_keys=True, default=str)
key_hash = hashlib.sha256(key_str.encode("utf-8")).hexdigest()
database_lock_file = self.cache_file_name + ".lock"
key_lock_file = f"{self.cache_file_name}.{key_hash[:2]}.lock"
with FileLock(key_lock_file):
    with FileLock(database_lock_file):
        with sqlite3.connect(self.cache_file_name) as conn:
            cursor.execute("CREATE TABLE IF NOT EXISTS cache (...)")
            cursor.execute("SELECT message, metadata FROM cache WHERE key = ?", (key_hash,))
            row = cursor.fetchone()
    if row is not None:
        message, metadata_str = row
        return message, json.loads(metadata_str), True
```

锁的形状就是性能设计：key 锁按哈希前两位分片，全部缓存键被切成 256 个桶，不同桶的请求可以并行查表；库锁是全表级，只在读写的瞬间持有。`CREATE TABLE IF NOT EXISTS` 每次查表都执行一遍——建表本身有开销，但省了「文件存在但表不存在」的分支。命中时还原的 `metadata` 是当初写入的 JSON，里面的 token 数是原请求的值，第三元置 `True` 在锁内返回、锁随即释放。

分片这件事有个容易被忽略的后果：两个不同的 key 只有在前两位不同时才能真正并行，碰巧同桶就排队——查表本身是毫秒级，排队的代价主要落在未命中后的远端调用上（下一步）。

### 第八步：未命中时锁内调远端再回写

查不到之后的动作顺序是这段缓存最讲究的地方：

```python
message, metadata = func(self, *args, **kwargs)
with FileLock(database_lock_file):
    with sqlite3.connect(self.cache_file_name) as conn:
        conn.execute("INSERT OR REPLACE INTO cache (key, message, metadata) VALUES (?, ?, ?)",
                     (key_hash, message, json.dumps(metadata)))
return message, metadata, False
```

注意写库时的锁结构：回写只单独拿库锁，而外层的 key 锁从头到尾没有放开——从查表开始到写完为止，同一个 key 的第二个并发请求一直排在 key 锁上。第二个请求被放行后再查表，必然命中第一个请求刚写下的行。这就把「同 key 高并发重复打远端」的经典竞态压成了一次远端调用加一堆本地命中。`INSERT OR REPLACE` 是双保险：即便某种边界下已有行在，也只是覆盖成同样的内容。

代价同样写在结构里：远端慢的时候，同桶的其他 key 也跟着等——分片锁保护的是「同键不重复」，牺牲的是「同桶互不等待」，用查表的时间换远端调用的时间，显然划算；而失败路径没有补偿，远端抛异常时 key 锁随异常释放、库里什么都不留，下次再来还是未命中。

### 第九步：infer 本体的响应校验与 metadata 组装

装饰器只管键与锁，真正的请求与响应校验在被装饰的 `infer` 本体里（网关实现与默认实现是同一套写法的两份拷贝）。发请求前再归一一次——这次的目标键由 `chat_max_tokens_key` 决定（第十一步），并再跑一遍 `_validate_azure_request_model` 与调试日志，日志里打出的就是即将真正发出去的完整 `params`。响应回来之后有四道硬校验，任何一道不通过都会抛错且不写缓存：一是 choices 必须恰好一条，多于或少于都 ValueError；二是正文必须是非空字符串，被拒时把 refusal 信息拼进报错；三是 usage 不能缺失——缺了直接 ValueError，明说「无法安全记账」；四是 metadata 的组装：prompt、completion、total 三个 token 数（total 缺失时退化为前两者之和）、finish_reason，再按需带上 response_id、model、request_id 与 cached、reasoning 两类明细 token（仅当上游有提供时才写入）。这份 metadata 就是最终落进 SQLite 的那份 JSON，也是上层计数的唯一数据源。

网关实现的 `infer` 与默认实现几乎逐行同形，差别在类名前缀的报错文案与 token 键的来源：它把自己登记的 `spec` 直接交给 `chat_max_tokens_key`，而走网关前缀时哪怕 `llm_base_url` 被显式改成另一个地址，token 键的决策也仍然认这份 `spec`——端点可以替换、参数方言不能跟着漂移。

### 第十步：计数侧如何消费 cache_hit

`cache_hit` 的半边在装饰器里产生、另半边在 `OpenIE` 里消费。实体抽取与三元组抽取两个方法都把三元组解包后执行同一句 `metadata['cache_hit'] = cache_hit`，把布尔塞进原本装 token 数的那份元数据。外层汇合点（`extract` 方法的两趟线程池）每收到一个结果就做三件事：逻辑账（logical prompt/completion）无条件累加这次的 token 数；`cache_hit` 为真时只 `num_cache_hit` 加一；为假时同步累加计费账（billable prompt/completion）。进度条把三本账一并贴出来。

于是「命中为什么看起来问了却不花钱」有了精确的解释：命中返回的 metadata 里装的是**原请求**的 token 数，逻辑账照常涨显得「这次也问过」，计费账不涨、`num_cache_hit` 单独报省下的次数。两趟抽取（NER 与三元组）各自维护一套计数，变量重置发生在两趟之间，所以最终汇报里能看到两组独立的数字。

调试层面还要注意：`store=True` 直通路径返回的 `cache_hit` 是 `False`，在账本里与真实未命中不可区分——它既不会被报成命中，也不会多出任何标记，唯一可区分的办法是看 SQLite 里有没有新增行。

### 第十一步：chat_max_tokens_key 如何选 token 参数名

第十步里提到的目标键由 `chat_max_tokens_key` 决定，判据链在函数里写得非常直白：配置里显式给了 `llm_supports_max_completion_tokens` 就以它为准；没给则依次看——Azure 端点存在判为支持新式键；先按基址域名在注册表里找网关，找到了就用网关登记的方言；都不行时看基址字符串里有没有官方域名子串，有就判新式、没有就判老式 `max_tokens`。函数的文档字符串把这条链讲清了，代码与之逐字对应。

这条决策链有个值得在网上核实的细节：它是按**字符串包含**判官方域的，基址里只要出现官方域名子串即算——自建代理若把域名拼在路径里也会被误判，但这属于该判据已知的粗糙之处。网关实现显式传入 `spec` 绕开了内建的按域名查找，默认实现则不传 `spec`、靠域名素描。这就是同一个函数在两个调用点语义微差的原因。

### 第十二步：不用装饰器的两条自有缓存路径

Bedrock 与 Transformers 两条支路值得单独交代，因为它们演示了同形机制的三种写法。Bedrock 的 `LLM_Cache` 键是 `{"schema": 3, "identity": {...}, "params": params}`，identity 里装实现类限定名与区域（区域取配置或环境变量）；它的 key 锁文件名取哈希前十六位、比装饰器路径的二位分片更细。`infer` 里先归一到 `max_tokens`、硬校验 `n` 必须为一且不能流式，再以 key 锁把「查、调、写」整段串行——与装饰器是同一套竞态修法，只是手写了三遍；远端重试由自带的指数退避承担，等待从半秒翻倍、超过配置重试次数后原样上抛。

Transformers 的 `LLM_Cache` 是第三种：schema 为 2，键参数先把 `prompt_text` 张量剔掉（张量不可序列化）再叠 `_cache_schema`；`infer` 归一到 `max_new_tokens`，本地生成完成后现算 token 数，查缓存时**没有** key 锁——同一个 prompt 的并发请求可能双双未命中、双双生成、后写的覆盖先写的。它不计较重复算力（本地生成），省的是锁带来的复杂度。

Mantle 这条则是装饰器派：生成参数默认 `store=False`，`infer` 拒收 `response_format`，响应状态只认 `completed` 与 `incomplete`——鉴权走 SigV4 签名头，与缓存无关，这里只提一句。

<figure class="wiki-viz" data-viz="hipporag-llm-cache-flow" data-kind="flow-chart" data-title="缓存命中、未命中与 store=True 三条出口"></figure>

## 一次操作里数据怎么变

拿「同一条 NER 请求连调两次、中间改一次温度」走一遍。设模型为官方 `gpt-4o-mini`、端点为空、温度缺省不写进生成参数、实体抽取传 `max_new_tokens=2048`：

| 步 | 动作 | key_data 的关键变化 | SQLite 行数 | 返回的 cache_hit 与账本 |
|---|---|---|---|---|
| 0 | 首次调用 | 归一参数 `{model, max_completion_tokens→哈希键 _max_tokens=2048}`；端点格为 `None`（配置未填） | 0（建表后查无此行） | — |
| 1 | 远端返回并写库 | 键算毕 = 某 SHA256 | 0 → 1 | `False`；logical 与 billable 同步增加 prompt/completion 的原值 |
| 2 | 同参数原样再调 | 键完全相同 | 1（命中，不写） | `True`；logical 再增同样的原值量，billable 不动，`num_cache_hit` 加一 |
| 3 | 温度改 0.7 再调 | `temperature` 进入归一参数，键全变 | 1 → 2（新行） | `False`；两本账都按新请求的 token 增加 |
| 4 | 端点改自建网关再调 | `_endpoint` 格从 `None` 变为网关地址，键全变 | 2 → 3 | `False`；同上两本账各增一笔 |
| 5 | 加 `store=True` 再调（同第 4 步参数） | 哈希前即短路，key_data 不落库 | 仍 3 | `False`（与未命中同形）；账本却按 False 走——看起来花了一笔 |
| 6 | 并发同 key 双发 | 第二个请求排在 key 锁，第一请求写库后被放行查到行 | 只增 1 行 | 第一个 `False`、第二个 `True` |

三点拆开说。**第一，键的任何一段变化都会使整键失效，没有部分命中。** 第 3、4 步同理：改温度、换端点都等于开新账，不存在「主体相同所以复用」的匹配。

**第二，命中的账本细节全在上层。** 第 2 步 logical 增加的是原请求的 token 量，所以用户在进度条上会看到「问过两次、只花一次」；第 5 步的直通伪装成第 1 步的样子，查账只能看行数。

**第三，失败不落行。** 任一步远端抛异常，该键永远不会出现在表里；对照第 6 步的并发修法看：锁保护的是「同键一次远端」，但失败时锁放开后下一个并发请求会重新打远端——竞态被压住了，失败重试没有被压住，这是这套缓存的明确边界。换句话说，并发场景下你要预期的是：账本只会记录成功过的那次，失败那次既不增加命中数、也不产生可复用的行，所以同一批文档在服务端故障期间反复重跑，费用结构并不因为本地缓存而改变，缓存的收益只兑现于「至少成功过一次」的请求上。

<figure class="wiki-viz" data-viz="hipporag-llm-cache-state" data-kind="state-diff" data-title="命中前后 SQLite 表行与 cache_hit 标记"></figure>

## 关键取舍

### 取舍一：装饰器统一缓存，而不是每个实现各写一份

代价真实存在：装饰器只认位置首参是消息表这一种签名、只在 `cache_response` 的那一路径里有分片锁逻辑，而 Bedrock 与 Transformers 两个不用装饰器的实现各写了自己的 `LLM_Cache`，于是「缓存语义」在代码里其实有三种写法、三个 schema 号（3、3、2）。维护时改一处键构成，要记得另外两处。

换一条路：把缓存做进 `BaseLLM.infer` 的模板方法里，子类只填一个 `_call_remote`。会怎样：语义只剩一份，但现有五个实现的行数会大改、每个实现都要回归；且远端返回值形状各异（Chat Completions 与 Responses API 的 usage 位置都不同），模板方法也要吸收这份差异。**用「两份手写并行路径」换掉「一次大重构」**，对一个还在快速演进的库是务实的选择——代价明确写在三个文件顶部的课件里，读者照着对账即可发现。

### 取舍二：键里放端点与实现类明文，而不是只放模型名

代价是第 4 步那种情形：同一模型换端点后全部重问一次，哪怕背后是同一个权重。用户直觉里这是「浪费」，但端点确实可能注入不同的系统提示、做不同的量化与截断，系统无法验证等价。

换一条路：键只放模型名加消息，端点差异靠用户自己换 `save_dir` 隔离。会怎样：命中率上升，但「换端点却命中旧账」成为默认行为，出问题时排查方向会非常 misleading——答案来自一个用户已经不再信任的端点。**用「严格隔离、偶尔多花一次钱」换掉「端点等价的隐含假设」**，与索引那一页「身份不一致就拒绝复用」的保守风格是同一根线。

### 取舍三：同 key 串行化远端调用，而不是只锁写库瞬间

代价是同桶（哈希前两位相同）的不同 key 之间、以及同 key 的第二个请求，都会在远端响应回来之前干等；远端若挂起两分钟（httpx 超时五分钟），等待者同样挂起两分钟，看起来像死了其实在排队。

换一条路：只在写库时加锁、查库不加锁或加细粒度锁。会怎样：并发吞吐更高，但同 key 的并发请求会重复打远端——账单随并发数线性膨胀，进度条 billable 数字直接翻倍。**用「同键第二次必然命中」换掉「同桶之间互相等待」**，在按量付费场景里是正确的取舍：慢一点不丢钱。

### 取舍四：失败不缓存，而不是把异常结果也记下来防重试风暴

代价是坏请求会一直坏下去、一直发，日志里会反复出现同一条错误，长任务跑一半时每篇新文档都可能以同样姿势失败。

换一条路：把异常类型与消息哈希后写一行短命的负缓存，冷却期内同键直接抛同一个错。会怎样：省掉重复请求，但「端点恢复后仍在冷却期」会延长故障窗口，而且负缓存的键定义（异常算不算一种结果）本身就容易错。**用「失败必重打」换掉「负缓存的复杂度」**，简单且行为可预测。

## 边界与常见误解

**误解一：以为命中后 metadata 是新造的零值。** 不是。命中返回的是当初存档的那份 metadata（token 量为原请求的值），logical 账照加、billable 不加；进度条上「问了没花钱」正是这样发生的。想数一次调用到底花没花，只看 `cache_hit` 这个布尔，不看 token 是不是零。

**误解二：以为换了 `llm_name` 的实现类就会命中同一份缓存（反之亦然）。** 都不对。实现类限定名与端点都进键：同一端点从默认实现换到网关实现（发同样的请求）也不命中；同一个模型名换个自建端点也不命中——键隔离的粒度和「资源等价」的粒度根本不是一回事。

**误解三：以为 `store=True` 会把结果存下来所以本次慢、下次快。** 正好反过来：`store=True` 是「绕过缓存」的逃生门，本次直通、不查不写；下次同请求仍是未命中。它在 Mantle 的默认生成参数里以 `store=False` 存在，等于告诉你「默认存、显式传 True 才绕」。

**误解四：以为 `_get_llm_class` 返回的是类、之后还要再构造一次。** 返回的是实例，命名里的 `class` 是历史遗留。`HippoRAG` 拿到它直接当 `llm_model` 用，没有二次构造；若你按名字猜它返回类并去 `X(config)`，实际上会把实例当类调用直接报错。

**误解五：以为网关前缀只是给 `llm_name` 起个好记的别名、发给远端的还是带前缀的名字。** 不是。带前缀的名字只留在本地做路由，发出去的 `model` 已剥掉前缀；同理缓存文件名保留了完整前缀（文件层面可区分）、请求层面不带。两面别混。

**误解六：以为上限参数写成哪个别名都一样安全。** 归一函数只允许显式出现一个别名、且上限值缺省时按别名表顺序取默认键：调用方不给时，生成参数里排最靠前的别名决定数值。两个别名同时传会直接 ValueError，不存在「后面的覆盖前面的」宽容。

**误解七：以为所有实现的缓存键都长一个样、换后端能互读。** 不会。装饰器路径的 schema 是 3 且含端点与实现类；Bedrock 的自有键是 schema 3 加区域 identity；Transformers 的键是 schema 2 且剔掉张量。除 Mantle（共用装饰器）外，各自的账本互不通用，哪怕落在同目录下、文件名看着同形。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/hipporag/llm/__init__.py` | `_get_llm_class` | 前缀瀑布分发，返回实例（非类） |
| `src/hipporag/llm/base.py` | `BaseLLM` | 同步/异步/批量三方法契约与 close 空实现 |
| `src/hipporag/llm/base.py` | `LLMConfig` | 字典包装的动态配置，`to_dict` 返回本体别名 |
| `src/hipporag/llm/base.py` | `normalize_generation_token_params` | 四个别名收敛为一，严格单别名 |
| `src/hipporag/llm/openai_gpt.py` | `CacheOpenAI` | Azure/默认双路构造、生成参数装配、infer 本体校验 |
| `src/hipporag/llm/openai_gpt.py` | `cache_response` | key_data 组装、store 直通、双锁查表与回写 |
| `src/hipporag/llm/openai_gpt.py` | `_validate_azure_request_model` | Azure 部署名与 extra_body 双检 |
| `src/hipporag/llm/gateway_llm.py` | `OpenAICompatibleGatewayLLM` | 剥前缀、补端点与密钥、装饰器挂载点 |
| `src/hipporag/llm/gateways.py` | `GATEWAYS` / `GatewaySpec` | 命名网关注册表与方言登记 |
| `src/hipporag/llm/gateways.py` | `find_gateway` / `find_gateway_by_base_url` | 按前缀/按域名命中国关 |
| `src/hipporag/llm/gateways.py` | `chat_max_tokens_key` | 上限参数名的三级决策链 |
| `src/hipporag/information_extraction/openie_openai.py` | `OpenIE` | 消费 cache_hit 并分账 logical/billable |

## 参考

- [Python sqlite3 模块文档](https://docs.python.org/3/library/sqlite3.html)：`connect` 上下文管理、`CREATE TABLE` 与参数化查询的语义，是三列 cache 表的存储底座。
- [filelock 项目文档](https://py-filelock.readthedocs.io/en/latest/)：`FileLock` 的跨进程独占语义，解释了双锁分片与同 key 串行化的实现前提。
- [OpenAI Chat Completions 接口文档](https://platform.openai.com/docs/api-reference/chat)：`max_tokens` 与 `max_completion_tokens` 的参数沿革背景，解释为何需要 `chat_max_tokens_key` 这层决策。
- [HippoRAG 官方仓库](https://github.com/OSU-NLP-Group/HippoRAG)：`llm/__init__.py` 路由、`gateways.py` 注册表与 `tests/` 里围绕缓存命中与网关参数键的用例。

## 与主核 / AI 的关系

主核没有「按量付费的远端调用」这一层，缓存的等价物是 WAL 与索引的幂等重放；对照这一页，五条可迁移的工程启示：

1. **键就是身份，身份的构成要在读代码时一眼看全。** `key_data` 把实现、端点、版本三者写死在键里，比「事后猜哪次结果可信」便宜得多。任何可复用的结果都应先回答「它凭什么算同一份」。
2. **路由顺序即契约时，要把顺序写进测试。** Mantle 前缀必须压过 Bedrock 前缀这类约束，靠注释是撑不住的；用例里钉一条断言，比文档里写十行说明都可靠。
3. **失败的形状要与成功的形状可区分。** `cache_hit` 这个布尔只区分命中与否、不区分直通与真请求——这是刻意的简化，但账本审计时要留意它的盲区。
4. **锁的粒度决定并发语义。** 分片 key 锁加全表库锁是「以等待换不重复花钱」的取舍模板；本地无计费场景可以放宽，计费场景必须如此。
5. **归一要严于宽容。** 别名多选一就报错、模型不一致就拒绝，比「尽量猜对」多花一次调用，却省掉一整类难以定位的静默错误。
