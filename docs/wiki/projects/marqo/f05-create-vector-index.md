---
project: marqo
feature: create-vector-index
title: create_vector_index：knn 映射与 _meta 骨架
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/neural_search.py
    symbols: [create_vector_index, _autofill_neural_settings, IndexInfo, HttpRequests]
  - path: src/marqo/neural_search/configs.py
    symbols: [get_default_neural_index_settings]
  - path: src/marqo/neural_search/enums.py
    symbols: [NeuralField, NeuralSettingsField, MediaType, MlModel]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [get_cache, index_info_cache]
  - path: src/marqo/neural_search/models/index_info.py
    symbols: [IndexInfo, get_vector_properties]
  - path: src/marqo/neural_search/backend.py
    symbols: [add_customer_field_properties, get_index_info]
---

# create_vector_index：knn 映射与 _meta 骨架

## 先讲个场景

你刚装好 marqo，照着文档写下 `client.create_index("articles")`，只传了一个索引名。控制台很快返回，你没有写过任何 mapping、没有声明过向量维度、也没有告诉它用哪个模型。可紧接着 `index.add_documents([...])` 就能写入，`index.search(...)` 就能查到结果。这三行代码背后其实只发了一次 HTTP PUT，但那次 PUT 的请求体里塞进了不少你没明说的东西：`knn` 被打开、`ef_search` 被设成 100、分片数写死成 5、`refresh_interval` 是一秒、`__chunks` 被声明成 nested 字段、而 `_meta` 里同时躺着 `media_type`、`model` 和整份 `neural_settings`。

三个疑问会同时冒出来。第一，请求体的 `properties` 里只有 `__chunks` 一项，那你传进去的 `title`、`content` 这些客户字段去哪了——是建索引时就声明了，还是后来悄悄加的？第二，`model` 明明已经藏在 `neural_settings` 的 `index_defaults` 里，为什么又在 `_meta` 顶层单独放一份，同样的名字存两遍图什么？第三，PUT 刚返回，进程内缓存里就多了一条带 `properties` 副本的记录，以至于接下来的写入根本不再去集群拉 `_mapping`——这份缓存是谁、在什么时候写进去的？

这一页就沿着 `create_vector_index` 的函数体走一遍：看它怎么把几个稀疏参数展开成一份完整的 OpenSearch 建索引请求体，怎么决定 `neural_settings` 用默认还是补全，以及它为什么在返回之前先动本地缓存。marqo 自己不做向量检索，真正的 k-NN 索引在 OpenSearch 里；这里写下的每一个 mapping 字段，都是给那个远端引擎的指令。

## 一句话职责

`create_vector_index` 把调用方给的少量参数（`media_type`、`refresh_interval`、`number_of_shards`、`neural_settings`）展开成一份含 `settings`、`mappings._meta` 与 `mappings.properties.__chunks` 三段的建索引请求体，用 `HttpRequests.put` 发往集群，再把一份 `IndexInfo` 写进进程内 `get_cache()`，使后续写入与检索能直接从缓存取到模型名和字段集。

## 机制是什么

### 一次 PUT 同时完成三件事

`create_vector_index` 的入口只收五个参数，其中后三个都有默认值：`media_type` 默认是 `MediaType.default`（也就是字符串 `text`），`refresh_interval` 默认 `"1s"`，`number_of_shards` 默认 5，`neural_settings` 默认是 `None`。函数体没有分支跳转的复杂结构：先拼一个字典，再决定 `neural_settings` 的取值，再往 `_meta` 里塞两个键，最后发一次请求、写一次缓存、返回响应。把"建索引"压缩到一次函数调用、一次网络往返，是这一设计的目标。

这次 PUT 实际完成了三件语义不同的事，只是被塞进了同一个请求体。**其一是打开向量检索能力**：`settings.index` 下的 `knn` 置 `True`、`knn.algo_param.ef_search` 置 100，这两个字段决定 OpenSearch 侧要不要建 k-NN 索引、检索时候选队列多宽。**其二是给索引贴上自描述标签**：`mappings._meta` 下的 `media_type`、后来的 `model` 与 `neural_settings` 让任何读到这份 mapping 的客户端都能反推出"这个索引用哪个模型编码、文本怎么切块"。**其三是搭一个最小骨架**：`mappings.properties` 里只放 `__chunks` 这个 nested 字段，里面预置 `__field_name`（keyword）和 `__field_content`（text）两个子字段，为日后一个父文档挂多个块留出结构。

### settings 段：两个 knn 字段与两个容量字段

`settings.index` 里的 `knn: True` 是开关，`knn.algo_param.ef_search: 100` 是调参。注意这两个键的形态不同：前者是布尔值，后者是一个**带点的扁平字符串键** `"knn.algo_param.ef_search"`，而不是嵌套字典 `{"knn": {"algo_param": {...}}}`。这是照 OpenSearch 的点号路径写法直接拼出来的，marqo 只是把它作为字典键原样送出，不去解析点号。同段的 `refresh_interval` 决定新写入多久可见，`number_of_shards` 放在 `settings` 下但与 `index` 平级——它们分别落在 `settings.index.refresh_interval` 与 `settings.number_of_shards` 两个不同层级，写错层级集群就会当成未知设置拒绝。

### mappings 段：_meta 自描述加 __chunks 骨架

`mappings._meta` 一开始只有 `media_type` 一个键。函数后半段才把 `neural_settings`（整份字典）与 `model`（一个字符串）写进去。所以 `_meta` 里"模型名"实际出现两次：一次是顶层的 `model`，一次是 `neural_settings.index_defaults.model`。这两份值来自同一次读取——`model_name` 先从 `the_neural_settings[index_defaults][model]` 取出，再分别赋给两个位置。之所以值得强调"两份值同源"，是因为后续 `backend.get_index_info` 校验时**两个键都必须存在**，缺 `model` 或缺 `neural_settings` 都会抛非神经索引错误。

`properties` 只有 `__chunks` 一项，而且它是 nested 类型，子字段只有 `__field_name` 与 `__field_content`。这两个名字来自 `NeuralField` 枚举，属于"双下划线保护字段"。骨架里没有向量字段——向量字段的声明被推迟到写入时由 `add_customer_field_properties` 动态加进去，那里会给每个客户字段在 `__chunks.properties` 下补一个 `knn_vector` 子字段。换句话说，**建索引时 known 的只有"块容器"，客户字段和它们的向量列都是后加的**。

### 为什么刚建完就能搜：缓存先有了值

函数最后一行之前有一句 `get_cache()[index_name] = IndexInfo(...)`。这一步发生在 PUT 返回之后、函数 `return response` 之前，且它构造的 `IndexInfo` 里 `properties` 用的是 `vector_index_settings["mappings"]["properties"].copy()`——也就是刚拼出来的那份骨架的浅拷贝，此时只有 `__chunks` 一项。缓存先于调用方的下一次写入存在，所以 `add_documents` 一进来调 `backend.get_index_info` 时，`index_meta_cache.get_index_info` 直接命中本地字典返回，不再发 `_mapping` 请求。刚建完就能搜的"即时性"，本质上是这份缓存先填上了值，而不是集群侧做了什么同步。

<figure class="wiki-viz" data-viz="marqo-create-index-layout" data-kind="struct-layout" data-title="创建请求体里 settings、mappings 与 _meta 的三段字段布局"></figure>

## 数据结构长什么样

### 请求体的顶层形状

把函数里的字典字面量原样展开，请求体是下面这个形状（省略了补全后的 `neural_settings` 细节）：

```python
vector_index_settings = {
    "settings": {
        "index": {
            "knn": True,
            "knn.algo_param.ef_search": 100,
            "refresh_interval": refresh_interval,
        },
        "number_of_shards": number_of_shards,
    },
    "mappings": {
        "_meta": {
            "media_type": media_type,
            "neural_settings": the_neural_settings,
            "model": model_name,
        },
        "properties": {
            "__chunks": {
                "type": "nested",
                "properties": {
                    "__field_name": {"type": "keyword"},
                    "__field_content": {"type": "text"},
                },
            }
        },
    },
}
```

顶层只有 `settings` 与 `mappings` 两个键。`settings` 管集群侧怎么建索引，`mappings` 管文档侧字段怎么解析。这种二分法是 OpenSearch 建索引 API 的标准形态，marqo 没有引入第三层。

### settings 字段表

| 键 | 层级 | 值 | 谁提供 |
|---|---|---|---|
| `knn` | `settings.index.knn` | `True`（字面量） | 函数写死 |
| `knn.algo_param.ef_search` | `settings.index` 下的点号键 | `100`（字面量） | 函数写死 |
| `refresh_interval` | `settings.index.refresh_interval` | 参数，默认 `"1s"` | 调用方 |
| `number_of_shards` | `settings.number_of_shards` | 参数，默认 5 | 调用方 |

两个 `knn` 相关的值都是**写死的常量**，调用方无从调整；只有刷新间隔与分片数暴露成参数。这意味着想改 `ef_search` 的调用方只能改源码或直接在集群侧改 mapping，走 marqo 客户端没有入口。

### mappings._meta 三个键的来源

| 键 | 值 | 写入时机 | 谁读它 |
|---|---|---|---|
| `media_type` | `media_type` 参数 | 拼骨架时 | `backend.get_index_info` 之外基本无人读 |
| `neural_settings` | 补全后的整份字典 | 决定 settings 之后 | `IndexInfo.neural_settings`、`get_neural_settings` |
| `model` | `model_name` 字符串 | 与 neural_settings 同一步 | `backend.get_index_info` 校验、模型加载 |

`media_type` 出现在骨架里，但 `backend.get_index_info` 的三道校验里并不检查它——它只查 `_meta` 这一层在不在、`model` 在不在、`neural_settings` 在不在。所以 `media_type` 更像给人类看的标注，而不是被代码依赖的强约束字段。

### __chunks 的 nested 骨架

`__chunks` 是 `NeuralField.chunks` 常量的值。它被声明成 `nested`，意味着每个父文档可以挂多个块，每个块是一个独立的可查询对象。预置的两个子字段一高一低：`__field_name` 是 `keyword`（不分词，用来标记这个块来自哪个客户字段），`__field_content` 是 `text`（会被分词，供词法检索命中）。此刻还没有任何 `knn_vector` 字段——那是 `add_customer_field_properties` 在写入阶段补的，补全时向量名要经 `generate_vector_name` 加 `__vector_` 前缀、再经 `validate_vector_name` 校验。

### 缓存条目的形状

写进 `get_cache()` 的 `IndexInfo` 有三个字段：`model_name` 是刚取出的字符串，`properties` 是骨架 `properties` 的副本，`neural_settings` 是补全后的字典。这条记录是"建索引那一刻"的快照：它的 `properties` 只有 `__chunks`，后续追加客户字段时由 `add_customer_field_properties` 重建 `IndexInfo` 覆盖它。也就是说缓存里的 `properties` 会随着写入增长，但增长的入口只有那一个函数，不在 `create_vector_index` 里。

### 三段之间的数据依赖

这三段不是平级独立的：settings 段决定集群怎么存，mappings 段决定文档怎么解析，而 `_meta` 是连接两者的桥。下游的 `backend.get_index_info` 只读 `mappings`（取 `_meta` 与 `properties`），完全不读 `settings`——这意味着"这个索引开了 knn"这件事对客户端是不可见的：客户端判断一个索引是不是神经索引，靠的是 `_meta` 里有没有 `model` 与 `neural_settings`，不是靠 `settings.index.knn`。所以 `_meta` 才是自描述的关键，settings 只是写给 OpenSearch 的执行指令。

### 保护字段名的三方一致

`__chunks`、`__field_name`、`__field_content` 这些名字不是只在这一处出现。它们同样出现在 `validation.validate_field_name` 的保留名检查里、出现在 `IndexInfo.get_vector_properties` 的字典下钻路径里、出现在查询体 `nested.path` 的拼接里。三方共享 `NeuralField` 枚举这一唯一定义源，因此改名时只需改枚举一处。但这也意味着"保护字段"的约束是约定式的：集群侧并不认识这套 Python 枚举，若有别的客户端直接写了一个叫 `__chunks` 的客户字段，marqo 的校验会在写入前把它拦下，而不是等集群报错。

## 怎么实现的

### 第一步：拼 settings 段

函数开头构造 `vector_index_settings`，先写 `settings`。`index` 子字典里放三个键：`knn` 为布尔 `True`，点号字符串键 `knn.algo_param.ef_search` 为 `100`，`refresh_interval` 取参数。`number_of_shards` 与 `index` 平级。这一段没有任何条件判断，无论 `neural_settings` 传什么，settings 段都长一样。

### 第二步：拼 mappings 与 _meta 骨架

接着写 `mappings`：先建 `_meta` 并放入 `media_type`，再建 `properties` 并放入 `__chunks` 的 nested 结构。这里用到的字段名不是裸字符串，而是 `NeuralField.chunks`、`NeuralField.field_name`、`NeuralField.field_content` 三个枚举属性——它们分别求值为 `__chunks`、`__field_name`、`__field_content`。用枚举而不是硬编码字符串的好处是保护字段名只有一个定义处，`validation.validate_field_name` 也拿同一份枚举做保留名检查。

### 第三步：决定 neural_settings 的来源

这里出现唯一一处分支：`if neural_settings is not None`。调用方传了字典，就调 `_autofill_neural_settings` 逐层补全；没传（`None`），就调 `configs.get_default_neural_index_settings()` 拿一份完整默认。两条路都产出一份"完整"的 settings——前者是把半填的补齐，后者是直接用全量模板。注意判据是 `is not None` 而不是真值判断：传一个空字典也会走补全分支，而不是走默认分支。

### 第四步：从 index_defaults 里取 model_name

补全完成后，函数用 `the_neural_settings[NsField.index_defaults][NsField.model]` 两级下标取出模型名，存进局部变量 `model_name`。`NsField` 是 `NeuralSettingsField` 枚举的别名，所以这里实际访问的是 `neural_settings["index_defaults"]["model"]`。这是一个直接下标访问，没有 `.get`、没有默认值兜底——它依赖`_autofill_neural_settings` 已经把这两个键补齐。如果补全逻辑有漏洞导致键缺失，这里会抛 `KeyError`。

### 第五步：把 model 与 neural_settings 双写进 _meta

取到 `model_name` 后，函数往 `_meta` 里连写两个键：`neural_settings` 指向整份补全字典，`model` 指向刚取出的字符串。这两步的顺序是先 settings 后 model，但都发生在 PUT 之前。至此 `_meta` 从骨架里的一个键变成三个键，索引变成了"自描述"的——任何客户端拉到这份 mapping 都能知道编码模型与全部默认参数。

### 第六步：一次 PUT 落盘

`HttpRequests(config).put(path=index_name, body=vector_index_settings)` 把字典作为 body 发出去。`HttpRequests` 的 `send_request` 会对 dict 类型的 body 做 `json.dumps`，所以 marqo 传的是 Python 字典、线上收到的是 JSON。path 就是索引名本身，没有 `_doc` 之类的后缀——PUT 到索引路径正是 OpenSearch 的建索引语义。`response` 被存下来，等着函数最后返回。

### 第七步：写回进程缓存

PUT 返回后，函数立刻用 `get_cache()[index_name] = IndexInfo(...)` 覆盖（或新建）缓存条目。这里用的是 `get_cache()` 返回的那个模块级 `index_info_cache` 字典的直接赋值，不是 `refresh_index` 那种"再拉一次 `_mapping`"的路径——因为刚 PUT 的 body 本身就是权威 mapping，没必要回查。`properties` 字段取的是 `vector_index_settings["mappings"]["properties"].copy()`，一个浅拷贝：顶层字典是新对象，里面的 `__chunks` 字典仍与请求体共享。缓存写完，`return response` 结束。

<figure class="wiki-viz" data-viz="marqo-create-index-steps" data-kind="step-machine" data-title="从 neural_settings 取 model 名到写回缓存的推进"></figure>

## 一次操作里数据怎么变

以 `create_index("articles")`（所有参数取默认）为例，看一次调用里各处的状态：

| 步 | 动作 | 请求体 `_meta` 键 | 缓存里 `articles` |
|---|---|---|---|
| 0 | 调用前 | — | 不存在 |
| 1 | 拼 settings 与 mappings 骨架 | `media_type` | 不存在 |
| 2 | 取默认 neural_settings 并展开 `model_name` | `media_type` | 不存在 |
| 3 | 双写 model 与 neural_settings | `media_type`、`model`、`neural_settings` | 不存在 |
| 4 | PUT 返回 | 同上 | 不存在 |
| 5 | 写缓存 | 同上 | 一条 `IndexInfo`，`properties` 只有 `__chunks` |

第 4、5 步之间的窗口很短但真实存在：PUT 已经成功、缓存还没写。如果这时另一个线程恰好进来查 `get_index_info`，缓存未命中，会走 `backend.get_index_info` 去集群拉 `_mapping`——结果仍然正确，只是多一次往返。marqo 没有对这段窗口加锁，`index_info_cache` 是普通 dict，多线程写入靠 Python GIL 兜住单个赋值操作的原子性，不靠显式的并发控制。

### 从客户端视角看这一次 PUT

调用方只看到一个返回体。`Index.create` 把 `create_vector_index` 的返回值原样上抛，`Client.create_index` 再上抛一层，中间没有任何后处理——既不解析响应里的 `acknowledged`，也不检查分片是否就绪。所以"建索引成功"的判据仅仅是 PUT 没抛异常；至于集群内部是不是真的把分片分配完，客户端不追问。紧接着的写入能否成功，靠的是 OpenSearch 自己处理未就绪索引的能力，而不是 marqo 的等待逻辑。

### 参数缺省带来的确定性

五个参数里三个有默认值，意味着 `create_index("articles")` 与显式写出 `media_type="text", refresh_interval="1s", number_of_shards=5, neural_settings=None` 完全等价。这种确定性对测试与回放很友好：同一份索引名在不同环境里建出的 mapping 一致，除了集群自己填充的内部字段。唯一可能引入差异的是 `_autofill_neural_settings` 的补全顺序——但那一段只读固定默认字典，不读环境变量，所以产物也是确定的。

### 缓存里那条 properties 从哪来

写进缓存的 `properties` 不是从集群回读的，而是从刚拼好的请求体里拷出来的。这意味着它反映的是"建索引此刻"的骨架，只有 `__chunks`。随后 `add_documents` 写第一批文档时，`add_customer_field_properties` 会把客户字段与对应的 `__vector_` 列并进这份 `properties`，然后重建一条新的 `IndexInfo` 覆盖缓存。所以缓存条目的生命周期是：建索引时诞生（骨架）→ 每次发现新字段时重写（增长）→ `refresh_index` 时从集群回读（对齐）→ `empty_cache` 时整体清空。

### 为什么缓存条目要带一份 properties 副本

`IndexInfo` 把 `properties` 当成三个平坦字段之一存着，而不是让调用方每次现拉 `_mapping`。这样 `get_vector_properties` 与 `get_text_properties` 这两个切分方法就能只读本地字典完成工作：前者钻进 `__chunks.properties` 挑 `__vector_` 前缀的向量列，后者在顶层排除保护字段名留下客户字段。建索引时写入的那份副本只有 `__chunks`，所以此刻调 `get_vector_properties` 会得到空字典——这不是缺陷，而是"还没有客户字段"的真实反映。

### vector_index_settings 的引用语义

写进缓存的 `.copy()` 是浅拷贝：顶层 `properties` 字典是新对象，但里面的 `__chunks` 子字典仍与请求体 `vector_index_settings` 共享。函数返回后 `vector_index_settings` 这个局部变量就离开作用域，所以共享不会造成可见的别名问题；但如果有人在函数返回前修改请求体的 `__chunks`，缓存会跟着变。把这个细节记下来，是为了说明这份副本不是深度隔离的快照——它的语义是"复制一份字段表的引用"，而不是"冻结一个不可变版本"。

<figure class="wiki-viz" data-viz="marqo-create-index-cache-diff" data-kind="state-diff" data-title="建索引前后进程内缓存多出的那条 IndexInfo"></figure>

## 关键取舍

### 取舍一：_meta 自描述，而不是客户端硬编码模型

把 `model` 与 `neural_settings` 写进索引 mapping，让写入端和检索端从同一处取参数，好处是不用在客户端配置里维护"哪个索引用哪个模型"的映射表——换一个客户端进程、甚至换一台机器，只要能拉到 `_mapping` 就能还原全部参数。代价是这份元数据要被复制进进程内缓存，并且每次动态加字段都要重建 `IndexInfo` 来保持缓存与集群一致。

### 取舍二：默认模型用 bert 而不是 clip

`get_default_neural_index_settings()` 里 `model` 的默认是 `MlModel.bert`（字符串 `hf/all_datasets_v4_MiniLM-L6`），只在 `treat_urls_and_pointers_as_images` 为真而 `model` 为空时，`_autofill_neural_settings` 才改选 `MlModel.clip`（字符串 `ViT-L/14`）。这把"纯文本索引"设为默认路径，图像能力要显式打开开关才启用。代价是用户以为传了图片就 automatic 走图像模型时，若忘了打开那个布尔开关，编码仍走文本模型。

### 取舍三：分片数与 knn 参数的可调性不对等

`number_of_shards` 暴露成参数，`knn` 与 `ef_search` 写死。这反映了作者的判断：分片数是部署维度、随数据规模变化，而 knn 开关是能力维度、ef_search 是内部调参，不希望调用方随便动。代价是想精调检索质量的调用方没有正规入口，只能绕过客户端直接改集群 mapping。

### 取舍四：建完即写缓存，一致性靠后续刷新而非 PUT 回读

用请求体直接构造缓存条目省掉一次 `_mapping` 往返，让刚建完索引的下一次写入零等待。代价是缓存与集群的一致性建立在"PUT 一定成功"这一假设上：若请求体被集群部分接受或默认值被集群改写，缓存里的快照不会自动纠正，只能等 `refresh_index` 或进程重启后的 `populate_cache` 重新拉。

## 边界与常见误解

**误解一：以为建索引时会声明客户字段的 mapping。** 不会。`properties` 里只有 `__chunks` nested 骨架，`title`、`content` 这些字段是写入时由 `add_customer_field_properties` 动态加进去的，同时加的还有 `__vector_` 前缀的 `knn_vector` 列。空索引的 mapping 里看不到任何客户字段是正常的。

**误解二：以为 `_meta.model` 与 `neural_settings.index_defaults.model` 是两个独立值。** 它们来自同一次读取：先取出 `model_name`，再写进两个位置。改一处不改另一处的情况在建索引路径里不会发生，但从集群侧手动改了 mapping 后两者可能不一致——`backend.get_index_info` 只校验两个键都在，不校验它们相等。

**误解三：以为 `ef_search` 是调用方可调的检索参数。** 它在这条路径里是写死的 `100`，且作为带点号的字符串键放在 `settings.index` 下。客户端没有暴露修改入口，`search` 的参数里也没有它。

**误解四：以为传空字典 `neural_settings={}` 会走默认模板。** 判据是 `is not None`，空字典照样走 `_autofill_neural_settings` 补全分支。两条路最终产出等价的完整设置，但走的是不同函数——理解这一点对排查补全 bug 很关键。

**误解五：以为缓存里的 properties 是从集群回读的。** 不是。它是请求体骨架的浅拷贝，只有 `__chunks`。`refresh_index` 才是"从集群回读"的路径，建索引时不走它。

**误解六：以为 `media_type` 是神经索引的判定条件。** `backend.get_index_info` 的三道校验只查 `_meta` 层存在、`model` 存在、`neural_settings` 存在，不查 `media_type`。它更像标注字段，缺失不会让索引被判成非神经索引。

**误解七：以为 `PUT` 失败后缓存也会留下记录。** 不会。写缓存发生在 PUT 返回之后；请求抛异常时函数提前退出，`get_cache()` 不被触碰。这与"先写缓存再发请求"的顺序安排正好相反，避免了失败索引污染缓存。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/neural_search/neural_search.py` | `create_vector_index` | 拼三段请求体、取模型名、PUT、写缓存的完整函数 |
| `src/marqo/neural_search/neural_search.py` | `_autofill_neural_settings` | 补全半填设置的分支入口 |
| `src/marqo/neural_search/configs.py` | `get_default_neural_index_settings` | 全量默认设置的来源 |
| `src/marqo/neural_search/enums.py` | `NeuralField` | `__chunks`、`__field_name`、`__field_content` 等保护字段名 |
| `src/marqo/neural_search/enums.py` | `NeuralSettingsField` | `index_defaults`、`model`、`neural_settings` 等键名 |
| `src/marqo/neural_search/index_meta_cache.py` | `get_cache` | 返回模块级 `index_info_cache` 字典 |
| `src/marqo/neural_search/models/index_info.py` | `IndexInfo` | 写入缓存的三字段 NamedTuple |
| `src/marqo/neural_search/backend.py` | `add_customer_field_properties` | 写入阶段动态补客户字段与向量列 |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`create_vector_index`、默认设置与 `IndexInfo` 的源码出处，本页所有符号的来源。
- [OpenSearch 创建索引 API](https://opensearch.org/docs/latest/api-reference/index-apis/create-index/)：`settings`、`mappings`、`_meta` 三段请求体的语义，以及 `knn` 与点号路径设置写法。
- [OpenSearch k-NN 插件文档](https://opensearch.org/docs/latest/search-plugins/knn/index/)：`knn_vector` 字段、`ef_search` 与 nmslib/hnsw 引擎的关系，解释为什么这些值只被写进 mapping。

## 与主核 / AI 的关系

主核的建索引路径同样把"能力开关 + 字段模式 + 元数据"一次性声明，但把状态显式建在目录里而不是塞进一份 mapping 的 `_meta` 再复制到进程缓存。对照这一页，三条工程启示值得记下：

1. **自描述元数据要让所有消费者从同一处取。** marqo 把模型名写进 `_meta` 再复制进缓存，写入端与检索端因此不必共享配置；代价是复制出的缓存需要额外的刷新路径来对齐。给 agent 设计索引时，"元数据随索引走"比"元数据随进程走"更稳。

2. **建完即写缓存是以一致性换延迟。** 用请求体直接构造缓存条目省掉一次回查，但若集群改写了默认值，本地快照不会自愈。凡是"写后立即缓存"的地方，都要想清楚回读路径在哪里。

3. **默认参数的可调性要分级。** marqo 把分片数暴露、把 knn 参数写死，区分了部署维度与内部调参。给检索系统做接口时，哪些旋钮交给用户、哪些锁死，本身就是设计决策，而不是越灵活越好。
