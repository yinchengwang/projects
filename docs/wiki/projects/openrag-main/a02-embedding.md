---
project: openrag_main
feature: embedding
title: embedding 空间发现与逐模型向量
page_type: feature
schema_version: 2
refs:
  - path: src/services/search_service.py
    symbols: [_discover_embedding_spaces, _search, _embed_uncached, MAX_EMBED_RETRIES, EMBEDDING_SPACE_PAGE_SIZE]
  - path: src/utils/embedding_fields.py
    symbols: [EmbeddingSpace, get_embedding_space_id, build_embedding_space_aggregation, embedding_spaces_from_aggregation, embedding_space_after_keys, get_embedding_field_name, normalize_model_name]
  - path: src/services/search_cache.py
    symbols: [SPACES_CACHE, QUERY_EMBEDDING_CACHE, SingleflightTTLCache, fingerprint, normalize_embedding_text, invalidate_corpus_caches]
  - path: src/services/llm_gateway.py
    symbols: [resolve_call, legacy_embedding_provider, INDEXED_EMBEDDING_SPACE_PREFIX, LEGACY_EMBEDDING_MODEL_PREFIX, LlmGatewayError]
  - path: src/services/document_index_writer.py
    symbols: [_embedding_space_id, _build_chunk_document, index_chunks]
  - path: src/utils/embeddings.py
    symbols: [create_index_body]
---

# embedding 空间发现与逐模型向量

## 先讲个场景

一个知识库跑了两年。第一年用的是本机 Ollama 上的 `nomic-embed-text`，第二年上半年换成了 OpenAI 的 `text-embedding-3-small`，下半年又接了 IBM 的 `slate-125m-english-rtrvr`。三次换模型，**没有一次重灌过旧文档**——老文档带着自己那一代的向量留在索引里，新文档带着新模型的向量写进另一个字段。

于是这个索引现在同时存在三种向量：三种维度、三种语义、三个字段名。而搜索框只有一个，用户不会也不可能选「我要用哪个模型的语义去搜」。他输入一句话，系统必须自己搞清三件事：这批语料里到底有哪几种向量；每一种该怎么向 provider 要一份对应的查询向量；以及拿到向量之后，要打在哪个字段上。

更麻烦的是候选人数量不确定。用户可能刚在侧栏勾了「连接器 = Google Drive」，那这次搜索只该关心那批文档用过的模型；如果系统仍然按配置里的那一个模型去搜，就会拿一个「这批文档从来没有过」的向量去打 kNN，结果恒为零。反过来，如果什么都不勾、全库搜，那就该把三个空间都算上，并为三个空间各付一次 provider 调用。

还有第三种情况：库是空的。开发环境刚起来、还没灌任何文档，聚合出来的空间列表是空的。这时候搜索不能报错，也不能白等——它得退回配置里声明的那一个模型，让整条链路先跑起来。

这三种情况共用一个入口，就是这一页要讲的机制：**先发现语料里真实存在的 embedding 空间，再为每个空间各生成一份查询向量**。它把「配置说该用什么模型」和「索引里实际有什么向量」这两件事拆开了，后者才是搜索真正依赖的事实。

## 一句话职责

`_discover_embedding_spaces` 用两趟分页的 composite 聚合，把**当前过滤范围内真实存在的向量空间**读成一个 `EmbeddingSpace` 列表；每个空间带三个不同用途的标识（`space_id` 展示与缓存、`route_model` 交给网关路由、`field_identity` 拼 OpenSearch 字段名），随后 `_search` 按 `route_model` 并发生成查询向量、按 `field_identity` 落到各自的 `knn_vector` 字段上，单个空间失败只丢这一路。

## 机制是什么

### 它解决什么

三个具体问题，每一个都能在代码里指到一段：

1. **让「换模型」不必「重灌库」**。写入侧把向量写进 `chunk_embedding_{normalized_model}` 这样按模型分命的字段，读侧就不需要「一个全局当前模型」这个概念。发现机制问的是「索引里有哪些字段被真正写过向量」，而不是「配置文件里现在写的是什么」。这两者不一致时（换模型后老文档还在），答案是前者。
2. **把「模型名」升级成「带 provider 的空间」**。同一个模型名 `text-embedding-3-small` 可以在 OpenAI 官方端点、在 Azure 上、在某个自建兼容网关上各有一份语义略有差异的向量。只按模型名找空间，会把三份向量当成一份。所以 `space_id` 是 `provider:model` 的形式，provider 先小写再拼，缺任一半直接抛错而不是猜。
3. **让「发现的范围」等于「检索的范围」**。聚合适配的就是这次搜索的 `filter_clauses`：用户筛了某个连接器，聚合看到的 bucket 就只来自那批文档，于是系统不会为一个当前范围里根本没有的空间白付一次 provider 调用。这一点和 facet、kNN 内过滤共用同一份子句列表，三个消费者看到的是同一批语料。

### 它不解决什么

五条边界，读代码时最容易高估它：

- **不校验维度**。发现阶段只读 `embedding_space_id` / `embedding_model` 的取值，不读 `embedding_dimensions`，也不比对向量长度。维度由写入侧保证（`index_chunks` 在 bulk 之前就拒绝维度不一致的批次），读侧假定「字段里的向量长度和字段声明一致」。
- **不检查凭据是否还在**。provider 的 key 被撤掉、模型被下线，这些都不在发现阶段暴露。发现只回答「文档里有这个空间的向量」，能不能算出来是下一步的事，失败会被记进 `failed_models`。
- **不做 reindex、不合并空间**。两个空间并存就意味着每次搜索两份查询向量、两份 kNN 子句，长期如此只会越来越慢。代码里没有「把老空间迁移到新模型」的路径，那是运维动作。
- **不发现「字段存在但没有文档」的空间**。聚合统计的是有文档的 bucket，一个刚建好 mapping 但还没灌数据的字段不会出现在结果里——这正是「空库退回配置模型」那条兜底存在的理由。
- **不保证结果顺序与缓存命中**。顺序由 composite 的 key 排序决定，是稳定的；但 `SPACES_CACHE` 只有 60 秒 TTL，任何一次 bulk 写入结束都会把它整片清掉，所以「同一句话连续搜两次」未必都命中缓存。

### 上下游是谁

- **上游**是 `_search`：它先把过滤字典翻译成子句列表（`_build_search_filter_clauses`），再按结果面追加 `record_kind` 排除、按需追加样本数据排除，然后用 `(user_id, fingerprint(filter_clauses))` 作为缓存键去问 `SPACES_CACHE`。**过滤子句在这里不只是查询条件，它还是发现范围的边界和缓存键的组成部分。**
- **下游**有两个：`gateway_embeddings` 拿着 `route_model` 去解析 `space:` / `legacy:` 前缀并找到真实 provider 与凭据；`get_embedding_field_name` 拿着 `field_identity` 拼出 `chunk_embedding_*` 字段名，kNN 子句就打在这个字段上。
- **邻居**是 `provider_health` 里的 `_indexed_spaces`：它复用同一个聚合构造函数，但只开 qualified 通道（`include_legacy=False`）、页数上限 10 页、并且要求 `allow_partial_search_results=false`——健康检查宁可读不到，也不要读到一个被失败分片削薄的桶列表。同一份聚合形状，两种消费口径。

<figure class="wiki-viz" data-viz="openrag-space-discovery-paging" data-kind="sequence-diagram" data-title="过滤条件到 composite 聚合分页的往返：qualified 一趟、legacy 一趟，各自翻到 after_key 不再前进"></figure>

## 数据结构长什么样

### EmbeddingSpace 的四个字段

`EmbeddingSpace` 是一个 `frozen` 的 dataclass，只有四个字段，但其中三个是「同一个空间在不同场合的三种名字」，混用会立刻出错：

| 字段 | qualified 空间的取值 | legacy 空间的取值 | 谁消费它 |
|---|---|---|---|
| `space_id` | `openai:text-embedding-3-small` | `legacy:nomic-embed-text` | 日志、trace、`failed_models`、前端展示 |
| `route_model` | `space:openai:text-embedding-3-small` | `legacy:nomic-embed-text` | 传给 `gateway_embeddings` 的 `model`，也进查询向量缓存键 |
| `field_identity` | `openai:text-embedding-3-small` | `nomic-embed-text` | 经 `get_embedding_field_name` 拼出向量字段名 |
| `legacy` | `False` | `True` | 标记这条是「文档里没有 provider 记录」的历史空间 |

三者的区别不是命名癖好，是信息量的区别。`space_id` 必须唯一标识一个空间，所以 legacy 空间得加 `legacy:` 前缀才能和「恰好也叫 `nomic-embed-text` 的 provider」区分开；`route_model` 必须能被网关解析，所以有前缀；`field_identity` 必须能被还原成**写入时用的那个字段名**，所以对 qualified 空间它保留冒号（后面 `normalize_model_name` 会把冒号翻成下划线），对 legacy 空间它就是裸模型名——因为历史文档写字段时确实只用了模型名。

**字段名这一列的差异是整页最要紧的一处**：qualified 空间的字段是 `chunk_embedding_openai_text_embedding_3_small`，legacy 空间的是 `chunk_embedding_nomic_embed_text`。两者不能互相替代，也不是「同一个字段的两个别名」。

### 两路 composite 聚合

`build_embedding_space_aggregation` 负责拼聚合体，它一次最多开两路：

```json
{
  "embedding_spaces":        {"composite": {"size": 100,
    "sources": [{"space_id": {"terms": {"field": "embedding_space_id"}}}]}},
  "legacy_embedding_models": {"composite": {"size": 100,
    "sources": [{"model": {"terms": {"field": "embedding_model"}}}]}}
}
```

两路各自可以带 `after` 游标，分别来自上一次响应的 `after_key`。之所以用 `composite` 而不是普通 `terms`，是因为它自带稳定游标：`size` 只决定这一页多少桶，`after_key` 决定下一页从哪继续，桶数超过一页时不会漏也不会重。

注意调用方 `_discover_embedding_spaces` 的做法：它**每趟只开一路**（`include_qualified=not legacy`、`include_legacy=legacy`），而不是一次开两路。原因是两路的翻页进度互不相干——如果塞进同一个请求体，就得处理「一路还有下一页、另一路已经到底」这种混合状态；分成两趟，每趟的循环条件就退化成「这趟的 `after_key` 还在不在前进」。代价是空库时也要发两个请求，收益是控制流简单到没有状态。

### 文档里那四个 keyword 字段

写入侧 `_build_chunk_document` 往每个 chunk 文档里写：

| 字段 | 类型 | 什么时候写 |
|---|---|---|
| `embedding_model` | `keyword` | 总是写 |
| `embedding_dimensions` | `integer` | 总是写 |
| `embedding_provider` | `keyword` | **只有 `context.embedding_provider` 非空时才写** |
| `embedding_space_id` | `keyword` | 同上，且值由 `_embedding_space_id` 决定 |

`_embedding_space_id` 的逻辑只有两行：`context.embedding_provider` 非空就返回 `provider:model`，否则返回裸 `model`。**这就是 legacy 通道能成立的全部依据**：历史文档没有 provider 字段，也就没有 `embedding_space_id` 字段，于是它们只可能出现在 `embedding_model` 那一路聚合里。

这也解释了 legacy 那趟查询里为什么多一个 `must_not`：

```json
{"bool": {"filter": [...], "must_not": [{"exists": {"field": "embedding_space_id"}}]}}
```

不加这一条，凡是有 `embedding_model` 字段的新文档也会在 legacy 那一路出现一次，同一个空间被算成两条（一条走 `space:` 路由、一条走 `legacy:` 路由）。`embedding_spaces_from_aggregation` 里虽然有 `seen` 集合去重，但它去的是 `space_id` 字符串，两个前缀不同、去不掉。所以去重必须发生在查询侧，靠 `must_not exists` 把两路的结果集在语义上划开。

### 字段名的拼装规则

`normalize_model_name` 把模型名压成合法字段后缀：先小写，把 `-`、`:`、`/`、`.` 四种分隔符统一换成下划线，其余非字母数字也换下划线，再折叠连续下划线、剪掉首尾。`get_embedding_field_name` 在前面加 `chunk_embedding_`。源码 docstring 自己给了三个例子：

| 输入 | 字段名 |
|---|---|
| `text-embedding-3-small` | `chunk_embedding_text_embedding_3_small` |
| `nomic-embed-text:latest` | `chunk_embedding_nomic_embed_text_latest` |
| `ibm/slate-125m-english-rtrvr` | `chunk_embedding_ibm_slate_125m_english_rtrvr` |

第二个例子顺带说明另一件事：Ollama 的模型名自带冒号（`nomic-embed-text:latest`），而 `space_id` 的分隔符也是冒号。这就是为什么 `split_embedding_space_id` 用的是 `partition` 而不是 `split`——取**第一个**冒号切开，后面的冒号原样留在模型名里。`get_embedding_space_id` 那侧只校验两件事：provider 与模型名去空白后都不能为空，否则抛 `ValueError`；然后 provider 小写、拼冒号、拼模型名，不再检查内容里有没有冒号。所以「provider 不含冒号」是一条靠命名习惯守的约定，不是代码强制的约束。反过来，模型名含冒号是明确支持的（Ollama 的 tag 就是这个形态），这也是 `split_embedding_space_id` 只在第一个冒号处切的原因——它宁可让一个带冒号的 provider 被解析错，也要保证 `nomic-embed-text:latest` 这种常见形态能拆对。

### 缓存条目与向量字段的两层结构

`SPACES_CACHE` 是 `SingleflightTTLCache`，容量 256、TTL 60 秒。它的键是二元组：

| 位置 | 内容 | 为什么要它 |
|---|---|---|
| `key[0]` | `user_id` | OpenSearch 客户端是 per-user 的（带 DLS 的 JWT），不同用户看到的文档集合不同，空间集合也可能不同 |
| `key[1]` | `fingerprint(filter_clauses)` | 过滤范围变了，语料范围就变了，发现结果必然可能变 |
| `value` | `list[EmbeddingSpace]` | 已解析好的空间列表，下游直接拿去并发嵌入 |

`fingerprint` 是 `json.dumps(..., sort_keys=True, separators=(",", ":"), default=str)`：字典键会被排序，但**列表顺序保留**，所以同一组过滤条件换个键序就是一次缓存未命中。

查询向量那一层的键不同：`(space.route_model, normalize_embedding_text(query))`。`normalize_embedding_text` 只折叠空白、**保留大小写**——因为大小写会改变向量，把 `Vitamin` 和 `vitamin` 当成同一个键会返回错的向量。这一层没有 `user_id`，因为一份查询向量只取决于文本和路由，与谁在搜无关。

<figure class="wiki-viz" data-viz="openrag-embedding-space-identities" data-kind="graph-relate" data-title="space_id、route_model 与 field_identity 的三个去向：缓存键、网关路由与向量字段名"></figure>

<figure class="wiki-viz" data-viz="openrag-spaces-cache-entries" data-kind="collection-state" data-title="SPACES_CACHE 中按用户与过滤指纹分槽的条目，以及 60 秒 TTL 与 bulk 写入整片清空"></figure>

## 怎么实现的

### 第一步：先把过滤子句算出来，再把它当作缓存键

发现函数的入参只有两个：OpenSearch 客户端和 `filter_clauses`。而 `_search` 在调它之前先算完了子句：

```python
filter_clauses = _add_result_mode_filter(
    _build_search_filter_clauses(filters), result_mode
)
if get_exclude_sample_data():
    filter_clauses.append(_SAMPLE_DATA_EXCLUSION)
```

这两步的顺序不能反。`_add_result_mode_filter` 会在分块模式下追加一条排除网站清单记录的 `must_not`，样本数据排除是另一条常量。如果发现用的是「用户原始过滤字典」而 kNN 用的是「加了两条排除的子句」，那么空间发现会把「只有清单记录用过的模型」也算进来，然后为它白付一次 provider 调用——那个空间在这批语料里一条可检索分块都没有。

所以这里的原则是：**发现口径 = 检索口径**，共用同一个列表对象，连追加顺序都一样。

### 第二步：两趟通道，各自翻页到游标不再前进

外层是一个只有两个值的循环：

```python
for legacy in (False, True):
    after = None
    while True:
        agg_query = {
            "size": 0,
            "aggs": build_embedding_space_aggregation(
                size=EMBEDDING_SPACE_PAGE_SIZE,
                qualified_after=None if legacy else after,
                legacy_after=after if legacy else None,
                include_qualified=not legacy,
                include_legacy=legacy,
            ),
        }
```

`size: 0` 是要害：这次查询一条 hit 都不要，只要聚合。语料可能有几十万分块，把 hit 拉回来纯属浪费；`size: 0` 让 OpenSearch 只走聚合路径。再叠一个 `params={"terminate_after": 0}`——这个参数按文档数提前终止收集，写成 `0` 等于显式声明「不设这个上限」，避免聚合在一个被截断的文档集上算桶。

每次请求前把两路的游标按当前趟择一传入：qualified 趟只传 `qualified_after`，legacy 趟只传 `legacy_after`。`after` 变量在两个趟之间会被重置为 `None`，所以两趟的翻页进度天然隔离。

循环出口是两条件之一：

```python
qualified_after, legacy_after = embedding_space_after_keys(agg_result)
next_after = legacy_after if legacy else qualified_after
if not next_after or next_after == after:
    break
after = next_after
```

`not next_after` 覆盖「已经到底」；`next_after == after` 覆盖「游标没动」——后者是防御性的，正常 composite 聚合不会返回一个和输入相同的游标，但如果真发生了，没有这个判断就是死循环。**一个 while True 至少要有两条出口，其中一条必须防「进度不变」**，这是这段代码里最容易被抄错的地方。

要注意这里**没有** `len(buckets) < size` 这个判断。邻居 `provider_health._indexed_spaces` 是有这个判断的，理由写在注释里：composite 聚合哪怕最后一页也会回一个 `after_key`，跟着它再读一次只会拿到空页，所以「桶数不足一页」可以直接停。发现函数选择了不判短页、只判游标，代价是每个通道可能多发一次空请求，收益是循环条件只依赖游标这一个事实，少一个可能与 `size` 脱钩的判据。

### 第三步：bucket 解析成 EmbeddingSpace，先 qualified 后 legacy

`embedding_spaces_from_aggregation` 一次解析两路 bucket（哪怕本次响应只带了一路），顺序固定：先 `embedding_spaces`，后 `legacy_embedding_models`。qualified 桶的 key 是 `{"space_id": "..."}`，取出来非空才建空间；legacy 桶的 key 是 `{"model": "..."}`，取出模型名后先拼 `legacy:` 前缀当 `space_id`，再建空间。

两个细节值得记：

- **`route_model` 对 qualified 空间是 `space:` + `space_id`，对 legacy 空间就等于 `space_id`**。所以 legacy 的 `route_model` 是 `legacy:nomic-embed-text`，前缀只有一层。
- **`field_identity` 对 qualified 空间等于 `space_id`（带冒号），对 legacy 空间是裸模型名**。这一条决定了字段名，也就决定了 kNN 到底打在哪。

`seen` 集合按 `space_id` 去重。因为两种前缀不重叠，这个去重实际上只防「同一趟翻页里重复出现同一个桶」（理论上不会发生），跨通道的重复要靠上一步的 `must_not exists` 拦住。

### 第四步：空结果与异常都退回「配置里的那一个模型」

发现完之后有两处几乎相同的兜底代码：

```python
if not available_spaces:
    provider = get_openrag_config().knowledge.embedding_provider or "openai"
    if embedding_model:
        space_id = get_embedding_space_id(provider, embedding_model)
        available_spaces = [EmbeddingSpace(
            space_id=space_id,
            route_model=f"{INDEXED_EMBEDDING_ROUTE_PREFIX}{space_id}",
            field_identity=space_id,
        )]
```

一处挂在 `if not available_spaces` 上（空库、或过滤范围里没有向量），一处挂在 `except Exception` 上（聚合本身炸了，日志里那句是 `Failed to detect embedding spaces, using configured model`）。两处构造的空间完全一样：qualified 形态、provider 取配置、模型取本次请求的模型。

这里有三个容易忽略的点：

1. **兜底只在 `embedding_model` 非空时生效**。`embedding_model` 在 `search_tool` 里已经被解析过一轮：入参优先，其次 `get_embedding_model()`，最后 `get_declared_default_embedding_model(provider)`。所以走到这里通常非空，但代码仍然显式判了一次，空的时候 `available_spaces` 就是空列表，后面 `gather` 一个空序列，`query_embeddings` 为空，最终走纯关键词回退。
2. **空结果不缓存**。缓存调用长这样：`SPACES_CACHE.get_or_compute(key, compute, cacheable=bool)`。`cacheable=bool` 的含义是「值转成布尔为真才存」——空列表是假，于是空结果不进缓存。这条设计直接服务于开发体验：刚灌进第一批文档，下一次搜索就该发现空间，不用等 60 秒 TTL。
3. **异常路径不写缓存，但也不记住失败**。`get_or_compute` 对异常的处理是「抛出、不缓存」，所以聚合持续失败时每次搜索都会重新尝试一次聚合，并各自打一条 warning。对运维来说这是可接受的：失败是显性成本，不是隐性降级。

### 第五步：并发为每个空间取一份查询向量，route_model 决定路由

拿到空间列表后，`_search` 用 `asyncio.gather` 并发跑所有空间：

```python
embedding_results = await asyncio.gather(
    *[embed_with_space(space) for space in available_spaces],
    return_exceptions=True,
)
```

每个 `embed_with_space` 先过共享缓存，再落到 `_embed_uncached`：

```python
embedding = await QUERY_EMBEDDING_CACHE.get_or_compute(
    (space.route_model, normalize_embedding_text(query)),
    lambda: _embed_uncached(space),
)
```

调用网关时传的是 `space.route_model`，并且带 `interactive=True`：

```python
resp = await gateway_embeddings(
    {"model": space.route_model, "input": [query]},
    interactive=True,
)
```

`interactive=True` 在网关里选的是一条独立的并发通道，不是优先级提示。`_lane_limit(limit, interactive)` 把运维设的并发上限**切开**而不是各给一份：上限 ≥2 时，交互通道固定拿 1 个槽、批量通道拿 `limit - 1`；上限为 1 时两个通道共用那一个槽（再切就会超）。放槽时查询优先。所以「一次目录上传把查询向量排到几百个 chunk 后面」这件事被通道结构挡住了——代价是灌库时永远有一个槽闲着。

网关那侧 `resolve_call` 按前缀分三支：`space:` 开头就切掉前缀、按第一个冒号拆出 provider 与模型名，拆不出就抛 `LlmGatewayError`；`legacy:` 开头就切前缀、用 `legacy_embedding_provider(name, cfg)` 反查 provider——先查内置表（目前只有 `text-embedding-3-small -> openai` 一条），再查配置里的 `legacy_embedding_provider_map`，都没有就抛错并提示设置该配置项；其余情况走普通的 `provider:model` 解析。

**这一支的分工很关键**：`space:` 的 provider 是文档里记下来的事实，`legacy:` 的 provider 是运行时推断出来的猜测。同一个模型名，走两条路可能落到不同 provider 上，这是兼容历史数据的必然代价。

### 第六步：失败按空间吞掉，成功按 field_identity 收进字典

`gather` 返回的值与空间列表按下标对齐（`zip(..., strict=False)`），逐条判断：

```python
for space, result in zip(available_spaces, embedding_results, strict=False):
    if isinstance(result, BaseException):
        failed_models.append(space.space_id)
        continue
    if isinstance(result, tuple) and result[1] is not None:
        successful_space, embedding = result
        query_embeddings[successful_space.field_identity] = embedding
```

**字典的键是 `field_identity`，不是 `space_id`**。两者的区别正好在 legacy 空间上：qualified 空间这两个值恰好相同（都是 `openai:text-embedding-3-small`），legacy 空间的 `space_id` 带 `legacy:` 前缀而 `field_identity` 是裸模型名。所以如果这里写成 `space_id`，qualified 场景一切照旧、legacy 场景立刻拼出 `chunk_embedding_legacy_nomic_embed_text` —— 一个索引里不存在的字段。**这类「只在一个分支上错」的 bug 最难在测试里撞到**，也是为什么 `field_identity` 这个字段名起得这么绕：它要的是「写入时用什么身份拼的字段」，不是「这个空间叫什么」。

重试策略在 `_embed_uncached` 里：`MAX_EMBED_RETRIES` 为 3，首次退避 1 秒、每次翻倍、封顶 8 秒；`LlmGatewayError` **不重试**、直接抛——那是配置或溯源错误，重试三次只会让用户多等三秒拿到同一个错。三次都失败则抛 `RuntimeError`，被外层记进 `failed_models`。

### 第七步：field_identity 拼字段名，逐空间发一份 kNN

构建查询体时：

```python
for field_identity, embedding_vector in query_embeddings.items():
    field_name = get_embedding_field_name(field_identity)
    knn_clause = {"vector": embedding_vector, "k": 50, "num_candidates": 1000}
```

每个空间一个独立的 `knn` 子句，字段名各不相同。这些子句随后被收进一个 `dis_max`（`tie_breaker: 0.0`、`boost: 0.7`）——取各空间里最好的那一个，不做加权混合。于是「三个模型的空间」在结果上表现为「取三个空间各自最像的那条，再取其中最高分」，而不是分数相加。

有一个容易读错的残留变量：`_search` 开头算了 `embedding_field_name = get_embedding_field_name(embedding_model)`，但它只被写进日志字段 `embedding_field`。真正的字段名是循环里按 `field_identity` 现算的。日志里那一行反映的是**请求指定的模型**，不是本次真正查询的字段——多空间场景下它们通常不一致。

### 第八步：缓存什么时候被清

`SPACES_CACHE` 的失效有三条路径，粒度不同：

| 触发 | 调用 | 影响范围 |
|---|---|---|
| 任何一次 bulk 写入结束（含部分失败） | `invalidate_corpus_caches` | 清空整个 `SPACES_CACHE` 与 `SUGGEST_CACHE`，**保留** `QUERY_EMBEDDING_CACHE` |
| 某用户的 DLS principal 集合发生变化 | `invalidate_user_spaces` | 只清 `key[0] == user_id` 的条目 |
| 测试或全量重建 | `clear_search_caches` | 三个缓存一起清 |

第二条容易被记成「用户删文档时清缓存」，实际不是：`invalidate_user_spaces` 只被 `dls_principal_service._drop_stale_suggestions` 调用，触发条件是**这个用户的 principal 列表与上次不同**（群组角色变了、被移出某个组）。它和空间缓存的耦合点很直接：缓存的空间列表是「在这个用户当前可见范围内发现的」，可见范围一变，列表就可能变。删文档走的是 `invalidate_corpus_caches` 那条全清路径，因为写入与删除都改变语料本身。

保留查询向量缓存是有意的：它只取决于模型与文本，与索引内容无关，而且是唯一一个会真花钱的缓存。写入后清空空间缓存、保留向量缓存，等于「承认语料变了、但查询向量没变」，这个划分和两个缓存各自的键完全对应。

`clear()` 与 `discard_where()` 都会把内部的 `_generation` 加一。正在计算中的请求会记下开始时的 generation，回填时比对：不一致就不写。**这一步防的是「失效之后又被旧值写回」**——一次 bulk 写入清空了缓存，而一个在清空前就启动的聚合还在飞，没有 generation 校验的话它会把旧的空间列表重新钉进缓存，之后一分钟都读不到新空间。

## 一次操作里数据怎么变

拿一次真实形状的搜索走完。假设索引里有两代文档：一批用 `openai:text-embedding-3-small` 灌的（有 `embedding_space_id`），一批是更早用 `nomic-embed-text` 灌的（只有 `embedding_model`）；这一批总共 260 个 chunk。用户在侧栏勾了「连接器 = url」，并且这次要求排除样本数据。

| 步 | 动作 | 变化 |
|---|---|---|
| 0 | 翻译过滤字典 | `filter_clauses` = 1 条 `term` 打 `connector_type` |
| 1 | 追加样本排除 | 长度 2，多一条 `bool.must_not` 打 `is_sample_data` |
| 2 | 算缓存键 | `(user_id, fingerprint(filter_clauses))`，指纹是两元素的 JSON 数组 |
| 3 | 查 `SPACES_CACHE` | 未命中（刚被上次 bulk 清过） |
| 4 | qualified 趟第 1 页 | 聚合 `embedding_spaces`，`size: 100`，`after` 不传；回来 1 个桶，`after_key` 为空 |
| 5 | qualified 趟退出 | `not next_after` 成立，`break` |
| 6 | legacy 趟第 1 页 | 换 `legacy_embedding_models`，带 `must_not exists embedding_space_id`，1 个桶，`after_key` 空，`break` |
| 7 | 解析 bucket | 2 个 `EmbeddingSpace`：qualified 1 个、legacy 1 个 |
| 8 | 写回缓存 | `cacheable=bool` 为真，列表进缓存，TTL 60 秒 |
| 9 | 并发嵌入 | qualified 成功、legacy 首次超时后重试成功（退避 1 秒） |
| 10 | 收进字典 | `query_embeddings` 两个键，键是 `field_identity` |
| 11 | 拼字段名并发 kNN | 两个 `knn` 子句，字段名分别是 `chunk_embedding_openai_text_embedding_3_small` 与 `chunk_embedding_nomic_embed_text` |
| 12 | 收进 `dis_max` | 一个 `dis_max`，`queries` 里两个 `knn` |

第 7 步之后，列表的形状是这样的：

```json
[
  {"space_id": "openai:text-embedding-3-small",
   "route_model": "space:openai:text-embedding-3-small",
   "field_identity": "openai:text-embedding-3-small",
   "legacy": false},
  {"space_id": "legacy:nomic-embed-text",
   "route_model": "legacy:nomic-embed-text",
   "field_identity": "nomic-embed-text",
   "legacy": true}
]
```

第 10 步之后，字典的形状是「键不是空间名，而是字段身份」：

```json
{
  "openai:text-embedding-3-small": [0.013, -0.041, "…共 1536 维"],
  "nomic-embed-text": [0.221, 0.004, "…共 768 维"]
}
```

三个点值得留意。

**第一，第 4 步一趟就到底了，因为桶是「空间」不是 chunk。** 260 个 chunk 只可能落在 2 个空间上，一页 100 根本装不满。上面表格没有画第二页，就是为了避免一种误读：`EMBEDDING_SPACE_PAGE_SIZE = 100` 不是「按语料规模估出来的」，而是「不想在极端情况下被一页限制住」的防呆上限——正常部署里空间数是个位数。真要翻页，靠的是 `after_key` 一路推进到 `null`。

**第二，第 9 步的重试只发生在单个空间内部。** legacy 那一路超时、退避 1 秒、重试成功后，qualified 那一路早就返回了，两路互不阻塞。如果两路都失败，`query_embeddings` 为空，`knn_queries` 为空，`dis_max` 根本不进 `should`，关键词分支的 boost 从 0.3 变成 1.0——结果是「还能搜，只是变成纯关键词」。

**第三，第 11 步的字段名不可互换。** 如果把 legacy 空间的 `field_identity` 误写成 `legacy:nomic-embed-text`，拼出来的字段名会是 `chunk_embedding_legacy_nomic_embed_text`，这个字段在索引里不存在。OpenSearch 对未映射字段的 kNN 查询不是「零条」，而是直接报错——整次搜索 500。所以这三个标识里，`field_identity` 是唯一一个「写错就炸」的。

### 空库那条路再走一遍

把文档全删了再搜一次，差异出现在第 4 步：qualified 趟第一页的 `buckets` 是空数组，`after_key` 不存在，`break`；legacy 趟同理。于是第 7 步的列表是空的，第 8 步的 `cacheable=bool([])` 为假，**缓存不写**。紧接着走兜底：provider 取配置里的 `knowledge.embedding_provider`，模型取本次请求的模型，构造一个 qualified 形态的空间。第 9 步照常调 provider，第 11 步照常发 kNN——只是这个字段可能压根没在索引里映射过，于是 kNN 子句被 OpenSearch 拒绝。

这里没有额外的保护：兜底空间假定「即使还没文档，字段也已经建好」。开发环境第一次搜索时这个假定不成立，报错会冒到接口层。这是一个有意的取舍——把「空库 + 从未灌过文档」的失败显性化，而不是静默返回零结果让人以为搜索坏了。

## 关键取舍

### 取舍一：空间从索引里发现，而不是从配置里读

代价是每次（缓存未命中的）搜索都要多发两趟聚合请求，翻页时更多；而且聚合计一次全量桶是有成本的，几十万分块上做 `composite` 并不便宜。

换成「读配置里那一个模型」会怎样：换模型之后老文档立刻搜不到，除非重灌；或者改成「配置里列一个模型清单」，那就把「运维要维护清单」的责任转移到了人身上——清单漏一个模型，那批文档就静默消失。**用每次搜索两趟聚合，换掉「配置与索引不一致时静默丢结果」**，在「索引才是事实来源」的系统里这是唯一站得住的方向。

### 取舍二：legacy 单独一趟通道，而不是把两种文档塞进同一个聚合

代价是多一次请求、多一套 `legacy:` 前缀与一套 provider 推断逻辑，而且推断结果可能与真实来源不符（内置表只有一条映射，其余靠 `legacy_embedding_provider_map` 人工配置）。

换成「统一要求文档写 `embedding_space_id`」会怎样：那批历史文档要么重灌（等于 reindex 全库），要么被永久排除在语义检索之外。两者都不可接受。**用一条并行的发现通道 + 一层运行时推断，换掉一次全量重灌**——这和查询侧兼容老 mapping 是同一类交易：把兼容成本放在读路径，不放在数据路径。

### 取舍三：为每个空间都算一份查询向量，不问用户

代价是 N 个空间就是 N 次 provider 调用、N 倍延迟与 N 倍费用，且 N 随语料里模型数量线性增长。

换成「按配置选一个主模型，只用它搜」会怎样：其他模型灌的文档在语义维度上彻底不可见，只靠关键词勉强能捞到几条——而那批文档恰恰可能是最新的。**用可被缓存摊薄的 N 次调用，换掉「用户必须知道该用哪个模型」**：查询向量缓存按 `(route_model, 文本)` 命中，重复查询是零成本；并发用 `gather` 摊平，延迟取决于最慢的那一路而不是总和。

### 取舍四：空结果不缓存，且单个空间失败不影响整体

代价是空库期间每次搜索都重新聚合两次；多空间场景下结果集可能不完整，而用户从结果页上看不出「少了一路语义」。

换成「空结果也缓存」会怎样：刚灌完第一批文档，60 秒内的搜索全部发现不到空间，表现为「上传成功了但搜不到」，这类问题最难自查。换成「任一空间失败就整次报错」会怎样：一个 provider 的 key 被撤，整个搜索页挂掉，连关键词都用不了。**用「可能少一路、可能多打两次聚合」，换掉「静默的空结果」与「一处故障全站不可用」**；代价被显式记进 `failed_models`，交给上层做 warning。

## 边界与常见误解

**误解一：以为空间发现读的是配置。** 实际只读索引里的 `embedding_space_id` 与 `embedding_model` 两个字段的聚合桶。配置里的 `embedding_provider` 与请求里的模型**只在发现结果为空或聚合抛异常时**才被用来兜底构造一个空间。换句话说：配置错了但索引里有文档时，搜索仍然能工作；索引是空的，配置才成为唯一依据。

**误解二：以为 `space_id` 就是向量字段名。** 实际字段名由 `field_identity` 经 `normalize_model_name` 拼成。qualified 空间的 `field_identity` 含冒号（`openai:text-embedding-3-small`），冒号被翻成下划线，得到 `chunk_embedding_openai_text_embedding_3_small`；legacy 空间的 `field_identity` 是裸模型名。三者（`space_id`、`route_model`、`field_identity`）任意两个互换都会错，其中 `field_identity` 写错会让 kNN 打在不存在的字段上直接报错。

**误解三：以为 legacy 空间也有 provider 记录。** 实际历史文档里根本没有 `embedding_provider` 与 `embedding_space_id` 字段（写入侧只有 provider 非空时才写这两个键）。legacy 空间的 provider 是网关在调用时临时推断的：先查内置表（只有 `text-embedding-3-small -> openai` 一条），再查配置里的 `legacy_embedding_provider_map`，都没有就抛 `LlmGatewayError` 并提示设置该配置。所以「同一个模型名，走 `space:` 和走 `legacy:` 可能落到不同 provider」是设计内的可能性。

**误解四：以为一个空间算不出向量，整次搜索就失败。** 实际 `asyncio.gather(..., return_exceptions=True)` 把每个空间的结果单独收，失败的只进 `failed_models` 并打一条 warning。全部失败时 `query_embeddings` 为空，`dis_max` 不进 `should`，关键词那支的 boost 从 0.3 抬到 1.0——搜索退化成纯关键词，而不是报错。注意 `LlmGatewayError` 在这条链上还有更早的一层含义：它连重试都不做，直接判定该空间出局。

**误解五：以为 `SPACES_CACHE` 可以跨用户共享。** 实际键的第一位就是 `user_id`。理由是 OpenSearch 客户端是 per-user 的（带 DLS 的 JWT），两个用户看到的文档集合不同，空间集合也就可能不同。反过来，`QUERY_EMBEDDING_CACHE` 的键里没有用户——一份查询向量只取决于模型路由与文本，谁问都一样。两个缓存的键结构差异，精确对应「结果是否随用户可见范围变化」这条判据。

**误解六：以为日志里的 `embedding_field` 就是本次查询的字段。** 实际 `_search` 开头用**请求指定的模型**算了一个 `embedding_field` 写进日志，而真正发给 OpenSearch 的字段名是循环里按每个空间的 `field_identity` 现算的。多空间场景下这两者通常不一致——看日志排查时如果只盯这一行，会误以为本次只查了一个字段。

**误解七：以为 facet 里的 `embedding_models` 与空间一一对应。** 实际 facet 用的字段是 `embedding_model`（不带 provider），而空间用的是 `embedding_space_id`。两个 provider 下同名的模型会并进同一个 facet 桶，用户在筛选器里看到的「一个模型」背后可能是两个语义空间。要精确到空间，得看结果的 `embedding_space_id` 字段。

**误解八：以为 `normalize_model_name` 之后字段名一定唯一。** 实际它把 `-`、`:`、`/`、`.` 全部折成下划线，所以只在这几个分隔符上有差异的两个空间身份会落到同一个物理字段，例如 `a-b` 与 `a.b`。这在正常命名里不会发生（模型名不会只差一个分隔符），但它是这套映射的固有性质，不是 bug 修复项。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/services/search_service.py` | `_discover_embedding_spaces` | 全文主角：两趟通道、分页游标、`must_not exists` 划开 legacy |
| `src/services/search_service.py` | `_search` | 调用发现、并发嵌入、按 `field_identity` 拼字段名发 kNN |
| `src/services/search_service.py` | `_embed_uncached` | 单空间三次重试、退避 1→8 秒、`LlmGatewayError` 不重试 |
| `src/services/search_service.py` | `MAX_EMBED_RETRIES` | 重试上限 3，决定最坏延迟 |
| `src/services/search_service.py` | `EMBEDDING_SPACE_PAGE_SIZE` | 聚合页大小 100 |
| `src/utils/embedding_fields.py` | `EmbeddingSpace` | 四字段 dataclass，三个标识各司其职 |
| `src/utils/embedding_fields.py` | `get_embedding_space_id` | 拼 `provider:model`，任一为空直接抛错 |
| `src/utils/embedding_fields.py` | `build_embedding_space_aggregation` | 两路 composite 聚合的构造，可分别开关 |
| `src/utils/embedding_fields.py` | `embedding_spaces_from_aggregation` | bucket 解析、前缀拼装、`seen` 去重 |
| `src/utils/embedding_fields.py` | `embedding_space_after_keys` | 取两路 `after_key` 作为下一页游标 |
| `src/utils/embedding_fields.py` | `get_embedding_field_name` | `chunk_embedding_` 加归一化后缀 |
| `src/utils/embedding_fields.py` | `normalize_model_name` | 四种分隔符折下划线，是字段名唯一性的实际来源 |
| `src/services/search_cache.py` | `SPACES_CACHE` | 容量 256、TTL 60，键含用户与过滤指纹 |
| `src/services/search_cache.py` | `QUERY_EMBEDDING_CACHE` | 容量 512、TTL 3600，键含 `route_model` 与归一化文本 |
| `src/services/search_cache.py` | `SingleflightTTLCache` | generation 校验防「失效后被旧值写回」 |
| `src/services/search_cache.py` | `fingerprint` | 保序 JSON 序列化，列表顺序进键 |
| `src/services/search_cache.py` | `normalize_embedding_text` | 只折叠空白、保留大小写 |
| `src/services/search_cache.py` | `invalidate_corpus_caches` | 清空间与建议、留查询向量 |
| `src/services/llm_gateway.py` | `resolve_call` | `space:` / `legacy:` 前缀的三支路由 |
| `src/services/llm_gateway.py` | `legacy_embedding_provider` | 内置表加配置映射，反查历史 provider |
| `src/services/llm_gateway.py` | `INDEXED_EMBEDDING_SPACE_PREFIX` | `space:` 字面量，与 `embedding_fields` 里的同名常量各写一遍 |
| `src/services/llm_gateway.py` | `LEGACY_EMBEDDING_MODEL_PREFIX` | `legacy:` 字面量，同上 |
| `src/services/llm_gateway.py` | `LlmGatewayError` | 配置与溯源错误，重试无意义，直接出局 |
| `src/services/document_index_writer.py` | `_embedding_space_id` | 有 provider 拼 `provider:model`，否则裸模型名 |
| `src/services/document_index_writer.py` | `_build_chunk_document` | 只在 provider 非空时写 `embedding_space_id` |
| `src/services/document_index_writer.py` | `index_chunks` | 写字段前确保 mapping，结束清语料缓存 |
| `src/utils/embeddings.py` | `create_index_body` | 声明四个元数据 keyword 字段与遗留 `chunk_embedding` |

## 参考

- [OpenSearch: Composite aggregation](https://docs.opensearch.org/latest/aggregations/bucket/composite/)：`sources` 与 `after` 游标的语义，是两趟通道能分页且不漏不重的依据。
- [OpenSearch: Terms aggregation](https://docs.opensearch.org/latest/aggregations/bucket/terms/)：单字段枚举桶的常规做法，对比 composite 能看出为什么这里必须换骨架。
- [OpenSearch: k-NN search](https://docs.opensearch.org/latest/query-dsl/specialized/k-nn/)：`knn` 子句要求字段已映射为 `knn_vector`，这才是「字段名写错就报错而不是零条」的原因。
- [OpenSearch: knn_vector field type](https://docs.opensearch.org/latest/field-types/supported-field-types/knn-vector/)：`dimension` 与 `method` 的声明方式，对应 `create_index_body` 里按模型各建一个字段。
- [Python: asyncio.gather](https://docs.python.org/3/library/asyncio-task.html#asyncio.gather)：`return_exceptions=True` 会把异常当结果返回，是「失败按空间隔离」的实现基础。

## 与主核 / AI 的关系

主核的向量索引也是「多个模型的空间共存」，但它把这件事压在了索引格式里：一个集合一个维度，换模型等于建新集合。对照这一页，四条工程启示：

1. **事实来源要选对**。这一页所有麻烦都源于一个正确的决定：空间以索引里的实际内容为准，不以配置为准。配置是会过期的缓存，索引是事实。任何「配置说 X、数据是 Y」的系统，都得先确立哪一个是权威，再把另一侧降级成兜底。
2. **标识要按用途拆开，不要试图一个字段干三件事**。`space_id` 要唯一、`route_model` 要可解析、`field_identity` 要能还原成物理字段名，三个需求互相冲突，硬合成一个字符串总有一头会错。拆开之后每个标识都短、都能单测，代价只是多两个字段。
3. **兼容要放在读路径。** legacy 通道、`must_not exists`、运行时 provider 推断，全是读侧的补丁；数据侧一个字节没动。凡是「改数据」与「改查询」都能解决的问题，先算一遍改数据的停机成本——这里改数据意味着全库重灌。
4. **失败要按最小单元隔离，并且留痕。** 空间级失败不拖垮整次搜索，但必须进 `failed_models` 并在 trace 里记 `succeeded` / `failed` 两个计数。安静地少一路语义，比报错更难排查。
