---
project: marqo
feature: meta-cache-runtime
title: 进程内索引元数据缓存：命中、补拉与后台刷新
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [index_info_cache, get_index_info, get_cache, refresh_index, populate_cache, empty_cache]
  - path: src/marqo/neural_search/backend.py
    symbols: [get_index_info, get_cluster_indices, get_cache]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [search, create_vector_index, add_documents, delete_index, get_cache, get_index_info]
  - path: src/marqo/client.py
    symbols: [Client, populate_cache]
  - path: src/marqo/errors.py
    symbols: [MarqoNonNeuralIndexError, MarqoError]
  - path: src/marqo/neural_search/constants.py
    symbols: [INDEX_NAMES_TO_IGNORE]
---

# 进程内索引元数据缓存：命中、补拉与后台刷新

## 先讲个场景

你起了两个 Python 进程，连的是同一个 OpenSearch 集群。第一个进程写了带 `title` 字段的文档，第二个进程马上按 `title` 做向量检索，却拿到空结果。你去集群上翻 `_mapping`，`__vector_title` 明明已经在 `__chunks.properties` 里了。问题不在集群，而在第二个进程自己的内存：它持有一份旧的 `IndexInfo`，里面还没有那条向量列。

这份内存就是 `index_info_cache`——一个模块级的裸字典，键是索引名，值是 `IndexInfo`。`Client` 构造时调 `populate_cache` 把集群里能用的索引一次性拉进来；`search` 每次先看缓存在不在，不在就同步补拉一次，然后另起一个后台线程刷新；`add_documents` 与 `create_vector_index` 会顺手把新记录写进这个字典；`delete_index` 则会把键删掉。所有写路径、读路径都绕着这一个字典转。

于是三个问题自然浮现。第一，为什么同一时刻两个进程看到的字段集可以不一样？第二，为什么首次检索比后续检索慢一点，而这个慢只发生一次？第三，启动 `Client` 时如果集群里混着一个普通索引（不是神经索引），为什么不会整个启动流程炸掉？这一页把 `get_index_info`、`refresh_index`、`populate_cache`、`empty_cache` 以及它们和 `backend.get_index_info` 的分工讲透，也把"缓存是加速手段而不是一致性保证"这句话落到具体的代码行上。

## 一句话职责

`index_meta_cache` 是客户端进程内的 `{index_name: IndexInfo}` 字典：读路径先查它、未命中才向集群补拉并回填，写路径构造新 `IndexInfo` 覆盖它，`populate_cache` 在 `Client` 构造期遍历集群预热它，`refresh_index` 在检索期被后台线程调用刷新它——全部状态都存在一个模块级变量里，进程之间互不可见。

## 机制是什么

### 一个模块级字典就是全部状态

`index_meta_cache.py` 的第一行 docstring 就把自己定性成 "a client index-IndexInfo cache" 和 "a band-aid solution"——创可贴式方案。它没有锁、没有过期时间、没有版本号，只有一个 `index_info_cache = dict()`。`get_cache()` 把这个字典原样返回，所有调用方拿到的是同一个可变对象，而不是副本。

这意味着两件事。其一，任何持有 `get_cache()` 返回值的代码都能直接改缓存——`create_vector_index` 写 `get_cache()[index_name] = IndexInfo(...)`，`add_customer_field_properties` 也写同一处，`delete_index` 用 `del get_cache()[index_name]` 删键。其二，`empty_cache()` 用 `global index_info_cache` 重新绑定一个新字典，而不是清空原字典：之前拿到旧引用的调用方会继续看到一个不再被模块使用的空壳。测试里反复调 `empty_cache()` 来做隔离，正是利用"重新绑定"这个语义。

### 三层数据位置：真值在集群，加速在进程

缓存的"真值"是集群里每个索引的 `_mapping` 响应。`backend.get_index_info` 发 `GET {index_name}/_mapping`，从 `res[index]["mappings"]` 里拆出 `_meta.model`、`_meta.neural_settings` 与 `properties`，构造 `IndexInfo`。这一步是一次真实 HTTP 往返。缓存的作用就是把这条往返的结果留在进程内存里，让后续调用不再重复发。

于是数据分成三层：调用方（`search`、`add_documents` 等）在最上层，中间是本进程的 `index_info_cache`，底层是集群 `_mapping`。读的时候先查中间层，命中就返回，未命中才下探底层并回填；写的时候新值先落在中间层，集群侧要另发请求才同步。三层之间没有任何自动一致性协议——这也是多进程看到不同字段集的根本原因。

### 三条写入口，一条删除口

缓存记录只在四个地方被改动：`create_vector_index` 建完索引后写入一条带 properties 副本的 `IndexInfo`；`backend.get_index_info` 反解 `_mapping` 成功后写一条；`index_meta_cache.refresh_index` 从集群回读后覆盖一条；`backend.add_customer_field_properties` 合并新字段后重建一条。删除口只有一个：`neural_search.delete_index` 在 HTTP 删除成功后 `del get_cache()[index_name]`。

四条写入口都采用"构造新 `IndexInfo` 再覆盖"的方式，没有一处修改现有记录的字段——这与 `IndexInfo` 是 `NamedTuple`、字段绑定不可变直接对应。覆盖是原子的（一次字典赋值），所以不存在"半更新"的缓存条目。代价是每次更新都要复制 `properties`、可能还要 `neural_settings.copy()`。

### 读路径的两种未命中处理

`index_meta_cache.get_index_info` 处理的是"通用"未命中：键不在就调 `backend.get_index_info` 补拉、回填、返回。这条路径是同步的，调用方会等 HTTP 回来。`neural_search.search` 里的处理更讲究：它先检查 `if index_name not in index_meta_cache.get_cache()`，缺失时用 `backend.get_index_info` 同步补拉一次，**然后无论命中与否**都起一个 `threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))` 并 `start()`，让后台线程再拉一次并覆盖。

为什么命中了还要刷新？因为缓存可能陈旧——别的进程刚加了字段，本进程还不知道。`search` 的策略是"先用当前缓存把这次查询跑完，同时后台去更新缓存，下次查询就能用上新字段"。模块顶部的注释把这种行为的后果写得很清楚：首次检索某个别的进程新增的字段时，词法检索与向量检索表现不同——向量检索会因为缓存里没有那条向量列而返回空结果。

### 预热：populate_cache 与它的吞异常分支

`Client.__init__` 在构造期调用 `index_meta_cache.populate_cache(config=self.config)`。这个函数先调 `backend.get_cluster_indices` 拿到集群所有索引名（`GET _aliases` 的键集合，减去 `constants.INDEX_NAMES_TO_IGNORE` 里的 `.opendistro_security`），然后逐个尝试 `backend.get_index_info`，成功就写进 `index_info_cache[ix_name]`。

关键在异常分支：`except errors.MarqoNonNeuralIndexError as e: pass`。集群里如果有普通索引，它的 `_mapping` 里没有 `_meta.model` 或 `_meta.neural_settings`，`backend.get_index_info` 会抛 `MarqoNonNeuralIndexError`；`populate_cache` 把这类异常吞掉，跳过这个索引继续下一个。其它异常（连接失败、超时等）不匹配这个 `except`，照常向上抛——所以启动不会因为"混了个普通索引"失败，但会因为"集群连不上"失败。

<figure class="wiki-viz" data-viz="marqo-meta-cache-runtime-hierarchy" data-kind="cache-hierarchy" data-title="调用方、进程内字典与集群 _mapping 的三层数据位置"></figure>

## 数据结构长什么样

### index_info_cache 的形状

```python
index_info_cache = {
    "my_index": IndexInfo(
        model_name="hf/all_datasets_v4_MiniLM-L6",
        properties={...},          # _mapping 里的 mappings.properties 原样
        neural_settings={...},     # _meta.neural_settings 原样
    ),
    # ... 每个索引一条
}
```

它没有嵌套层级，只有一层索引名到记录的映射。值 `IndexInfo` 是三字段 `NamedTuple`：`model_name` 是字符串，`properties` 是字典，`neural_settings` 是字典。`get_cache()` 返回的就是这个字典本身。

### 五个函数的职责边界

`index_info_cache` 不是函数而是状态本身，围绕它一共有五个操作函数，各自处在不同调用者的路径上。读侧的两个容易混：`get_cache()` 只把字典交出来，不判断任何东西；`get_index_info()` 才是"查—补—回填"的读封装，它内部用 `in` 判断命中，缺了就下探 `backend.get_index_info`。写侧的四个也不会互相调用：`refresh_index` 从集群拉回整条新记录覆盖，`populate_cache` 在构造期一个索引一个索引地写，`create_vector_index` 与 `backend.add_customer_field_properties` 则在各自路径上构造新 `IndexInfo` 写回。删除只有 `delete_index` 一处。这些写入口之间没有统一的"更新缓存"函数，每处都自己写 `get_cache()[index_name] = ...`。

| 函数 | 所在文件 | 触发者 | 未命中/异常时做什么 | 是否写缓存 |
|---|---|---|---|---|
| `index_info_cache` | `index_meta_cache.py` | — | 是状态本身，不是函数 | — |
| `get_cache` | `index_meta_cache.py` | 所有写路径与 `search` | 原样返回字典 | 否 |
| `get_index_info` | `index_meta_cache.py` | 通用读路径 | 同步调 `backend.get_index_info` 补拉 | 是（回填） |
| `refresh_index` | `index_meta_cache.py` | `search` 的后台线程 | 直接从集群拉，不看命中 | 是（覆盖） |
| `populate_cache` | `index_meta_cache.py` | `Client.__init__` | 吞 `MarqoNonNeuralIndexError` | 是（逐索引写） |
| `empty_cache` | `index_meta_cache.py` | 测试 | 重新绑定一个空字典 | 是（整体替换） |

### 与 backend.get_index_info 的分工

`index_meta_cache.get_index_info` 是带缓存的读包装：查字典，未命中才下探。`backend.get_index_info` 是真正发 HTTP 并反解的函数，它自己也会写一次缓存（`get_cache()[index_name] = index_info`）。两者同名但语义不同——前者是"给我这个索引的信息，从缓存或集群都行"，后者是"去集群把这个索引的信息读回来并顺便更新缓存"。`search` 里的两条路径都直接调 `backend.get_index_info` 而不是 `index_meta_cache.get_index_info`，原因是它要严格控制"同步补拉只做一次、刷新走后台线程"的时序。

### 一个索引名在缓存里的生命周期

| 时刻 | 事件 | 缓存里的键 |
|---|---|---|
| `Client` 构造 | `populate_cache` 预热 | 神经索引被加入，普通索引被跳过 |
| 首次 `search` 未命中 | 同步补拉 | 加入该键 |
| 每次 `search` | 后台 `refresh_index` | 覆盖该键的值 |
| 写入新字段 | `add_customer_field_properties` | 覆盖该键的值（properties 合并） |
| 删索引 | `delete_index` | 删除该键 |
| 测试清理 | `empty_cache` | 整个字典被换掉 |

这张表说明一个事实：缓存条目没有"过期"概念，只有"被覆盖"或"被删除"。一个索引只要留在集群里，它的记录就会因为某次检索或写入被更新；如果再也没人访问，记录就永远停在最后一次写入时的状态。

### 谁真正持有这份字典

虽然字典定义在 `index_meta_cache.py` 里，但持有它引用的模块不止一个。`neural_search.py` 从 `index_meta_cache` 导入 `get_cache` 与 `get_index_info`，在 `create_vector_index`、`delete_index`、`search`、`_vector_text_search` 里直接读写；`backend.py` 导入 `get_cache`，在 `get_index_info` 末尾和 `add_customer_field_properties` 合并后写回。这些模块拿到的都是同一个裸字典对象，而不是各自的副本。因此"缓存里现在有什么"对所有调用者是一致的——但这份一致性只在单进程内成立。`client.py` 只在构造期调一次 `populate_cache`，之后不再持有缓存引用；`errors.py` 与 `constants.py` 则只是提供异常类型与忽略名单，不参与缓存读写。把这几条引用关系连起来看，就能理解为什么缓存没有"所有者"：它是模块级全局状态，任何 `import` 到它的代码都能读写。

<figure class="wiki-viz" data-viz="marqo-meta-cache-runtime-seq" data-kind="sequence-diagram" data-title="search 前缓存未命中的补拉与后台刷新时序"></figure>

## 怎么实现的

### 第一步：模块级字典与 global 重绑定

`index_meta_cache.py` 在模块顶层执行 `index_info_cache = dict()`。这是整个缓存机制的基础：没有类、没有实例、没有依赖注入，任何 `import marqo.neural_search.index_meta_cache` 的模块共享同一个字典对象。`empty_cache` 用 `global index_info_cache` 声明后赋新字典——注意这是"换引用"而非"清内容"，先前 `get_cache()` 拿到的旧引用不会随之变空，这一点在测试里要注意。

### 第二步：get_cache 返回裸引用

`def get_cache() -> Dict[str, IndexInfo]: return index_info_cache`。没有拷贝、没有只读视图。这个选择让所有写路径都能用 `get_cache()[index_name] = ...` 直接更新，也让 `backend.py` 能在自己的 `get_index_info` 末尾写 `get_cache()[index_name] = index_info`。代价是缓存的封装性为零——任何拿到引用的代码都能绕过约定的写入口改内容。

### 第三步：get_index_info 的查—补—回填

```python
if index_name in index_info_cache:
    return index_info_cache[index_name]
else:
    found_index_info = backend.get_index_info(config=config, index_name=index_name)
    index_info_cache[index_name] = found_index_info
    return index_info_cache[index_name]
```

逻辑只有四行：命中直接返回；未命中同步下探，把结果写进字典，再返回字典里的值。注意它不做任何"双重检查"或锁——如果两个线程同时未命中，会各发一次 HTTP、各写一次字典，最后写入者获胜。结果一致（都来自同一份 `_mapping`），但请求数翻倍。

### 第四步：search 的同步补拉只做一次

`search` 在参数校验之后、分发之前检查 `if index_name not in index_meta_cache.get_cache()`，缺失就 `backend.get_index_info(config=config, index_name=index_name)`。这里不调 `index_meta_cache.get_index_info`，因为后者虽然也只补一次，但 `search` 要把"补拉"和"刷新"拆成两条不同优先级的路径：补拉是同步的、必须在本轮查询前完成，否则 `_vector_text_search` 拿不到向量字段；刷新是异步的，只影响下一轮。

### 第五步：后台刷新线程不等

同步补拉之后，`search` 无条件构造 `threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))` 并 `start()`。它没有 `join()`——线程在后台跑，主查询继续走 `_vector_text_search` 或 `_lexical_search`。这意味着当前这次查询用的是"刷新前"的缓存快照：如果别人刚加了新字段，向量检索这次查不到，但下次就能查到。这正是模块注释里"首次检索"问题的来源。

### 第六步：refresh_index 的覆盖语义

```python
found_index_info = backend.get_index_info(config=config, index_name=index_name)
index_info_cache[index_name] = found_index_info
return found_index_info
```

`refresh_index` 不检查缓存命中——它总是发 HTTP。刷新完成后用新记录整体覆盖旧键，不做字段级合并。这保证缓存条目要么是旧的完整记录、要么是新的完整记录，不会出现"一半新一半旧"的状态。传入的 `config` 与 `index_name` 被打包成 `args` 元组交给线程，线程结束后自动回收。

### 第七步：populate_cache 的预热循环

`populate_cache` 先调 `backend.get_cluster_indices(config=config)`，它发 `GET _aliases`，把响应键做成 `set`，再减去 `constants.INDEX_NAMES_TO_IGNORE`（当前只有 `.opendistro_security`）。返回的是一个无序集合，所以预热顺序不确定——但因为每个索引各写各的键，顺序不影响结果。

循环体对每个索引名调 `backend.get_index_info`，成功写 `index_info_cache[ix_name] = found_index_info`。注意它用的是 `backend.get_index_info` 而不是 `index_meta_cache.get_index_info`：后者会先查缓存，预热时缓存本来就是空的，用哪个都一样，但直接调 backend 语义更直白——"每个索引都去集群拉一次"。

### 第八步：非神经索引异常被精确吞掉

循环体里唯一的异常分支是 `except errors.MarqoNonNeuralIndexError as e: pass`。`MarqoNonNeuralIndexError` 是 `marqo.errors` 里 `MarqoError` 的子类，专门表示"拿普通索引当神经索引用"。集群里的普通索引缺 `_meta.model` 或缺 `_meta.neural_settings`，`backend.get_index_info` 会按不同缺失位置抛出三种不同文案的同类型异常，这里统一吞掉。

这个 `except` 的精确度很重要：它只捕获这一个子类。`MarqoApiError`（HTTP 状态码错）、`MarqoCommunicationError`（连不上）、`MarqoTimeoutError`（超时）都是 `MarqoError` 的其它子类，不匹配，会向上抛。所以"集群里混着普通索引"不炸，"集群不可达"会炸——启动阶段的失败模式因此被分成两类。

### 第九步：create_vector_index 的建完即写

`create_vector_index` 发 `PUT {index_name}` 成功后，用 `vector_index_settings["mappings"]["properties"].copy()` 构造一条 `IndexInfo` 写进 `get_cache()[index_name]`。这是"新建索引"路径的即写：它不回读 `_mapping`，而是直接用请求体里的 properties 副本——因为请求体就是刚刚被集群接受的映射，内容一致。这样紧接着的写入不必再拉一次 `_mapping`。

### 第十步：add_documents 的写入与补拉交织

`add_documents` 开头调 `backend.get_index_info` 拿 `index_info`，如果抛 `MarqoApiError` 且状态码 404、消息含 `index_not_found_exception`，就先 `create_vector_index` 再重拉。注意 `backend.get_index_info` 成功时会写缓存，所以这条路径顺带完成回填。随后 `add_customer_field_properties` 合并新字段并覆盖缓存。一次写入里缓存可能被写两次：一次是 backend 反解，一次是字段合并。

### 第十一步：delete_index 的键删除

`delete_index` 发 HTTP `DELETE {index_name}` 后检查 `if index_name in get_cache()`，在就 `del get_cache()[index_name]`。删除缓存条目发生在 HTTP 成功之后——如果删除请求失败抛异常，缓存里的旧条目会留下，指向一个已经不存在的索引。下次 `search` 命中这个键就直接返回旧 `IndexInfo`，不会下探集群发现索引没了。

### 第十二步：缓存与 searchable_attributes 的实际后果

模块顶部注释把缓存陈旧带来的检索差异写得很具体：词法检索搜"一个存在但未缓存的字段"会返回好结果（因为词法查询直接打集群，字段本身在），但搜"所有字段"结果会差（未缓存字段不在字段列表里）；向量检索搜"存在但未缓存的字段"直接零结果（向量列名从缓存的 `get_vector_properties()` 里取，缓存没有就没这条查询）。这个差异只应在"别的用户刚加字段后的首次检索"出现，因为后台刷新线程随后会补上。

### 第十三步：没有锁与没有版本号的代价

整个模块没有 `threading.Lock`，没有版本号，也没有 TTL。多个 `search` 并发时，每个都会起一个刷新线程，同一索引可能被同时覆盖多次——结果相同但浪费 HTTP。`refresh_index` 与 `add_customer_field_properties` 并发时，后写者覆盖先写者：如果后台刷新拿到的是"加字段前"的 mapping，而写入刚合并了新字段，刷新覆盖后新字段会从缓存里消失，直到下一次写入或刷新。这是"最后写入者获胜"在没有版本控制时的典型表现。

### 第十四步：get_cluster_indices 为什么读 _aliases

`populate_cache` 拿索引名的入口是 `backend.get_cluster_indices`，它发 `GET _aliases`。这个接口返回的是"索引名与别名 → 别名详情"的字典，直接取 `res.keys()` 就得到集群里所有可寻址的名字，不必再逐个查 `_cat/indices`。返回后做一次集合差：`indices = set(res.keys()) - constants.INDEX_NAMES_TO_IGNORE`。忽略名单当前只有 `.opendistro_security`——OpenSearch 的安全插件索引，它不是 marqo 建的神经索引，拿去反解只会抛异常。结果是 `set`，所以预热遍历顺序不确定；但每个索引各写各的键，顺序不影响最终缓存内容。

### 第十五步：Client 构造期预热与关自动建索引的先后

`Client.__init__` 的顺序是：`_ensure_nltk_setup()` 准备分词器 → 拼 URL（可能带凭据）→ 建 `Config` → 建 `HttpRequests` → `populate_cache(config=self.config)` → 若 `not config.cluster_is_s2search` 则 `_turn_off_auto_create_index()`。预热被放在关自动建索引之前：先按当前集群状态把缓存填满，再改集群设置。反过来先关设置也不影响缓存内容，但 marqo 选择让"读集群"集中在"写集群设置"之前。这个顺序解释了为什么 `new Client(url)` 会卡几百毫秒——预热要对每个神经索引各发一次 `GET _mapping`，集群里索引越多，构造越慢。

### 第十六步：create_vector_index 的 properties 副本

`create_vector_index` 写缓存时用的是 `vector_index_settings["mappings"]["properties"].copy()`，而 `backend.get_index_info` 写缓存时用的是 `res[index]["mappings"]["properties"]` 原样引用。差别来自数据来源：前者是刚发出去的请求体，调用方还持有它，若缓存直接引用同一对象，后续有人改请求体变量就会污染缓存；复制一份能切断这层联系。后者的响应字典是函数内局部变量，返回后无人持有，引用它不会外泄。两条路径一个复制、一个引用，取舍不同但都避免了"外部改动传到缓存"。

### 第十七步：缓存路径上四类异常的触发点

把 `marqo.errors` 里的异常按触发层排开，缓存路径上的失败模式就清楚了：`MarqoApiError` 由 `HttpRequests.__validate` 在 HTTP 状态码非 2xx 时抛出，`add_documents` 用它的 404 与 "index_not_found_exception" 做兜底建索引；`MarqoTimeoutError` 与 `MarqoCommunicationError` 由 `send_request` 在网络超时与连接失败时抛出；`MarqoNonNeuralIndexError` 由 `backend.get_index_info` 在三道校验失败时抛出，被 `populate_cache` 精确吞掉。四类中只有最后一类是"业务判定失败"，其余三类都是传输层故障。这个分层让 `populate_cache` 可以只吞业务判定、保留传输故障的可见性。

### 第十八步：empty_cache 在测试里的隔离角色

`empty_cache` 用 `global index_info_cache` 重新绑定一个空字典，而不是原地清空。测试 `test_index_meta_cache` 与 `test_multiple_clients` 在每个用例 setUp 或关键断言前调它，把上一个用例留下的缓存整体换掉——这样不同用例之间不会互相污染。因为缓存是模块级全局状态，若不清空，前序用例写进去的 `IndexInfo` 会让后序用例"未命中补拉"的断言失效。重新绑定而非清空还有个副作用：任何提前拿到旧 `get_cache()` 引用的代码仍指向旧字典，测试里要确保没有这种跨用例持有。

### 第十九步：backend 内部的重复写缓存

`backend.get_index_info` 在自己末尾写 `get_cache()[index_name] = index_info`，而调用它的 `index_meta_cache.get_index_info` 在未命中分支又写一次 `index_info_cache[index_name] = found_index_info`。两条语句写的是同一个键、同一个 `IndexInfo` 对象，属于无害重复——它来自"backend 函数自己补缓存"与"上层包装也补缓存"两层职责的叠加。`refresh_index` 没有这个重复：它直接调 `backend.get_index_info` 并自己再写一次，同样写两遍但值相同。真正的更新入口因此有五个（backend 内部、通用读包装、刷新、预热、建索引），外加字段合并与删除，全部收敛到"整条替换键"这一个动作上。

### 第二十步：refresh_index 的 args 传参与线程边界

`search` 起线程时写的是 `threading.Thread(target=index_meta_cache.refresh_index, args=(config, index_name))`。`config` 与 `index_name` 被复制进 `args` 元组，在线程启动时按位置传给 `refresh_index`。这意味着主线程随后若改动 `config` 对象的字段（例如切设备），后台线程看到的仍是同一个 `Config` 引用——Python 传对象不深拷贝。不过 `refresh_index` 只读 `config.url`、`timeout`、`cluster_is_remote`，实际不会有写冲突。线程无返回值消费点，`refresh_index` 返回的 `found_index_info` 被丢弃，唯一有价值的产出是那次字典覆盖。若线程在 HTTP 阶段抛异常（例如集群恰好不可达），因为没有 `join()` 也没有回调，异常只会在后台线程里打印栈，主查询照常返回结果——刷新失败对调用方完全透明。这与"缓存是加速手段、不是一致性保证"的定位一致：刷新失败只让缓存暂时陈旧，不会让本次检索失败。

<figure class="wiki-viz" data-viz="marqo-meta-cache-runtime-swallow" data-kind="flow-chart" data-title="populate_cache 遇到非神经索引时吞异常的判定分支"></figure>

## 一次操作里数据怎么变

看一个具体序列：集群里已有 `my_index`，缓存初始为空，另一个进程刚给 `my_index` 加了 `title` 字段。

| 步 | 动作 | 本进程缓存 | HTTP 请求 |
|---|---|---|---|
| 0 | `Client` 构造 | 预热后含 `my_index`（旧记录，无 `title`） | `GET _aliases` + `GET my_index/_mapping` |
| 1 | 另一个进程写入 `title` | 仍是无 `title` 的旧记录 | 与本进程无关 |
| 2 | 本进程 `search` 命中缓存 | 旧记录被本次查询使用 | 无同步补拉 |
| 3 | `search` 起后台线程 | 旧记录暂时不变 | 后台 `GET my_index/_mapping` |
| 4 | 后台线程覆盖 | 新记录，含 `__vector_title` | 已完成 |
| 5 | 本进程再次 `search` | 命中新记录 | 无同步补拉，仍起后台刷新 |

第 2、3、4 步之间的窗口就是"首次检索看不到新字段"的时间来源。缓存没有失效通知机制，只能靠下次查询的后台刷新逐渐收敛。

### 未命中路径的对照

如果把第 0 步的预热跳过（比如手工 `empty_cache()`），第 2 步的 `search` 会走同步补拉：先 `backend.get_index_info` 拉回最新记录并回填，本轮查询就能用上新字段；随后照样起后台线程再拉一次。所以"未命中"反而比"命中但陈旧"更快看到新字段——这是反直觉但真实的行为。

### 删除后的残留

`delete_index` 成功后缓存键被删。但如果删除发生在别的进程，本进程缓存不会收到任何通知：键仍在，值还是旧 `IndexInfo`，`search` 命中后直接用它拼查询，打到一个已不存在的索引上，由集群侧报错。缓存的"删除"只在执行删除的那个进程里生效。

### 一次预热到检索的完整状态链

把"预热→写入→检索→删除"串成一条链，可以看到缓存条目怎么被一次次覆盖。构造 `Client` 后，`populate_cache` 把集群里每个神经索引各拉一次，字典里出现若干条 `IndexInfo`；本进程给某个索引写入 `title` 字段时，`add_customer_field_properties` 把新字段合进 `properties` 后重建整条记录覆盖；随后 `search` 命中缓存，用这条新记录里的 `__vector_title` 拼 nested k-NN 查询；若别的进程又加了 `content` 字段，本进程第一次检索还看不到它，后台 `refresh_index` 覆盖后第二次才看得到；最后 `delete_index` 把键删掉，字典回到没有这个索引的状态。整条链里没有一步是"通知"或"失效"，全靠调用方自己写入、自己刷新、自己删除。

### 稳态下的请求数量

稳态（缓存一直命中）下，一次 `search` 只发两类 HTTP：后台刷新线程的 `GET {index}/_mapping`，以及真正的向量或词法查询请求。缓存查询本身不发 HTTP。未命中时多一次同步 `GET {index}/_mapping`。一次 `add_documents` 里，若索引已存在且缓存有记录，则 `backend.get_index_info` 仍会发一次 `GET _mapping`（它不查缓存），加上合并字段后的 `PUT {index}/_mapping` 与 bulk 写请求——注意 `add_documents` 开头直接调 `backend.get_index_info` 而不是带缓存的 `index_meta_cache.get_index_info`，所以写入路径本身并不省这次映射读取。

## 关键取舍

### 取舍一：进程内字典而不是共享存储

模块 docstring 说未来可能挪到 redis 或随插件放进搜索库，但当前就是一个 Python 字典。好处是零依赖、零序列化、读取就是一次哈希查找。代价是多进程之间完全不共享状态，字段集更新靠各自后台刷新收敛——不同进程在同一时刻可能给出不同检索结果。

### 取舍二：用命名约定代替缓存失效协议

没有 TTL、没有集群变更通知、没有版本号。缓存更新只发生在几条明确的写入口和 `search` 的后台刷新里。这让实现极短（整个文件 80 行），但把一致性责任推给了调用时序：刚写完立刻查，靠的是写入口自己更新了本进程缓存；别的进程写完立刻查，只能等后台刷新。

### 取舍三：后台刷新不 join

`search` 起线程后不等待，本轮查询用旧快照。这是有意的延迟取舍——不让查询等一次 HTTP，代价是"首次检索"的语义不一致，并且模块顶部要专门写一段注释解释。如果选择同步刷新，就不会有这个问题，但每次检索都多一次串行往返。

### 取舍四：预热时吞掉非神经索引异常

`populate_cache` 只吞 `MarqoNonNeuralIndexError`，其它异常继续抛。这让"集群里既有神经索引又有普通索引"成为正常状态，同时保留"集群不可达"这类真故障的可观测性。代价是吞异常那条分支没有任何日志——被跳过的索引静默消失，运维无从得知集群里有多少普通索引。

## 边界与常见误解

**误解一：以为 `get_cache()` 返回的是副本。** 它返回模块级字典本身。任何拿到引用的代码改了里面的键，所有调用方立刻看到变化。

**误解二：以为 `empty_cache()` 清空的是原字典。** 它用 `global` 重新绑定一个新字典。之前 `get_cache()` 拿到的旧引用仍指向旧内容，不会变空。

**误解三：以为 `search` 每次都同步拉 `_mapping`。** 只有缓存未命中才同步补拉；命中时只起后台线程刷新，本轮查询用旧快照。

**误解四：以为后台刷新会阻塞当前查询。** 线程没有 `join()`，主查询与刷新并发。当前查询用的是刷新前的缓存。

**误解五：以为 `populate_cache` 会把集群里所有索引都放进缓存。** 它跳过抛 `MarqoNonNeuralIndexError` 的普通索引，并排除 `INDEX_NAMES_TO_IGNORE` 里的名字。

**误解六：以为 `populate_cache` 吞所有异常。** 它只捕获 `MarqoNonNeuralIndexError`，连接错误、超时、API 错误都会向上抛，启动会失败。

**误解七：以为缓存条目会过期。** 没有 TTL 也没有版本号。条目只在被覆盖或删除时变化，长期不访问的索引会一直停在最后一次写入的状态。

**误解八：以为删索引会通知所有进程。** 只有执行 `delete_index` 的那个进程删自己的缓存键；其它进程仍持有旧条目。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/neural_search/index_meta_cache.py` | `index_info_cache` | 模块级字典，缓存状态的全部载体 |
| `src/marqo/neural_search/index_meta_cache.py` | `get_cache` | 返回裸字典引用，所有写路径的入口 |
| `src/marqo/neural_search/index_meta_cache.py` | `get_index_info` | 查—补—回填的通用读路径 |
| `src/marqo/neural_search/index_meta_cache.py` | `refresh_index` | 后台刷新，无条件拉集群并覆盖 |
| `src/marqo/neural_search/index_meta_cache.py` | `populate_cache` | 构造期预热，吞非神经索引异常 |
| `src/marqo/neural_search/index_meta_cache.py` | `empty_cache` | 用 global 重新绑定空字典 |
| `src/marqo/neural_search/backend.py` | `get_index_info` | 真正发 `GET _mapping` 并反解的函数 |
| `src/marqo/neural_search/backend.py` | `get_cluster_indices` | `GET _aliases` 减去忽略名单 |
| `src/marqo/neural_search/neural_search.py` | `search` | 未命中同步补拉 + 后台刷新线程 |
| `src/marqo/neural_search/neural_search.py` | `delete_index` | HTTP 删除后删缓存键 |
| `src/marqo/client.py` | `Client` | 构造期调用 `populate_cache` |
| `src/marqo/errors.py` | `MarqoNonNeuralIndexError` | 预热时被吞掉的异常类型 |
| `src/marqo/neural_search/constants.py` | `INDEX_NAMES_TO_IGNORE` | 预热时排除的索引名集合 |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`index_meta_cache.py` 与 `backend.py` 的源码出处，本页所有符号的来源。
- [Python threading 文档](https://docs.python.org/3/library/threading.html)：`Thread.start()` 不带 `join()` 的异步语义，对应 `search` 的后台刷新。
- [OpenSearch 映射文档](https://opensearch.org/docs/latest/field-types/mappings/)：`_mapping` 响应的结构，说明缓存真值的来源。

## 与主核 / AI 的关系

主核把目录元数据放进可查询的系统表，并且有明确的失效与事务边界。对照这一页，四条工程启示值得记下：

1. **进程内缓存必须声明一致性语义。** `index_meta_cache` 没有 TTL、没有版本、没有失效通知，靠后台刷新收敛。给 agent 提供"当前有哪些字段"这类查询时，要么同步刷新，要么在接口上写明它是近似视图，否则调用方会把它当成强一致真值。

2. **吞异常要精确到类型。** `populate_cache` 只吞 `MarqoNonNeuralIndexError`，保住了"集群不可达"的可见性。宽泛地 `except Exception: pass` 会把真故障一起埋掉。

3. **共享可变状态等于没有封装。** `get_cache()` 返回裸字典，任何模块都能绕过约定写入口改它。给 agent 设计状态容器时，至少要有受控的读写接口，否则一致性靠"大家都守规矩"是守不住的。

4. **"最后写入者获胜"需要版本号约束。** 后台刷新与字段合并并发覆盖同一条记录，没有版本号就无法判断哪条更新。多写者场景下，缓存条目应带版本号或时间戳，让旧写入不能覆盖新状态。
