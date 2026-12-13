---
project: openrag_main
feature: k-n-n-dis-max
title: 多模型 KNN 与 dis_max 混合排序
page_type: feature
schema_version: 2
refs:
  - path: src/services/search_service.py
    symbols: [_search, _embed_uncached, _get_vector_field_definitions, MAX_EMBED_RETRIES, EMBED_RETRY_INITIAL_DELAY, EMBED_RETRY_MAX_DELAY]
  - path: src/utils/embedding_fields.py
    symbols: [EmbeddingSpace, get_embedding_field_name, normalize_model_name]
  - path: src/services/search_cache.py
    symbols: [QUERY_EMBEDDING_CACHE, normalize_embedding_text, SingleflightTTLCache]
  - path: src/utils/opensearch_queries.py
    symbols: [supports_inner_knn_filter, build_exact_filtered_knn_query]
  - path: src/services/llm_gateway.py
    symbols: [embeddings, LlmGatewayError]
---

# 多模型 KNN 与 dis_max 混合排序

## 先讲个场景

用户在搜索框里输入「员工离职补偿怎么算」。知识库里有一份制度文档，标题写着「关于劳动关系终止时经济补偿金的计算办法」，正文里一个「离职」都没有——它用的是「终止」「补偿金」这一套说法。纯关键词搜索会返回一堆标题里带「员工」「怎么」这种常见词的页面，正文却答非所问；真正能回答的那份文档，因为字面重合度低，排在第三十名开外。

反过来，周一晨会上有人搜 `SKU-8841` 的库存。语义层尝尝会把「库存」「仓储」相关的泛泛文档推到前面——这些文档谈的话题很像，但没有一条写着这个编号。一旦只信语义，精确查找就被自己的「理解力」污染了。

所以这一页的查询必须同时做三件事：让意思相近的文档能凭向量排上来；让字面精确命中的文档仍然有发言权；并且允许这两路互相让步，而不是谁一票否决谁。难点在于，这个索引里同时躺着好几代 embedding 模型灌的向量：某一代的向量空间跟另一代根本不在一个坐标系里，把五代向量的分数堆到一起求和，得到的是噪声。

于是实现选了一个很克制的组合方式：**每一代模型各自发一份 kNN 子句，先在 `dis_max` 里只取其中最高分；这个语义块整体以 0.7 的 boost 进 `bool.should`；关键词块 `multi_match` 以 0.3 的 boost 并列进来，另有一条前缀匹配以 0.25 兜住半句话输入；任何一路语义失败，都只是把权重重新分配，不让整次搜索报错。**这一页讲的就是这套组合术：怎么攒子句、权重加在哪一层、失败时怎么降级、以及为什么是「取最大」而不是「求和」。

## 一句话职责

`_search` 把每个可用 embedding 空间各生成一份查询向量、拼成一份独立的 `knn` 子句（`k` 为 50、`num_candidates` 为 1000），再把这些子句收进一个 `tie_breaker: 0.0`、`boost: 0.7` 的 `dis_max`，与 `multi_match`（boost 0.3，无向量时 1.0）及前缀匹配（boost 0.25）并列进 `bool.should`；语义全挂时只剩后两路，分数不除零、结果不清空。

## 机制是什么

### 它解决什么

三件事，分别对应三种搜不到的困境：

1. **字面不同、意思相同要能排上来。** kNN 子句在向量字段上按空间距离找最近邻，不看用户用了哪个词。查询向量由每个空间自己的模型生成，所以「同一个问题、用三代模型各算一份向量」在搜索引擎里始终是三份独立的 kNN，而不是把三份向量硬塞进一个字段——维度和度量都对不上的向量没有可比性。
2. **字面精确命中不能被语义淹没。** `multi_match` 以 `best_fields` 查 `text`（权重 `^2`）与 `filename`（权重 `^1.5`），带模糊匹配，始终在 `should` 里占着一席。编号类查询靠它在字面命中的文档上拿到词频分，语义块再强也只能在同一张 `should` 表里跟它比大小，而不是把它踢出候选集。
3. **一代模型挂掉不能让另外两代陪葬。** 每个空间的向量生成独立成败，失败者只进 `failed_models`；`dis_max` 的 `queries` 里少一份就少打一个字段。provider 凭据被撤销、模型被下线、限流超时——这些故障被压缩在「这一代消失」这个粒度上，搜索本身继续。

### 三条 should 各管什么

组装好的 `should` 列表至多有三项，顺序固定：

| 位置 | 子句 | boost | 什么时候在 |
|---|---|---|---|
| 第 1 位 | `dis_max`（内含每空间一份 `knn` 或精确打分子句） | 0.7 | 至少一个空间成功生成向量时 |
| 第 2 位 | `multi_match`（`text^2`、`filename^1.5`、`best_fields`、模糊 `AUTO:4,7`） | 0.3（有向量时）/ 1.0（全失败时） | 永远在 |
| 第 3 位 | `match_phrase_prefix`（仅 `text` 字段） | 0.25 | 永远在 |

`bool` 上还有 `minimum_should_match: 1` 与一份 `filter`（即用户过滤子句的浅拷贝）。也就是说：一条文档必须同时通过全部过滤、且至少被三路中的任意一路命中，才可能进结果。过滤决定「能不能进」，三路决定「排多前」，两个阶段互不替代。

### 它不解决什么

- **不做跨空间分数校准。** 不同模型、不同度量（余弦与 L2 等）下 kNN 分数的量纲和分布不同，`dis_max` 直接比较各空间乘上 boost 后的原始分取最大。代码里没有任何归一化环节。它赌的是「最相关的那一代会给出明显更高的分」，这个赌注在单空间占比悬殊的语料上大体成立，在多个空间势均力敌时只是碰运气。
- **不做学习式融合或重排。** 没有把 BM25 分与向量分按特征训练一遍再打分的逻辑；0.7 与 0.3 是写死的常量，不随语料、查询类型或用户调整。部分输入场景下（如纯编号查询）代码另有文件级收窄，那是结果出来之后的过滤层，不归这一页。
- **不覆盖「没有向量的文档」的语义缺席。** 某条 chunk 只在 A 代字段有向量、用户过滤后 A 代恰好失败，这条文档只能靠关键词路进来。它不会被「借用」B 代的向量代打——字段缺失的子句天然不命中该文档，要靠 `should` 的其他分支兜底。
- **不把 0.7/0.3 当作概率或比例。** boost 只乘在分数上；两个并列子句谁的分本来大，谁就主导排序。权重比是启发式旋钮，不是「七成相关性来自语义」的统计结论。

### 上下游是谁

- **上游**是上一页的空间发现：`available_spaces` 给出空间清单，`_search` 据此并发取向量。发现失败退回配置模型、空库退回同样模型的兜底，都在同一个入口里收敛成本页要消费的空间列表；发现阶段的缓存与聚合细节不在这一页重复。
- **向量下发**走 `llm_gateway.embeddings` 的 `interactive=True` 通道；这一页只关心它的并发通道与结果收拢方式。路由解析（`space:`、`legacy:` 前缀怎么定位 provider）是网关的职责，本页不展开。
- **下游**是拼好的 `search_body`：`query_block` 进 `search_body["query"]`，随聚合、高亮一起发给 OpenSearch；分数阈值大于 0 时会在最外层再包一层 `function_score`。首查若因集群版本不认 `num_candidates` 被拒，预先深拷贝的降级请求体在原地重发一次。
- **邻居**是紧接着的结果整形：hit 里的 `_score` 原样透传为每条结果的 `score`，代码只在 trace 上记命中数与耗时，不对分数做二次缩放。想读懂排序结果为什么是这个顺序，答案全在发出去的请求体里。

<figure class="wiki-viz" data-viz="openrag-dis-max-layers" data-kind="arch-layers" data-title="向量字段、knn 子句、dis_max 与 multi_match 的四层组装：boost 落在哪一层"></figure>

## 数据结构长什么样

### query_embeddings 字典：键是字段身份，值是裸向量

并发取回来的成功向量收进一个普通字典，键不是模型名、不是空间展示名，而是 `field_identity`：

```python
query_embeddings[successful_space.field_identity] = embedding
```

这个选择决定了下游的唯一拼法——字典的每个键直接喂给 `get_embedding_field_name`，得到该空间的物理字段名。qualified 空间的 `field_identity` 与 `space_id` 相同（含冒号），legacy 空间的则是裸模型名；两者都必须能还原成写入侧当年拼出的字段。向量本身是从网关响应 `data[0].embedding` 里取出的 `list[float]`，代码不校验长度、不做归一化，原样放进请求体。

失败的空间不在这个字典里留任何占位：没有键、没有零向量、没有 `None`。于是「有几个空间成功」与「字典有几项」严格等价，后面所有关于「要不要发语义块」的判断都只看 `bool(query_embeddings)` 或拼好的 `knn_queries` 是否非空。

### knn_queries 列表：一项一个字段，形态只有两种

拼子句时的骨架是写死的：

```python
knn_clause = {"vector": embedding_vector, "k": 50, "num_candidates": 1000}
```

- **原生形态**：`{"knn": {field_name: knn_clause}}`。有过滤时先读索引 mapping 判定该字段的引擎是否支持「先过滤再找近邻」；支持（或 mapping 读不到）时，`knn_clause` 里塞一份 `{"bool": {"filter": filter_clauses}}`。
- **精确打分形态**：`build_exact_filtered_knn_query` 产出的 `script_score` 子句，查询体是「字段存在且通过全部过滤」的文档集，脚本按该字段的 `space_type` 精确算分。它不用 `k` 与 `num_candidates`，因为近邻搜索的近似性已经被「先筛全集」消掉了。

两种形态都只出现在这一个列表里，后续代码不区分它们：`dis_max` 不关心子句是近似还是精确，只看谁的分最大。列表的顺序跟随字典迭代顺序（即空间的成功顺序），仅影响请求体的可读性，不影响结果——`dis_max` 取最大值与顺序无关。

参数的量级值得拆开看：`k: 50` 是每个空间各自最多贡献的近邻数（在 `dis_max` 里实际只有最高分那份起决定作用，其余空间的近邻只在自己的字段上参与比较）；`num_candidates: 1000` 是每个字段内部的候选池大小，即近似搜索先粗筛 1000 个再精排 50 个。这个 20 倍的余量决定了召回与延时的平衡点，写在常量位置而非配置项上。

### should_clauses 与 query_block：三路并列，外加一道过滤门

```python
should_clauses = []
if knn_queries:
    should_clauses.append({"dis_max": {"tie_breaker": 0.0, "boost": 0.7, "queries": knn_queries}})
should_clauses.extend([multi_match, match_phrase_prefix])
query_block = {"bool": {"should": should_clauses, "minimum_should_match": 1, "filter": all_filters}}
```

`multi_match` 那条带 `operator: "or"`：查询词被拆成词项后，命中任意一项即计分，不要求全命中——它的定位是「字面沾边就给分」，短查询（单词）与长查询（整句）走同一条路。`fuzziness: "AUTO:4,7"` 表示 4 与 7 字符以上才容错，短词不谈拼写变体。第三条前缀匹配带 `max_expansions: 50` 与 0.25 的 boost，服务于「vitamin 还没打完，先把 vita 开头的片段顶上来」的输入中场景；注释里特意写明不用 `bool_prefix`，因为当前 mapping 下 `text` 是标准文本、`filename` 是 keyword，`match_phrase_prefix` 的受限展开更安全。

`all_filters` 是 `filter_clauses` 的浅拷贝 `list(filter_clauses)`。拷贝的意义在这一层看不出来，只影响同一请求内后续追加不会互相串扰；过滤子句本身的构成在 a01 那一页已讲完，这里只强调它同时充当 kNN 的内部过滤与 `bool.filter`——同一份子句有两个落点。

### fallback_search_body 与 warnings 载荷

请求发出前，代码对整份 `search_body` 做一次深拷贝，沿 `function_score → bool → should[0] → dis_max.queries` 的路径把每个原生 `knn` 子句里的 `num_candidates` 弹掉，得到一份参数降级的副本；任一层结构对不上（KeyError 等）就整体放弃，置为 `None`。这份副本只在首查抛出「未知字段」类错误且副本存在时才发第二次请求。

失败信号的载荷长这样：一项 `code: "embedding_unavailable"`、失败空间清单 `models`、布尔位 `semantic_search_available`（等于 `bool(query_embeddings)`），外加一句按全灭/部分失败二选一的 `message`。它挂在响应顶层 `warnings` 列表里，接口层不抛错、前端不跳错误页——降级被建模成数据，而不是异常。

<figure class="wiki-viz" data-viz="openrag-gather-space-fates" data-kind="sequence-diagram" data-title="gather 并发生成向量后逐空间收结果：成功进字典、失败进名单、整次不报错"></figure>

## 怎么实现的

### 第一步：并发取向量，每个空间独立成败

入口先把通配查询排除在外（后面单独讲），然后为每个空间起一个协程，全部交给 `asyncio.gather(..., return_exceptions=True)`：

```python
embedding_results = await asyncio.gather(
    *[embed_with_space(space) for space in available_spaces],
    return_exceptions=True,
)
```

`return_exceptions=True` 是整段隔离语义的支点：协程抛出的异常不向上传播，而是被 `gather` 原样塞回结果列表。收结果时用 `zip(available_spaces, embedding_results, strict=False)` 按下标对齐——第 i 个空间的结果对应第 i 个槽位——逐条判断：

```python
for space, result in zip(available_spaces, embedding_results, strict=False):
    if isinstance(result, BaseException):
        failed_models.append(space.space_id)
        continue
    if isinstance(result, tuple) and result[1] is not None:
        successful_space, embedding = result
        query_embeddings[successful_space.field_identity] = embedding
```

三点细节：失败记的是 `space_id`（展示与告警用的名字），成功存的是 `field_identity`（拼字段用的名字），两个字段的目的从这一刻起分叉；元组第二个元素为 `None` 时静默跳过（防御性判空，正常路径下协程要么交回向量要么抛异常）；收尾把成功与失败的数量写进 `search.embed` span 的 `succeeded` / `failed` 两个属性，整次搜索的健康度因此可在 trace 里直接读到，不用翻日志。

### 第二步：共享缓存先行，未命中才真正调网关

每个 `embed_with_space` 先过 `QUERY_EMBEDDING_CACHE`，键是 `(space.route_model, normalize_embedding_text(query))`。归一化只折叠空白、保留大小写——大小写会改变向量，把 `Vitamin` 与 `vitamin` 视为同一键会取到错的向量。缓存是 singleflight 的：同一键并发涌入只触发一次真实调用，其余等待者共享同一个 future，一个客户端断开也不会取消正在计算的那份。

缓存未命中落到 `_embed_uncached`，调网关时传 `{"model": space.route_model, "input": [query]}` 并带 `interactive=True`。这里的 `interactive` 不是「请快一点」的提示，而是让查询向量走一条独立的并发通道，避免被批量灌库的任务排到队尾。响应里取 `data[0].embedding`；取不到（`data` 为空或字段缺失）按失败处理，抛错给外层记名。

### 第三步：重试只给瞬时故障，配置错误一次出局

`_embed_uncached` 的重试策略分两档：

- `LlmGatewayError` 直接抛出，不重试。注释写得很直白：这是配置或路由层面的错误（provider 不存在、别名解析不出来），重试三次只会让用户多等几秒拿到同一个确定性错误。
- 其余异常（超时、限流、5xx 等瞬时故障）最多试 `MAX_EMBED_RETRIES` 次即 3 次。首次退避 `EMBED_RETRY_INITIAL_DELAY` 的 1 秒，之后每次翻倍、封顶 `EMBED_RETRY_MAX_DELAY` 的 8 秒；实际命中上限的只有前两轮睡眠（1 秒、2 秒），第三次失败直接抛 `RuntimeError`，由第一步的外层收进 `failed_models`。

这个分层让最坏情况的延迟可算：《查询向量生成》在单个空间上的上限是三次调用加约 3 秒退避；多数空间并发时，总延时由最慢那一路决定，而不是各路之和。失败不写缓存——缓存层对异常的处理是「不存」，下一次同样的查询会重新尝试，所以 provider 恢复后无需等 TTL 自然痊愈。

### 第四步：逐空间把向量变成 knn 子句，先判引擎再决定形态

取回向量字典后进入拼装循环。先看有没有过滤子句决定要不要读 mapping：

```python
vector_fields = (
    await _get_vector_field_definitions(clients.opensearch or opensearch_client)
    if filter_clauses
    else None
)
```

没有过滤就根本不读 mapping——反正 kNN 子句里不需要塞内部过滤，读了也白读。有过滤时调 `_get_vector_field_definitions` 拿全部字段的 mapping 属性（读不到就记一条 warning 并返回 `None`），然后对每个空间三选一：

1. **mapping 可用且引擎支持内部过滤**（`supports_inner_knn_filter` 认 `lucene`、`faiss`、`jvector` 三种引擎）：`knn_clause["filter"]` 塞过滤子句，原生形态发出。过滤发生在选近邻之前，候选池是在合规文档集里挑的。
2. **mapping 读不到**（`vector_fields is None`）：同样走原生形态。注释的理由是引擎与度量猜不出来时不臆测，保留原生子句让 OpenSearch 自己判断——读不到 mapping 是观测故障，不该把搜索降级掉。
3. **引擎明确不支持内部过滤**（典型的 `nmslib`）：改发 `build_exact_filtered_knn_query` 的 `script_score` 精确打分，`continue` 跳过原生拼接。这一支的召回边界是「全集里通过过滤的文档逐条算分」，正确性满格、延时随合规文档量线性增长。

同一份请求体里两种形态可以共存：A 空间走原生 kNN、B 空间走精确打分，`dis_max` 只看分数。这一层分叉的深挖在 a04 里展开，本页只固定它在组装顺序里的位置：分叉发生在子句成型时，而不是发出去之后。

### 第五步：dis_max 只取最大值，boost 0.7 加在语义块上

子句攒齐后收进 `dis_max`：

```python
{"dis_max": {"tie_breaker": 0.0, "boost": 0.7, "queries": knn_queries}}
```

`tie_breaker: 0.0` 的语义是「取最高分那条子句的分数，其余子句一律不贡献」。这正是多模型共存需要的：两个空间对同一条文档都打了分（一条 chunk 只可能在一个字段上有向量，实际只有一份子句会对它计分，另一份计 0），取最大等于「这条文档在自己所属空间里的相关性」。若把 `tie_breaker` 调成正数，分数就会变成最大值加权混合——对单字段内多路召回是合理的，对跨空间是灾难：无关空间的噪声分会累加进来。

`boost: 0.7` 乘在整个 `dis_max` 上，而不是逐子句乘。好处是无论成功几个空间，语义块的总量级不变；坏处是 boost 与 `tie_breaker` 共同作用后，实际生效权重取决于各空间原始分分布——0.7 只是把语义块的天花板压到关键词块的 0.7 倍量级，并不保证语义恒压过关键词。要在自己的语料上验证这个比例，得看具体命中分布，而不是信注释里「70% weight for semantic search」那句简写。

### 第六步：关键词两路常驻，boost 随语义存活切换

`multi_match` 与前缀匹配不依赖向量，永远进 `should`。变化的是 `multi_match` 的 boost：

```python
"boost": 0.3 if knn_queries else 1.0
```

源码注释把理由写得明白：语义可用时用 0.3 给关键词分「减压」，否则关键词分会被相对抬高的语义分衬得不值钱；语义全灭时把这 0.3 拉回 1.0，让纯关键词分数恢复到它本来的刻度——用户看到的排序不跳变，结果页不因为上游故障而整体改版。前缀匹配的 0.25 两路下都不变，它与 `multi_match` 的相对比例因此在降级前后保持一致。

换句话说，这段代码把降级建模成权重再分配，而不是子句增删：`should` 的构成不变（只是少了第一块）、关键词块的 boost 从 0.3 变 1.0。这种处理让「部分失败」与「全部失败」共用一条路径，前端拿到的结构位置稳定，`warnings` 再负责解释为什么这次的语义面缺了一角。

### 第七步：预先深拷贝降级请求，参数错误原地重发一次

在发送前（且只在查询向量非空时），代码用 `copy.deepcopy(search_body)` 复制整份请求体，再沿已知路径把每个原生 `knn` 子句里的 `num_candidates` 弹掉。如果展开路径时任一层结构对不上（KeyError、IndexError 等），整份副本作废置 `None`——它宁可没有降级路径，也不发出一份结构错位的请求。

首查若抛 `RequestError` 且错误信息（小写后）含 `unknown field [num_candidates]`、并且降级副本存在，就在 `search.query` span 上记 `retried_without_num_candidates: True` 然后重发副本。重试再失败时若命中磁盘空间错误照常转成明确的异常上抛，其余错误记带请求体的日志后原样抛出。磁盘空间错误在首查层同样不重试：容量问题重试一百次也变不出一块盘，代码直接抛 `OpenSearchDiskSpaceError`。

精确打分形态的子句没有 `num_candidates`，深拷贝那次清理对它无操作——降级副本与原请求在该子句上逐字相同。这意味着「一旧一新混合」的请求体在降级后依旧可发，两种形态的存活彼此独立。

### 第八步：通配查询绕开整条语义链，阈值包在最外层

查询字符串去空白后恰好是 `*` 时，`is_wildcard_match_all` 为真：空间发现与向量生成整段跳过，`query_embeddings` 保持空字典，查询体退化成纯过滤或 `match_all`，高亮也不请求——这次调用的目的是拿全量 facet 与统计，而不是找近邻。注意这条旁路只看查询文本本身，不看开关；同样的代码里没有「关掉语义」的显式配置。

### 第九步：请求体定型与降级信号收口，分数不再被二次加工

三路拼进同一份 `search_body` 后，代码没有再动分数。请求体只补三样东西：聚合（`_build_file_facet_aggregations`，与结果页分面共用）、`_source` 投影列表（文件名、类型、页码、正文、归属、三个 embedding 元数据字段等）与 `size: limit`；非通配查询另加 unified 高亮（`text` 字段、片段 200 字符、最多 3 段、`require_field_match: False`——没有字面命中只靠向量进来的文档同样要能渲染，只是不带 `<mark>`）。高亮与排序无关，放在这里是因为它跟 `should` 共用一次往返，不另起请求。

发送层用 `trace_span("search.query", knn_fields=len(query_embeddings), size=limit)` 包住整次首查，回来后把 `hits` 命中数与 `took_ms` 写进同一 span。这样一次慢查询可以在 trace 里直接拆成三段：`search.embed` 段看向量生成花了多久、`search.query` 段看引擎打分花了多久、顶层 trace 看过滤翻译花了多久；`knn_fields` 这个属性还是「这次真正发了几路语义」的现场记录，排查「为什么这批结果没有语义味」时不用先猜空间发现的结果。

结果整形是全链最后一公里：每个 hit 的 `_score` 原样写进结果条目的 `score` 字段，`highlights` 把高亮片段列表摊平，其余字段从 `_source` 逐个取（没有就 `None`）。代码不做 min-max、不做除以 boost 的反运算、不对不同空间的 hit 分别标来源——排序的全部依据在请求发出前就已定死，回来之后只是搬运。这条 passthrough 有一层实际后果：前端若想展示「这条是语义命中还是关键词命中」，手里只有分数和有没有高亮两条线索，没有引擎给的来源标记；「有分无高亮」基本等于纯语义命中，「有分有高亮」则是两路都中，是调用方自己能推的结论，代码不替它断言。

还有两个容易漏看的失败面发生在发送层，第一查能过、第二查未必。降级副本重发若再抛 `RequestError`，代码只对磁盘空间错误再转一层明确异常，其余错误记一条带请求体的日志就原样上抛——这一层不做第二轮「再试一次去掉别的东西」，因为未知参数只可能来自版本差异、已经用掉唯一一次预算；再降级下去就退化成猜参数。首查路径本身则有三条出口：磁盘错误转 `OpenSearchDiskSpaceError`、参数不识别（仅在副本存在时）走重发、其余留日志后上抛。`OpenSearchDiskSpaceError` 本身在 `except` 链上还有单独一臂原样穿透，因为上层可能已经把它处理过一次，不该被当作普通异常重新包装。把这三条出口分开写，等于在代码里承认「三种失败的处置成本完全不同」：容量问题重试无意义、参数问题改一处即可、其余问题留证上抛。

降级信号在响应组装时收口：`failed_models` 非空才在顶层塞 `warnings`，且只有一个元素、三种字段固定（`code` 为 `embedding_unavailable`、`models` 为失败空间名清单、`semantic_search_available` 由 `bool(query_embeddings)` 现算）。文案按全灭与部分失败二选一：全灭时点明「结果只用关键词匹配补位」，部分失败时只说「语义搜索对部分模型已降级」。把信号放顶层而非抛异常的后果是调用方三级入口（REST、agent 工具、内部调用）都只需读同一个键；把 `semantic_search_available` 做成布尔而非计数，是因为前端要做的决策本来就是二选一——弹不弹降级提示——多给一个数字反而逼它再写一遍阈值判断。

分数阈值在这条组装链的最外层生效：`score_threshold > 0` 时把整个 `query_block` 包进 `function_score` 的 `min_score`，只对 hybrid 总分卡门槛，而不是在顶层用 `min_score`——顶层阈值会把 DLS 叠加在每条可见命中上的常量分一起算进去，门槛形同虚设（这一坑在 a07 里单独立页展开）。本页只固定它在组装顺序里的位置：它在 `bool` 之外、从外向内最后套的一层，块内三路的构成与 boost 一概不变；阈值为 0 时连这层壳都没有，默认路径零额外开销。

<figure class="wiki-viz" data-viz="openrag-boost-states" data-kind="state-diff" data-title="有向量与全失败时 should 子句与 boost 的差异：子句构成稳、权重重分配"></figure>

<figure class="wiki-viz" data-viz="openrag-boost-curve" data-kind="curve-plot" data-title="语义权重 0.7 与关键词权重 0.3 的取舍：默认点是混合检索分布上的折中"></figure>

## 一次操作里数据怎么变

拿一个三空间场景走完。索引里有三代向量：OpenAI 的 `text-embedding-3-small`（qualified）、Ollama 的 `nomic-embed-text`（qualified）、一段更早的只有模型名的历史文档（legacy）。用户开着「连接器 = Google Drive」过滤，搜「劳动合同终止补偿金计算」。

| 步 | 动作 | 变化 |
|---|---|---|
| 0 | 翻译过滤、算过滤子句 | `filter_clauses` 一条打 `connector_type`；走内层过滤分支，需要读 mapping |
| 1 | 发现空间（上一页的入口） | `available_spaces` 三个：两个 qualified、一个 legacy |
| 2 | `gather` 并发取向量 | OpenAI 路命中缓存直接返回；Ollama 路首次超时、退避 1 秒后重试成功；legacy 路网关拒配、带 `LlmGatewayError` 一次出局 |
| 3 | 收拢结果 | `query_embeddings` 两项（键为各空间的 `field_identity`）；`failed_models` 一项，`search.embed` span 记 succeeded=2、failed=1 |
| 4 | 读 mapping 判引擎 | 三个字段定义：两字段原生支持内层过滤，其中一份也走原生；条件一致，均产出原生 `knn` 子句并塞入过滤 |
| 5 | 拼 `knn_queries` | 两项原生子句，字段名分别为 `chunk_embedding_openai_text_embedding_3_small`、`chunk_embedding_ollama_nomic_embed_text`，参数同为 k=50、num_candidates=1000 |
| 6 | 组装 `should` | 第 1 位 `dis_max`（tie_breaker 0.0、boost 0.7、两子句）；第 2 位 `multi_match` boost 0.3；第 3 位前缀匹配 boost 0.25 |
| 7 | 包 `bool` | `minimum_should_match: 1`、`filter` 同一份过滤子句；若阈值大于 0，再套 `function_score.min_score` |
| 8 | 预备降级副本 | 深拷贝请求体，弹掉两处 `num_candidates`；首查若报 unknown field 则原地重发这一份 |
| 9 | 发查询、回结果 | 每条 hit 的 `_score` 透传；响应顶层带一条 `embedding_unavailable` warning，`models` 是出局的 legacy 空间名，`semantic_search_available: true` |

第 2 步里三路命运不同，但第 6 步的组装代码完全不知道发生了什么：它只认 `knn_queries` 这个列表。第 3 步的字典大小决定语义块在不在、里面几项；第 4 步的引擎判定决定子句的形态；第 5 步的子句参数全部写死。整个过程没有一处写「2 个空间就该怎么样」——规模变化只表现为列表变长。

### 全失败时同一条路怎么走

假设三路全部失败（比如统一网关维护中）：第 2 步的 `gather` 结果全是异常，`failed_models` 三项，`query_embeddings` 空字典；第 5 步的循环一次不执行，`knn_queries` 是空列表；第 6 步的 `if knn_queries` 不成立，`dis_max` 不进 `should`；`multi_match` 的 boost 取 1.0 而不是 0.3；第 8 步的降级副本因为 `query_embeddings` 为空根本不生成；响应顶层 warning 的 `semantic_search_available` 为假，文案换成「关键词补位」的说法。结果集不清空，只是排序变成纯字面的——这是本页最重要的一条行为契约：语义层挂了，搜索降级而不是消失。

### 碎块输入时前缀那路怎么起作用

用户只打了「劳动」两个字就停手：`multi_match` 按词项 OR 命中所有含「劳动」的 chunk；前缀子句把「劳动合同」「劳动争议」一类的以该前缀开头的短语提上来，boost 0.25 够把它们顶到候选前列但不淹没精确整词命中。这一路与向量无关，降级时同样有效——输入中场景的体验不因 provider 故障而退化。

## 关键取舍

### 取舍一：只取最大值（tie_breaker 0.0），放弃跨空间叠加

代价是多个空间对同一查询的证据不能相加：一条文档即便在两代空间里都属于次优近邻，也只能按它自己那代的最高分计分，另一代的第二近邻信息被丢掉。

换成「求和或加权混合」会怎样：一条只在第三代空间里排第 40 名的文档，可能靠三份平庸分数叠加挤进结果前列，把在自己空间里排第 1 的文档顶下去。而且各空间的分数分布不同，叠加等于用未校准的尺子互相投票。**用「每条文档只按自己那代的最好成绩计分」，换掉「跨空间分数污染」**——`tie_breaker: 0.0` 一行常量完成这笔交易。

### 取舍二：语义失败降级为权重再分配，而不是整页报错

代价是结果可能不完整：缺了一代空间的文档只能靠关键词进来，排位整体偏移，而用户在结果页上感知不到这个偏移（除了 warnings）。

换成「任一空间失败就报错」会怎样：一个 provider 凭据被撤销，整站搜索页 500，连纯关键词查找都用不了——而恰恰在这种故障里，关键词是唯一还能用的路。**用「少一路语义 + boost 顶满」换掉「上游故障传导为用户可见的错误页」**；是否降级、降到什么程度，被 `semantic_search_available` 这个布尔位明确写进响应，前端想提示就有数据可依。

### 取舍三：参数宽容（k=50、候选池 1000）按空间各一份，不共享

代价是延时与候选计算量随空间数线性增长：三个空间就是三个字段各扫 1000 个候选，集群压力成倍放大。

换成「全局共享一个候选池」会怎样：不同字段的候选池要在引擎内部合并，OpenSearch 的 kNN 子句本就不提供这种跨字段共享，只能先各取再合并——那正是 `dis_max` 的做法，但候选量得在应用层先算清。**用「每空间固定窗口、先各取 50 再由 dis_max 择优」，换掉「跨字段候选协调」**；50 与 1000 的比例（20 倍余量）是召回与延时的经验落点，写死在代码里而非暴露成调参项，避免运维误调出一个「候选池小于 k」的无效配置。

### 取舍四：精确打分留作引擎不支持时的后盾，不统一走这条路

代价是两条查询形态并存，一条请求体里可能同时有近似子句与 `script_score` 子句，排序语义要靠引擎端各自打分再比较——近似那份的分是估计值，精确那份是真值，混排时这个差异被默认接受。

换成「全部走精确打分」会怎样：语料里的每条合规文档都要逐条算分，百万级文档一次查询就是一遍全表扫描，延时不可接受。换成「全部强推原生 kNN」会怎样：nmslib 引擎直接拒收内层过滤参数，带过滤的语义搜索整条断掉。**用「按字段引擎能力分发形态」，换掉「要么全慢、要么全断」**；mapping 读不到时默认原生形态，是把判定失败的代价压在观测层而不是服务层。

## 边界与常见误解

**误解一：以为 0.7 与 0.3 是归一化后的比例。** 实际它们是 `dis_max` 与 `multi_match` 上的 boost 乘数，直接乘原始分。两个块谁的原始分分布更大，谁的实际影响就更大；空间切换、度量切换后，0.7 的「实际语义份额」会漂移。这个比例从未被当作统计量校准过，注释里的「70% weight」只是速记。

**误解二：以为某个空间失败，整次搜索会报错或打折打满。** 实际失败被隔离在空间粒度：`return_exceptions=True` 收拢异常，失败只进 `failed_models` 与 span 计数，响应顶层加一条非致命 `warning`。报错只发生在向量全灭之外的层（比如磁盘满）——那时走的是完全不同的异常通道。

**误解三：以为全部语义失败时结果为空。** 实际 `should` 里关键词两路原样保留，只把 `multi_match` 的 boost 从 0.3 抬到 1.0，`minimum_should_match: 1` 由它们满足。排序失去语义维度，但候选集不塌陷。结果里 `score` 的刻度会变，这是预期之内的降级表征，不是 bug。

**误解四：以为 `tie_breaker: 0.0` 是性能选项。** 实际它是正确性选择。`dis_max` 的 tie_breaker 控制最高分之外的子句贡献多少，正数会让跨空间噪声分叠加进总分。性能由 `k` 与 `num_candidates` 决定，和这个常量无关。

**误解五：以为 `num_candidates` 不支持就会整次失败。** 实际发请求前已经深拷贝好一份删掉该参数的副本，`unknown field` 命中时自动重发一次，trace 上留下 `retried_without_num_candidates`。真正无重试的是另一类错误：磁盘空间不足，首查与重查都会直接抛明确的异常，重试不改变容量。

**误解六：以为向量够新就能盖过关键词。** 实际三路并列在 `should` 里，语义块再强也只能影响排序，不能把纯字面命中的文档踢出候选集——`minimum_should_match: 1` 允许任意一路命中即入选。想完全关掉关键词路的心智模型在这里不成立，这是刻意保留的互补结构。

**误解七：以为 `failed_models` 里有名字就说明这次结果不可用。** 实际分两种：还有空间活着时 `semantic_search_available` 为真，只是语义面缺了一角；全灭时才为假。两句文案不同，前端据此决定要不要弹降级提示。只看 `warnings` 存在与否会把「轻微降级」误读成「搜索坏了」。

**误解八：以为过滤子句只管关键词那路。** 实际同一份 `filter_clauses` 有两个落点：原生 kNN 子句内部的 filter（先筛后选近邻）与 `bool.filter`（入围门槛）。精确形态下过滤更靠前——在 `script_score` 的查询体里先筛全集再逐条算分。过滤位置的差异直接改变召回边界，这也是 a04 单独立页的原因。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/services/search_service.py` | `_search` | 全文主角：并发攒向量、拼 kNN、组装三路 should、预备降级副本 |
| `src/services/search_service.py` | `_embed_uncached` | 单空间取向量：网关错误一次出局、瞬时错误三连重试 |
| `src/services/search_service.py` | `_get_vector_field_definitions` | 读索引 mapping 供引擎判定，读不到返回空配置而非抛错 |
| `src/services/search_service.py` | `MAX_EMBED_RETRIES` | 单空间重试上限 3，决定最坏延时 |
| `src/services/search_service.py` | `EMBED_RETRY_INITIAL_DELAY` | 首次退避 1 秒 |
| `src/services/search_service.py` | `EMBED_RETRY_MAX_DELAY` | 退避封顶 8 秒（实际只用到前两档） |
| `src/utils/embedding_fields.py` | `get_embedding_field_name` | 以 `field_identity` 拼出每条 kNN 的物理字段名 |
| `src/utils/embedding_fields.py` | `normalize_model_name` | 模型名归一化为合法字段后缀 |
| `src/utils/embedding_fields.py` | `EmbeddingSpace` | 空间清单的类型，三个标识的来源 |
| `src/services/search_cache.py` | `QUERY_EMBEDDING_CACHE` | 查询向量缓存，键为路由模型与归一化文本 |
| `src/services/search_cache.py` | `normalize_embedding_text` | 只折空白、保大小写，决定缓存键 |
| `src/services/search_cache.py` | `SingleflightTTLCache` | 同键并发合并、失败不留缓存 |
| `src/utils/opensearch_queries.py` | `supports_inner_knn_filter` | 按引擎名判定能否在 kNN 内部过滤 |
| `src/utils/opensearch_queries.py` | `build_exact_filtered_knn_query` | 不支持内层过滤时的精确打分形态 |
| `src/services/llm_gateway.py` | `embeddings` | 向量下发的网关入口（以 `interactive` 通道调用） |
| `src/services/llm_gateway.py` | `LlmGatewayError` | 配置与路由错误，不重试、直接出局 |

## 参考

- [OpenSearch: Disjunction max query](https://docs.opensearch.org/latest/query-dsl/compound/disjunction-max/)：`dis_max` 与 `tie_breaker` 的分数合成语义，是本页取最大值策略的依据。
- [OpenSearch: k-NN search](https://docs.opensearch.org/latest/query-dsl/specialized/k-nn/)：`k` 与 `num_candidates` 的参数语义，以及内层过滤的位置要求。
- [OpenSearch: Multi-match query](https://docs.opensearch.org/latest/query-dsl/full-text/multi-match/)：`best_fields`、`operator` 与模糊档位的组合语义。
- [OpenSearch: Match phrase prefix query](https://docs.opensearch.org/latest/query-dsl/full-text/match-phrase-prefix/)：前缀匹配的展开上限与分词要求。
- [Python: asyncio.gather](https://docs.python.org/3/library/asyncio-task.html#asyncio.gather)：`return_exceptions=True` 把异常作结果回收，是空间级隔离的实现基础。

## 与主核 / AI 的关系

主核的混合排序通常是一条索引一条向量空间，融合层做的事情可以用一个加权公式概括。这一页的工程经验与之相反，四点可迁移：

1. **同质空间里才谈融合，异质空间先隔离再择优。** 多个模型、多种量纲并存时，`tie_breaker: 0.0` 的取最大值比任何加权平均都稳健。先承认「这些分不可比」，再谈「谁的证据更强」，顺序不能反。
2. **降级建模为权重再分配，而不是功能开关。** 把 boost 当作可重分配的预算，故障时预算挪给还活着的路；结构位置不变，调用方的解析逻辑一处不用改。开关式降级适合独立功能，权重式降级适合混合排序。
3. **失败粒度要对齐到最小可恢复单元。** 这里的最小单元是「一个 embedding 空间」；运维动作（换凭据、下线模型）也恰好作用在这些单元上。失败粒度与运维粒度对齐时，告警、名单与恢复路径天然同构。
4. **兼容垫要预先备好，不要失败时现拼。** 删参重发的那份深拷贝在请求发出前就躺在内存里，首查失败只需原地再发一次。凡是「大概率要降级一次」的场景，都值得在成功路径上顺手备一份退路。
