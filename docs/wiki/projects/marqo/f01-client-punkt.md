---
project: marqo
feature: client-punkt
title: Client 入口与启动自举：索引门面与 punkt 分词器
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/client.py
    symbols: [Client, index, get_index, create_index, delete_index, _ensure_nltk_setup, _turn_off_auto_create_index]
  - path: src/marqo/config.py
    symbols: [Config, set_url, cluster_is_s2search]
  - path: src/marqo/index.py
    symbols: [Index, create, delete]
  - path: src/marqo/_httprequests.py
    symbols: [HttpRequests, send_request, ALLOWED_OPERATIONS]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [create_vector_index, delete_index]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [populate_cache, get_index_info]
---

# Client 入口与启动自举：索引门面与 punkt 分词器

## 先讲个场景

你装好 marqo，写下第一行 `from marqo import Client` 再 `c = Client("http://localhost:9200")`。这一行看着只是"连上去"，实际却干了四件你没明说的事：先去磁盘上找 NLTK 的 punkt 分词数据，找不到就联网下载；把用户名密码（如果传了）嵌进 URL；GET 集群的 `_aliases` 并把每个索引的 `_mapping` 拉回本地填进一个字典；最后因为 URL 里没有 `s2search.io`，又发一个 PUT 把集群的 `action.auto_create_index` 改成 `false`。也就是说，一次"构造客户端"至少产生两次网络往返，外加一次可能的分词数据下载——你的代码里一行 HTTP 都没写。

紧接着两行更让人困惑。`ix = c.index("my-index")` 立刻返回，没有任何网络错误，哪怕 `my-index` 根本不存在；换成 `ix = c.get_index("my-index")`，同样的名字，却会先 GET 一次验证存在，不存在就抛异常。到底哪一行才算"拿到索引"？删索引也一样：`c.delete_index("my-index")` 和 `ix.delete()` 看着是两个入口，最后却走同一个函数、落到同一个 HTTP 方法。这一页把 Client 的构造顺序、门面语义、以及"哪些事在构造期干完、哪些事推迟到调用期"一次讲清楚。

## 一句话职责

`Client` 是 marqo 的 Python 门面：构造期依次完成 punkt 数据检查、凭证 URL 拼装、`Config` 与 `HttpRequests` 建立、索引元数据缓存预热、以及非 s2search 集群上的自动建索引开关；之后 `index()` 返回不发请求的 `Index` 门面，`get_index()` 先 GET 验证，`create_index()` / `delete_index()` 委托给 `neural_search` 模块函数并统一落到 `HttpRequests`。

## 机制是什么

### 三层门面：Client、Index 与 neural_search

marqo 的 Python 包是一层很薄的门面。最上层 `Client` 持有 `Config` 与 `HttpRequests`，只负责"面向用户的入口"：建索引、删索引、拿门面、查版本。中间层 `Index` 是某个索引的路由包装，持有同一个 `Config` 和自己新建的 `HttpRequests`，提供 `search`、`add_documents`、`get_document`、`delete` 等实例方法。最下层 `neural_search` 是一组模块级函数，真正拼请求体、决定 URL path、维护元数据缓存。三者之间不是继承关系，而是逐层委托：`Client.create_index` 调 `Index.create`，后者再调 `neural_search.create_vector_index`；`Client.delete_index` 与 `Index.delete` 则直接调同一个 `neural_search.delete_index`。这解释了为什么两个删除入口行为完全一致——它们本来就是同一个函数的两层别名。

### 构造期是一串固定顺序的副作用

`Client.__init__` 不是"存几个参数就返回"。它按固定顺序做七件事，且顺序有依赖：`_ensure_nltk_setup` 必须最先，因为后续文本处理依赖 punkt；URL 解析必须在 `Config` 之前，因为 `Config.set_url` 要靠 URL 字符串推断集群属性；`HttpRequests` 必须在缓存预热之前，因为 `populate_cache` 要发 GET；自动建索引开关必须最后，因为它要读 `Config.cluster_is_s2search`。任何一步都不是纯函数：下载数据、发请求、改集群设置、写模块级全局字典，全发生在用户的一次构造里。

### punkt 检查的条件只有一次 find 与一次 download

`_ensure_nltk_setup` 的全部逻辑是：`nltk.data.find('tokenizers/punkt')`，捕获 `LookupError` 就 `nltk.download('punkt')`。没有第三个分支，没有重试，没有对 download 返回值的检查，也没有为下载指定缓存目录——查找与下载路径完全交给 NLTK 自己的数据搜索路径。所谓"顺手补装"准确说就是"找不到才装、装完不验证"。同样的 find/download 对在 `processing/text.py` 的 `_splitting_functions` 里还有一份，构造期先跑一遍，是为了让后面 `sent_tokenize` 之类的调用不必再等下载。

### "集群类型"是从 URL 字符串推断的

`Config.set_url` 把 URL 转小写后做两个字符串判断：含 `localhost` 或 `0.0.0.0` 就认为不是远端集群（`cluster_is_remote = False`）并 `urllib3.disable_warnings()`；否则认为是远端，`warnings.resetwarnings()`，且 URL 里含 `s2search.io` 才把 `cluster_is_s2search` 置 `True`。这里没有任何"探测集群"的请求——`cluster_is_s2search` 只是 URL 子串的一个函数。远端标志随后被 `HttpRequests.send_request` 用作 `verify` 参数，决定是否校验 TLS 证书；s2search 标志则决定构造期要不要关自动建索引。

### 缓存预热是一次全量拉取

`index_meta_cache.populate_cache` 先调 `backend.get_cluster_indices`（GET `_aliases`，结果集减去 `INDEX_NAMES_TO_IGNORE` 里的 `.opendistro_security`），再对每个索引名调 `backend.get_index_info`（GET `{index}/_mapping`），把 `IndexInfo` 写进模块级 `index_info_cache`。`get_index_info` 会校验 mapping 里含 `_meta`、`model`、`neural_settings` 三项，缺任一项抛 `MarqoNonNeuralIndexError`；`populate_cache` 把这个异常直接 `pass` 掉，于是非神经索引被静默跳过。索引多的时候，构造时间随索引数线性增长。

### 上下游是谁

- **上游**：用户代码只经 `marqo` 包导出的 `Client` 入口；`main_user` / `main_password` 走 `utils.construct_authorized_url` 嵌进 URL。
- **下游**：`Index` 门面的每个实例方法几乎都是对 `neural_search` 模块函数的转发；`HttpRequests` 是所有 HTTP 的唯一出口。
- **邻居**：`index_meta_cache` 是模块级单例，`Client`、`Index`、`neural_search` 共享同一份 `index_info_cache`，建索引、删索引都会同步改它。

<figure class="wiki-viz" data-viz="marqo-client-punkt-layers" data-kind="arch-layers" data-title="Client 到 Index 再到 neural_search 的三层委托：create/delete 两条入口如何落到同一个函数"></figure>

## 数据结构长什么样

### Client 实例持有的字段

`Client.__init__` 结束后，实例上只有五个字段：`main_user`、`main_password`（原样保存）、`url`（可能是嵌入凭证后的字符串）、`config`（`Config` 实例）、`http`（`HttpRequests` 实例）。这里要强调"只有五个"：没有 `indexes` 字典、没有 `cache` 成员、也没有任何索引对象的缓存。`Index` 门面不是 `Client` 的成员，调用 `index()` 或 `get_index()` 时才现场创建，用完由调用方自己持有。也就是说 `Client` 自己不缓存任何索引对象，它缓存的是集群级的元数据字典——而那个字典并不在实例上，而在 `index_meta_cache` 模块里。字段少的好处是门面对象很轻，构造完的 `Client` 几乎不占内存；代价是每次 `index()` 都新建一个 `Index`，连它内部的 `HttpRequests` 也一并新建，重复调用会造出多个互不相干的门面对象，但它们共享同一个 `Config`，所以对集群状态的看法始终一致。

### Config 的六个字段

| 字段 | 初值 | 谁决定 | 构造期作用 |
|---|---|---|---|
| `cluster_is_remote` | `False` | `set_url` 判断 URL 是否含 `localhost`/`0.0.0.0` | 决定 HTTP 的 `verify`（TLS 证书校验） |
| `cluster_is_s2search` | `False` | `set_url` 判断 URL 是否含 `s2search.io` | 决定是否执行 `_turn_off_auto_create_index` |
| `url` | `set_url(url)` 返回 | 原始 URL 或嵌入凭证的 URL | 所有请求的 base，拼接时是 `url + '/' + path` |
| `timeout` | `None` | `Config` 构造参数；`Client` 不传 | 每个请求的 `timeout`，`None` 即不设超时 |
| `indexing_device` | `enums.Devices.cpu` | `Client` 构造参数或默认 | 构造期只保存，不触发模型加载 |
| `search_device` | `enums.Devices.cpu` | 同上 | 同上 |

`Config.__init__` 末尾还有一句全局副作用：`warnings.filterwarnings("ignore")`。它关掉的是整个进程的警告，而不只是这个客户端的。另外，`Config` 没有 `paths` 字段，但 `Client.get_version` 里写了 `self.config.paths.version`——这行在当前磁盘版本上会抛 `AttributeError`，是个未被测到的死路径。

### Index 门面的字段

`Index.__init__` 接收 `config` 与 `index_name`，再加上可选的 `primary_key`、`created_at`、`updated_at`。它把 `created_at` / `updated_at` 交给 `_maybe_datetime`：`None` 保持 `None`，`datetime` 原样返回，字符串按 `%Y-%m-%dT%H:%M:%S.%f` 解析。它自己新建一个 `HttpRequests(config)`，与 `Client.http` 是两个对象，但共享同一个 `Config`。`index()` 与 `get_index()` 创建门面时都不传时间字段，所以那两个字段恒为 `None`。

### 模块级 index_info_cache

`index_meta_cache.index_info_cache` 是一个模块级 `dict`，键是索引名，值是 `IndexInfo`（含 `model_name`、`properties`、`neural_settings`）。`empty_cache()` 用 `global` 重新绑定一个新字典。它不是线程安全的，也没有锁——所有 Client 实例共享它，这意味着一个实例预热或建索引，另一个实例立刻可见；反过来，一个实例删索引也会把别的实例缓存里的那一项删掉。

### 关自动建索引的请求体

`_turn_off_auto_create_index` 发的是 `self.http.put(path="_cluster/settings", body={"persistent": {"action.auto_create_index": "false"}})`。注意值写的是字符串 `"false"`，不是布尔 `False`。这个 PUT 是集群级的持久设置，影响整个集群而非单个索引；它只在 `not self.config.cluster_is_s2search` 时执行，判定完全来自 URL 字符串。

### HttpRequests 的统一出口

`HttpRequests` 类本身很薄：`__init__` 只存 `config` 和一个空 `headers` dict。`get` / `post` / `put` / `delete` 四个方法都把请求转给 `send_request`，后者校验方法在 `ALLOWED_OPERATIONS`（`requests.delete/get/post/put` 四者构成的集合）里，拼 `config.url + '/' + path`，按 body 类型选 `data=body`（bytes/str）或 `data=json.dumps(body)`（其余），带上 `config.timeout` 与 `config.verify = cluster_is_remote`，最后 `__validate` 把 HTTP 错误转成 `MarqoApiError`、超时转成 `MarqoTimeoutError`、连接错误转成 `MarqoCommunicationError`。文件里还定义了 `OPERATION_MAPPING`，但 `send_request` 实际并没有用它，而是直接接收 callable。

## 怎么实现的

### 第一步：先补 punkt，再做任何网络操作

`_ensure_nltk_setup` 是构造函数的第一条语句，在 `main_user` 赋值之前。它调用 `nltk.data.find('tokenizers/punkt')`，这个调用会在 NLTK 的默认数据搜索路径里找已安装的分词数据；只在抛 `LookupError` 时才调 `nltk.download('punkt')`。这里有三个容易被忽略的边界：download 的布尔返回值被丢弃，装没装成功不看；download 抛出的异常不被这里捕获，会一路冒到用户代码；没有指定下载目录或语言，全部交给 NLTK 默认行为。第一次构造因此可能卡在下载上几百毫秒到几秒，之后 find 命中就不再下载。

### 第二步：URL 解析与凭证嵌入

保存 `main_user` / `main_password` 后，构造函数检查两者是否都非 `None`。只有"都给了"才调 `utils.construct_authorized_url`，它要求 URL 里恰好有一个 `://`，然后拼成 `{scheme}://{username}:{password}@{domain}`；只给一个（另一个是 `None`）则原样使用 URL，凭证不会生效。这段是纯字符串处理，不发请求、不校验账号。

### 第三步：Config 用字符串推断两个布尔

`Config(self.url, indexing_device=..., search_device=...)` 在 `set_url` 里做两次小写子串判断，得出 `cluster_is_remote` 与 `cluster_is_s2search`。`Client` 没有传 `timeout`，所以 `timeout` 保持 `None`；两个 device 参数没给时落到 `Devices.cpu`。这一步纯本地计算，但结果决定后面所有请求是否校验证书、以及要不要改集群设置。

### 第四步：HttpRequests 建立与缓存预热

`self.http = HttpRequests(self.config)` 只存引用与空 headers。紧接着 `index_meta_cache.populate_cache(config=self.config)` 开始联网：先 GET `_aliases` 拿索引名集合，去掉 `.opendistro_security`，再对每个名字 GET `{name}/_mapping`，把合法的 `IndexInfo` 写进模块级字典；遇到非神经索引的 `MarqoNonNeuralIndexError` 直接跳过。这里没有try 包整个循环，所以别的异常（比如网络不通）会直接让构造失败。

### 第五步：非 s2search 才关自动建索引

最后一行是 `if not self.config.cluster_is_s2search: self._turn_off_auto_create_index()`。判定只读刚才算出的布尔，不再请求集群。`_turn_off_auto_create_index` 发一个 PUT 到 `_cluster/settings`，把 `persistent.action.auto_create_index` 设为字符串 `"false"`。于是 URL 含 `s2search.io` 的客户端不会改这个设置，其他所有 URL（包括本地 `localhost`）都会改。

### 第六步：index() 与 get_index() 的分叉

`index(index_name)` 只在名字非 `None` 时 `return Index(self.config, index_name=index_name)`，整个函数不发请求；名字为 `None` 时抛一个普通 `Exception`。`get_index(index_name)` 先构造同样的门面 `ix`，然后 `self.http.get(path=index_name)` 做存在性验证，验证通过才返回 `ix`。所以离线拿门面用 `index()`，要确认索引真实存在用 `get_index()`——后者失败时报的是 HTTP 层抛出的 `MarqoApiError`，不会返回半可用的门面。

### 第七步：create_index 与 delete_index 的委托链

`Client.create_index` 把七个参数打包成 `Index.create` 的 `neural_settings`（`text_preprocessing` 的 `split_method` 固定为 `"sentence"`，`split_length` / `split_overlap` 来自 `sentences_per_chunk` / `sentence_overlap`）；`Index.create` 再调 `neural_search.create_vector_index`，后者拼好 `knn: True`、`ef_search: 100`、`number_of_shards: 5` 的设置，经 `_autofill_neural_settings` 补全后 `HttpRequests(config).put(path=index_name)`，并写 `index_info_cache`。`Client.delete_index` 直接调 `neural_search.delete_index`，`Index.delete` 也调它；该函数发 `HttpRequests(config).delete(path=index_name)`，随后从缓存里删掉这一项。两条删除路径在此合流。

### 第八步：所有请求收口到 send_request

`HttpRequests.send_request` 是唯一的 HTTP 出口。它先校验 callable 属于 `ALLOWED_OPERATIONS`，再深拷贝 headers、按 body 类型决定 `data`，拼出 `config.url + '/' + path` 后发出；响应经 `__validate` 处理：`raise_for_status()` 抛 `HTTPError` 时转 `MarqoApiError`，空 content 返回原始 response，否则返回 `json()`。超时与连接错误分别转成 `MarqoTimeoutError` 与 `MarqoCommunicationError`，上层因此只面对 marqo 自己的错误类型。

### 第九步：建与删对缓存的一写一删

`create_vector_index` 在 PUT 成功之后才写 `get_cache()[index_name] = IndexInfo(...)`，写进去的 `properties` 来自请求体里那份 `mappings.properties` 的副本；如果 PUT 失败，缓存不会变化。`delete_index` 则是先 DELETE、再从缓存里 `del`，而且用 `if index_name in get_cache()` 先判存在，避免 KeyError。两者对全局字典的操作是对称的，但都不加锁，因此两个线程同时建删同一个索引时，最后的缓存状态取决于谁先写、谁后删，源码里没有任何一致性保证。

<figure class="wiki-viz" data-viz="marqo-client-punkt-init-seq" data-kind="sequence-diagram" data-title="构造期时序：punkt 检查、URL 与 Config、缓存预热的两次 GET、以及最后的集群设置 PUT"></figure>

## 一次操作里数据怎么变

拿 `Client("http://localhost:9200")`、`main_user` / `main_password` 都传上、集群里已有 `a`、`b` 两个神经索引和一个非神经索引 `sys` 走一遍构造，只看五个观察点。

| 步 | 动作 | `url` | `index_info_cache` | 集群设置 | 网络 |
|---|---|---|---|---|---|
| 0 | 调用构造 | — | 空（模块级） | 未改 | — |
| 1 | `_ensure_nltk_setup` | — | 空 | 未改 | 可能下载 punkt |
| 2 | 凭证嵌入 | `http://user:pass@localhost:9200` | 空 | 未改 | 无 |
| 3 | `Config` / `HttpRequests` | 同上 | 空 | 未改 | 无 |
| 4 | `populate_cache` | 同上 | `a`、`b` 两项；`sys` 被跳过 | 未改 | GET `_aliases` + 3 次 GET `_mapping` |
| 5 | 关自动建索引 | 同上 | 不变 | `auto_create_index="false"` | PUT `_cluster/settings` |

第 4 步的 `sys` 值得单独看：`backend.get_index_info` GET 它的 mapping 后发现 `_meta` 里没有 `model` 或 `neural_settings`，抛 `MarqoNonNeuralIndexError`，`populate_cache` 直接 `pass`，于是缓存里只有 `a` 和 `b`。第 5 步之所以执行，是因为 URL 含 `localhost` 而不含 `s2search.io`，`cluster_is_s2search` 保持 `False`。

把第 4 步拆开更能体会"构造期做了多少事"：`get_cluster_indices` 只发一次 GET `_aliases`，返回的键集合减去 `.opendistro_security` 这一个固定名字；假设里面有 `a`、`b`、`sys` 三个索引，接下来就有三次串行的 GET `{name}/_mapping`，一次一个，没有并发。每个 mapping 回来后都要过一遍 `_meta`、`model`、`neural_settings` 三层校验，任何一个缺失就跳到下一个索引。于是"构造一个客户端"在这套场景里总共发了五次请求：一次 `_aliases`、三次 `_mapping`、一次 `_cluster/settings`，外加一次不一定发生的 punkt 下载。索引数量越多，构造越慢，而且这段等待完全发生在用户写下 `Client(...)` 的那一行上，代码里看不出任何循环。

另一个容易被忽略的点是第 2 步的凭证嵌入只改了 `self.url`，`main_user` 与 `main_password` 仍明文存在实例字段里；后续所有请求都带着嵌凭证的 URL 发出，`HttpRequests.headers` 却始终是空字典——marqo 没有用 Authorization 头，而是把账号密码写进了 URL 本身。

<figure class="wiki-viz" data-viz="marqo-client-punkt-index-branch" data-kind="flow-chart" data-title="index() 与 get_index() 的分叉：一个只造门面，一个先 GET 验证再返回"></figure>

### 两次拿到 Index 门面的差异

`c.index("a")` 创建门面后立刻返回，`Index.__init__` 里只新建 `HttpRequests`、把 `_maybe_datetime(None)` 算成 `None`，不发请求；即便集群里没有 `a`，这行也不会报错，因为门面层完全没有"存在性"这个概念，它只是一组路由前缀加上一个 `Config` 的引用。`c.get_index("a")` 会多一次 `self.http.get(path="a")`；这个 GET 走的仍是 `config.url + '/' + path`，`verify` 由 `cluster_is_remote` 决定，超时则由 `Config.timeout`（这里是 `None`，即不设超时）决定。若 `a` 不存在，`raise_for_status()` 抛 `HTTPError`，被 `__validate` 转成 `MarqoApiError`，门面不会返回。注意这一步发生在门面已经构造出来之后——`ix` 这个对象在内存里短暂存在过，只是因为验证失败而被丢掉，不会被调用方拿到。两者拿到的 `Index` 对象字段完全相同，差别只在"创建之前有没有问过集群"。

## 关键取舍

### 取舍一：构造期做副作用，而不是懒加载

把 punkt 下载、缓存预热、集群设置都塞进 `__init__`，好处是用户拿到 Client 后所有门面操作都"已经就绪"，不必在每个方法里检查依赖。代价是构造不再是廉价的本地操作：它可能联网、可能下载数据、可能因为一个索引 mapping 异常而整体失败。源码选择了"构造即就绪"，把等待集中在第一行，而不是分散到每次搜索。

### 取舍二：门面对象与存在性验证分成两个入口

`index()` 不验证、`get_index()` 先 GET，让"离线拿一个引用"和"确认索引存在"成为两种明确意图。好处是可以先构造门面、稍后再建索引，不必把对象创建和集群状态绑死。代价是两个 API 名字相近、行为不同，新手容易以为 `index()` 也会验证，直到后续请求报 404 才发现。

### 取舍三：元数据缓存放在模块级，而不是实例级

`index_info_cache` 是模块级字典，所有 Client 共享。好处是多个客户端实例不必各自拉一遍 mapping，建索引后写一次缓存所有实例都看得见。代价是状态越过了对象边界：一个实例 `delete_index` 会删掉另一个实例的缓存项，测试之间若不调 `empty_cache()` 会互相污染，并发写入也没有锁保护。

### 取舍四：集群类型靠 URL 子串，而不是探测请求

`set_url` 用 `s2search.io` 子串判断是否 s2search，用 `localhost`/`0.0.0.0` 判断远端。好处是零请求、构造快。代价是自定义域名、内网别名、带端口的写法都会让判断失真：一个部署在内网但域名不含 `s2search.io` 的 s2search 集群同样会被关掉自动建索引，而 `cluster_is_remote=True` 又会打开 TLS 校验。

## 边界与常见误解

**误解一：以为 `_maybe_patch_auto_create` 是构造期调用的函数。** 磁盘版本里没有这个名字。真实函数叫 `_turn_off_auto_create_index`，它发 PUT 到 `_cluster/settings`，把 `action.auto_create_index` 设为字符串 `"false"`。

**误解二：以为构造期会"探测集群类型"。** 没有任何探测请求。`cluster_is_s2search` 只是 `Config.set_url` 对 URL 做小写后判断子串 `s2search.io` 的结果；`cluster_is_remote` 同理，只判断 `localhost` 与 `0.0.0.0`。

**误解三：以为 `_ensure_nltk_setup` 会兜住下载失败。** 它只 `try` 了 `nltk.data.find`，`except LookupError` 里直接 `nltk.download('punkt')`；download 抛出的异常不在这里处理，返回值也不检查，且没有指定缓存目录。

**误解四：以为 `index()` 会验证索引是否存在。** 它只 `return Index(self.config, index_name=index_name)`，零请求；`None` 才抛普通 `Exception`。真正先 GET 验证的是 `get_index()`。

**误解五：以为两个删除入口走两条路径。** `Client.delete_index` 与 `Index.delete` 都调 `neural_search.delete_index`，后者发 `HttpRequests(config).delete(path=index_name)` 并从模块级缓存删项，行为完全一致。

**误解六：以为每个 Client 有自己的索引元数据缓存。** `index_info_cache` 定义在 `index_meta_cache` 模块里，是全局单例；`empty_cache()` 用 `global` 重置它，多个实例与多轮测试会互相影响。

**误解七：以为 `Config` 有 `paths` 属性。** 磁盘版本的 `Config` 没有定义 `paths`，但 `Client.get_version` 引用了 `self.config.paths.version`——这条路径会抛 `AttributeError`，是未覆盖到的死代码。

**误解八：以为 `OPERATION_MAPPING` 在请求里被用到。** 它定义在 `_httprequests.py` 里却没被 `send_request` 引用；真正生效的是 `ALLOWED_OPERATIONS` 集合校验，方法以 callable 形式直接传入。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/client.py` | `Client` | 构造期六步副作用；`index()` / `get_index()` / `create_index()` / `delete_index()` 入口 |
| `src/marqo/client.py` | `_ensure_nltk_setup` | `nltk.data.find` + `except LookupError` 下 `nltk.download('punkt')` |
| `src/marqo/client.py` | `_turn_off_auto_create_index` | PUT `_cluster/settings`，设 `action.auto_create_index="false"` |
| `src/marqo/config.py` | `Config` | 六个字段；`cluster_is_remote` / `cluster_is_s2search` 的初值 |
| `src/marqo/config.py` | `set_url` | URL 小写子串判断，推断两个布尔标志 |
| `src/marqo/index.py` | `Index` | 门面对象；`__init__` 新建自己的 `HttpRequests` |
| `src/marqo/index.py` | `create` | 打包 `neural_settings` 并调 `create_vector_index` |
| `src/marqo/index.py` | `delete` | 与 `Client.delete_index` 共用 `neural_search.delete_index` |
| `src/marqo/_httprequests.py` | `HttpRequests` | `send_request` 与四个便捷方法；`ALLOWED_OPERATIONS` 校验 |
| `src/marqo/neural_search/neural_search.py` | `create_vector_index` | 拼索引设置、PUT 索引名、写 `index_info_cache` |
| `src/marqo/neural_search/neural_search.py` | `delete_index` | DELETE 索引名并删缓存项，两个入口的合流点 |
| `src/marqo/neural_search/index_meta_cache.py` | `populate_cache` | 预热全局字典，跳过非神经索引 |
| `src/marqo/neural_search/index_meta_cache.py` | `get_index_info` | 校验 mapping 里的 `_meta` / `model` / `neural_settings` |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`Client`、`Index`、`neural_search` 三层的源码出处，以及 Python SDK 的公开 API 说明。
- [NLTK 数据安装文档](https://www.nltk.org/data.html)：`nltk.data.find` 的搜索路径与 `nltk.download` 的缓存位置，解释构造期 punkt 检查为什么可能触发下载。
- [OpenSearch 索引创建文档](https://opensearch.org/docs/latest/im-plugin/index/)：`create_vector_index` 里 `knn`、`number_of_shards`、`refresh_interval` 等设置对应的集群侧语义。

## 与主核 / AI 的关系

主核的客户端层同样讲究"门面轻、执行重"，但把存在性验证与对象创建合成一步，也没有构造期下载数据的先例。对照这一页，五条工程启示：

1. **构造函数的副作用要显式成文。** `Client.__init__` 会下载数据、发两次 GET、改一次集群设置，用户从签名上看不出来。给 agent 生成这类入口时，应在 docstring 里写清"构造会联网并修改集群状态"，否则会被当成廉价对象滥用。
2. **名字相近的入口必须语义分离。** `index()` 与 `get_index()` 只差一个前缀，一个零请求、一个先 GET。接口设计时应让"是否有副作用"体现在名字或返回类型上，而不是靠文档解释。
3. **模块级缓存要标注生命周期。** `index_info_cache` 跨越实例边界，多个 Client 与多轮测试共享它。凡是全局可变状态，都要在注释里写明"谁在什么时候清它"，并提供 `empty_cache()` 这样的显式重置入口。
4. **配置推断不要伪装成探测。** `cluster_is_s2search` 由 URL 子串得出，却被当作集群事实来用。给 agent 写配置层时，推断出的布尔应命名为"猜测"或提供覆盖参数，避免下游把猜测当真相。
5. **死代码是事实错误的高发区。** `config.paths` 不存在却被 `get_version` 引用，`OPERATION_MAPPING` 定义了却没人用。自审时逐条 grep 反引号里的标识符，能挡住这类"看起来合理但磁盘上没有"的叙述。
