---
project: meilisearch
feature: search-param-parsing
title: 搜索请求的参数解析：HTTP 参数如何变成 SearchQuery、占位查询与查询图
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch/src/routes/indexes/search.rs
    symbols: [search_with_url_query, search_with_post, DocumentSearch, SearchQueryWithIndex]
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [SearchQuery, SearchQueryWithIndex, SearchParams, prepare_search, perform_search, search_from_kind, is_finite_pagination]
  - path: crates/index-scheduler/src/filter.rs
    symbols: [parse_local_index_filter, parse_filter, parse_filter_array]
  - path: crates/milli/src/search/mod.rs
    symbols: [Search, resolve_query, ExtractedTokens, execute]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [execute_search, resolve_universe, get_ranking_rules_for_placeholder_search, check_sort_criteria]
  - path: crates/milli/src/search/new/ranking_rules.rs
    symbols: [PlaceholderQuery, RankingRuleQueryTrait, RankingRule]
---

# 搜索请求的参数解析：HTTP 参数如何变成 SearchQuery、占位查询与查询图

## 先讲个场景

用户在搜索框里敲下 `pretty flower`，勾选「只要科幻类」，按价格升序翻到第 2 页，同时希望命中的词被高亮。这个意图到了服务端不是一条命令，而是一大把彼此独立的参数：`q`、`filter`、`sort`、`page`/`hitsPerPage`、`attributesToHighlight` 等等。它们从 URL 查询串或 JSON 请求体进来，先被反序列化成一个结构体，再逐项翻译成搜索引擎能消费的中间形态——文本变成查询图、过滤串变成位图表达式、排序串变成 `AscDesc` 列表、分页参数变成一个 offset 与 limit 的二元组。任何一步校验不过，请求在入口就被拒绝，不会带着半合法的参数跑到索引层。

这里有一个必须对正的事实：选题把「缺少 q 时走 match-all 查询的分支」当作图规划，但源码里**没有 `match_all` 这个符号**。真实的分支叫 placeholder search，载体是 `PlaceholderQuery`，由 `get_ranking_rules_for_placeholder_search` 装配规则链。它确实等价于「全匹配 + 只按排序规则排」，但本页一律用源码里的名字，不发明一个不存在的查询类型。自审时把清单当作「讲什么」的提示，而不是「源码里叫什么」的证据。

## 一句话职责

把 HTTP 层的搜索参数收拢成 `SearchQuery`，先校验再翻译成 `milli::Search` 上的查询、过滤、排序与分页配置，并在没有有效查询词时退化成 `PlaceholderQuery` 全匹配，最后交给 `execute_search` 做真正的召回与排序。

## 机制是什么

### 三层各管一段，不互相越界

参数解析横跨三层。`crates/meilisearch/src/routes/indexes/search.rs` 是 HTTP 入口，负责把查询串或 JSON 变成 `SearchQuery`，并套上搜索许可与统计；`crates/meilisearch/src/search/mod.rs` 是编排层，`perform_search` 把 `SearchQuery` 拆开，解析过滤串、调用 `prepare_search` 装配出一个 `milli::Search`，再按 `SearchKind` 分派执行；`crates/milli/src/search/mod.rs` 与 `search/new/` 是引擎层，`resolve_query` 决定这是查询图搜索还是占位搜索，`execute_search` 据此选两套不同的排序规则链。把职责切开的好处是：同一份 `SearchQuery` 可以被 GET、POST、联邦搜索、聊天补全等入口复用，而引擎层根本不认识 HTTP。

### 请求结构体是一张扁平的参数表

`SearchQuery` 用 `#[routes::request]` 宏标注，每个字段挂自己的 `#[request(...)]` 属性，写明默认值与错误码。例如 `q: Option<String>` 缺省为 `None`，`offset`/`limit` 分别用 `DEFAULT_SEARCH_OFFSET()` 与 `DEFAULT_SEARCH_LIMIT()` 填默认，`filter: Option<Value>` 与 `sort: Option<Vec<String>>`，以及 `matching_strategy`、`facets`、`distinct`、`attributes_to_search_on` 等，都各有 `DeserrJsonError<InvalidSearchXxx>` 错误类型。这意味着**非法参数在反序列化阶段就被拒**，而不是等到引擎里才发现——一个写错的 `limit` 类型根本不会走到 `prepare_search`。字段注释也把语义钉死了：`q` 只取前十个词、词会归一化（小写、去口音），省略或留空就是 placeholder search，引号包裹是短语搜索，减号前缀是排除词。

### 占位查询不是「没查询」，而是一种独立的规则链形态

`resolve_query` 对 `self.query` 做 `as_deref().filter(|q| !q.trim().is_empty())`：字段缺失、空串、全是空白，三种情况都直接走 `None`。就算词串非空，`extract_tokens` 把词全建成停用词时 `query_terms.is_empty()` 也返回 `None`，源码注释直接写着 "Do a placeholder search instead"。`execute_search` 收到 `query_graph: None` 时走 `get_ranking_rules_for_placeholder_search`，它遍历索引的排名规则，把 `Words`、`Typo`、`Attribute`、`AttributeRank`、`WordPosition`、`Proximity`、`Exactness` 全部 `continue` 掉——这些规则需要查询才能起作用，占位搜索里只有 `Sort`、`Asc`、`Desc` 留下。所以「空查询按排名规则返回全部文档」这句文档描述，落到代码上其实是「跳过所有查询相关规则，只保留排序类规则」。

<figure class="wiki-viz" data-viz="meilisearch-search-param-searchquery-layout" data-kind="struct-layout" data-title="SearchQuery 中查询词、过滤、排序与分页字段的分组排布"></figure>

## 数据结构长什么样

### SearchQuery：一张宽表，按用途可分成四簇

| 字段簇 | 代表字段 | 下游去向 |
|---|---|---|
| 查询意图 | `q` / `hybrid` / `vector` / `media` / `matching_strategy` | `milli::Search::query`、向量嵌入、匹配策略 |
| 候选收窄 | `filter` / `attributes_to_search_on` / `distinct` | `parse_local_index_filter`、`searchable_attributes`、`search.distinct` |
| 排序分页 | `sort` / `page` / `hits_per_page` / `offset` / `limit` | `AscDesc::from_str`、offset/limit 计算 |
| 结果加工 | `attributes_to_retrieve` / `attributes_to_crop` / `attributes_to_highlight` / `show_matches_position` | 命中文档格式化阶段 |

宽表的好处是入口只有一种形态，GET 与 POST 共用同一份校验规则；代价是字段多、互相有约束，比如 `page`/`hitsPerPage` 会压过 `offset`/`limit`，`show_ranking_score` 会把评分策略从 `Skip` 切到 `Detailed`。

### SearchQueryWithIndex：把 index_uid 内联进来的转发壳

联邦搜索需要「查询 + 索引名 + 联邦选项」三元组，但源码注释明确说明 deserr 与 serde 在 `deny_unknown_fields` 下不支持 `flatten`，于是 `SearchQueryWithIndex` 把 `SearchQuery` 的所有字段**再写一遍**，加上 `index_uid` 与 `federation_options`。为了不让两份结构漂移，代码用 `from_index_query_federation` 与 `into_index_query_federation` 做双向转换，并在后者里留了一句硬提醒：「do not use `..Default::default()` here, rather add any missing field from `SearchQuery` to `SearchQueryWithIndex`」。转换里还有一处归一化：默认值等于 `DEFAULT_SEARCH_OFFSET()`/`DEFAULT_SEARCH_LIMIT()` 时，正向转成 `None`，反向用 `unwrap_or(DEFAULT_SEARCH_*)` 填回——这样「用户显式写了默认值」与「没写」在联邦层不可区分，但跨网络传输时字段更少。

### 过滤与排序的中间形态

`filter` 在 `SearchQuery` 里是 `Option<Value>`，可以是一段字符串，也可以是字符串数组的嵌套结构；`perform_search` 把它交给 `parse_local_index_filter(&filter, Some(&index_uid), features, Code::InvalidSearchFilter)`，后者转给 `parse_filter`，数组形态走 `parse_filter_array`。`sort` 是 `Option<Vec<String>>`，元素形如 `attr:asc`；`prepare_search` 用 `AscDesc::from_str` 逐条解析，解析失败变成 `SortError`。geo 排序写成 `_geoPoint(lat,lng):asc`，引擎侧另有 `Member::Geo` 分支校验 `_geo` 是否被声明为可排序字段。

### SearchParams：编排层真正的输入包

`perform_search` 的签名收的是一个 `SearchParams` 结构而不是一长串参数，里面除 `index_uid` 与 `query` 外，还装着 `search_kind`、`retrieve_vectors`、`features`、`request_uid`、`include_metadata`。把这几项打包的意义在于：它们都不是用户能直接控制的参数，而是由路由层根据实验特性开关、请求头与内部状态补上的上下文。`retrieve_vectors` 会在结果阶段决定是否把 `_vectors` 字段从命中里剥掉；`include_metadata` 来自 `parse_include_metadata_header`，为真时响应里多一段 query_uid、primary_key 等调试信息；`features` 贯穿整个链路，既要检查 `media` 是否需要 multimodal，也要把动态搜索规则的开关传给引擎。把这类「非用户参数」与 `SearchQuery` 分开装，能一眼看清哪些字段来自外部、哪些来自内部。

### ExtractedTokens：解析产物不止一张图

`resolve_query` 从 `extract_tokens` 拿回的 `ExtractedTokens` 是四元组：`query_terms` 是带位置区间的词项列表，`graph` 是刚构造好的 `QueryGraph`，`negative_words` 与 `negative_phrases` 是减号前缀产出的排除项。值得强调的是，查询词与图是**同源同时产出**的：`parse_query` 在最后一个 token 处调 `QueryGraph::from_query`，把词项列表再加工成节点与边，然后把两者一起返回。这保证了图里的节点一定能在词项列表里找到对应项，不会出现「图引用了不存在的词」这种中间状态。负词不进图，而是单独走位图求差，这也是为什么 `used_negative_operator` 要单独记进 `ResolvedQuery`——它影响后续是否把某些规则的候选集合重新放开。

### 两条规则链的形态差异

`execute_search` 的两条分支最终产出同一个 `BucketSortOutput { docids, scores, all_candidates, degraded }`，差异只在进入桶排之前的形状。查询图形分支：完整规则链 + `resolve_universe` 把图解析成候选位图，再与传入的 universe 求交；占位分支：只含排序类规则 + 不做求交，直接把整个 universe 交给桶排。换句话说，占位分支不是「另一套引擎」，而是同一套桶排喂了不同的规则集合与不同的候选来源。`RankingRuleQueryTrait` 是让这种复用成立的关键抽象：它本身没有任何方法，只是个标记 trait，`PlaceholderQuery` 与 `QueryGraph` 都实现它，于是 `RankingRule<'ctx, Query>` 能对两种查询形态各实例化一份。

<figure class="wiki-viz" data-viz="meilisearch-search-param-placeholder-flow" data-kind="flow-chart" data-title="q 缺失、空白或全是停用词时走向 PlaceholderQuery 的分支"></figure>

## 怎么实现的

### 路由入口：GET 与 POST 两条路，同一个出口

`search_with_url_query` 接 `AwebQueryParameter<SearchQueryGet, DeserrQueryParamError>`，先 `params.into_inner().try_into()` 把 GET 结构转成 `SearchQuery`；`search_with_post` 接 `AwebJson<SearchQuery, DeserrJsonError>`，直接 `params.into_inner()`。两者随后做同样的事：取 `search_queue.try_get_search_permit` 限流、用 `DocumentSearch::new` 构造检索对象、把请求包成 `SearchQueryWithIndex::from_index_query_federation(index_uid, query, None)`、调 `execute_single`。若 `index_scheduler.features().legacy_search()` 为真，则走 `legacy_search_with_url_query` / `legacy_search_with_post` 旧分支。两条入口共享一套参数结构体，是这里最值得借鉴的接口设计。

### 编排层：perform_search 的四步

`perform_search` 拿到 `SearchParams`（含 `index_uid`、`query`、`search_kind`、`retrieve_vectors`、`features`、`request_uid`、`include_metadata`），依次做四件事：开读事务 `index.read_txn()` 并算 `search_deadline`；读 `fields_ids_map`；把 `query.filter.take()` 交给 `parse_local_index_filter` 得到 `Option<IndexFilter>`，同时把 `inline_rule.take()` 变成规则预览；最后调 `prepare_search` 装配 `milli::Search`，再交给 `search_from_kind`。`take()` 的使用很关键——过滤与内联规则从 `query` 里移走后，后面的 `SearchQuery` 解构才能把其余字段原样用于结果格式化，避免同一份数据既参与查询又参与响应而被重复消费。

### prepare_search：把宽表逐项刷到 Search 上

`prepare_search` 先 `index.search(rtxn, index_uid, fields_ids_map, before_search, progress)` 造出 builder，然后逐项设置：`deadline`、`ranking_score_threshold`、`distinct`；按 `SearchKind` 分派——`KeywordOnly` 仅在 `query.q` 为 `Some` 时调 `search.query(q)`；`SemanticOnly` 用显式 `query.vector`，否则把 `q`/`media` 组合成 `milli::vector::SearchQuery::Text` 或 `Media` 交给 embedder；`Hybrid` 同时设文本与语义。接着 `attributes_to_search_on` → `search.searchable_attributes`，`matching_strategy` → `terms_matching_strategy`，`locales` → `search.locales`。评分策略由 `show_ranking_score`/`show_ranking_score_details`/`ranking_score_threshold` 决定是否 `Detailed`，否则 `Skip`。

分页是这一段最容易踩坑的换算：`is_finite_pagination()` 看 `page.or(hits_per_page).is_some()`；若为真，limit 取 `hits_per_page`，page 先 `checked_sub(1)` 再乘 limit 得 offset（page 为 0 时直接给 `(0, 0)`，即返回空）；否则用原始 `offset`/`limit`。两者最后都被 `max_total_hits` 钳制：offset 取 `min(offset, max_total_hits)`，limit 取 `min(limit, max_total_hits.saturating_sub(offset))`，防止用户一次拉走超过索引上限的文档。

### 入口校验：排序字段未声明就直接报错

`check_sort_criteria` 在 `execute_search` 的第一行被调用。它先确认索引的排名规则里含 `Criterion::Sort`，缺失返回 `UserError::SortRankingRuleMissing`；再逐个 `sort_criteria` 检查字段是否在 `sortable_fields` 中，不在就返回 `InvalidSearchSortableAttribute`（附上合法字段与隐藏字段列表）。geo 分支单独检查 `_geo` 是否被声明。这类校验放在引擎入口而非路由层，是因为只有引擎读得到索引设置——路由层只认参数类型是否合法，引擎层才认参数值是否符合这个索引的配置。

### 引擎分派：execute_search 的两条规则链

`execute_search` 用 `if let Some(query_graph) = query_graph` 分叉。有查询图：先 `get_ranking_rules_for_query_graph_search` 装配完整规则链，再用 `resolve_universe` 把查询图解析成候选位图并与 universe 求交，最后 `bucket_sort` 逐桶排序。没有查询图：用 `get_ranking_rules_for_placeholder_search` 得到只含排序类规则的链，把 `&PlaceholderQuery` 传给同一个 `bucket_sort`。两条路共用桶排与 `BucketSortOutput` 结构，差异集中在「有哪些规则」与「候选位图从哪来」——这也是 `RankingRuleQueryTrait` 存在的意义：`PlaceholderQuery` 与 `QueryGraph` 都实现它，同一套 `RankingRule` 泛型能对两者复用。

### 从请求到查询图：extract_tokens 只负责产出材料

`resolve_query` 对非空 `q` 调 `extract_tokens(ctx, query, Some(words_limit), locales.as_ref())`，拿到 `ExtractedTokens { query_terms, graph, negative_words, negative_phrases }`。负词与负短语先各自解析成位图并从 universe 里减掉，再判断 `query_terms` 是否为空：全停用词时退化为占位搜索，否则把 `(graph, query_terms)` 传下去。`graph` 的类型正是 `QueryGraph`——也就是下一页要展开的词项节点与连接边结构。参数解析层不碰图的内部构造，只负责决定「用不用这张图」。

<figure class="wiki-viz" data-viz="meilisearch-search-param-route-sequence" data-kind="sequence-diagram" data-title="搜索请求从 HTTP 路由经编排层到搜索引擎的调用时序"></figure>

## 一次操作里数据怎么变

看两个请求在同一索引上的走向。索引有三个可搜索字段，排名规则是默认的 `words, typo, proximity, attribute, sort, exactness`，`price` 已声明为可排序字段。

**请求甲：** `GET /indexes/books/search?q=pretty+flower&filter=genre%3Dsci-fi&sort=price%3Aasc&page=2&hitsPerPage=10`。URL 串被 `AwebQueryParameter` 收进 `SearchQueryGet`，`try_into()` 得到 `SearchQuery`：`q=Some("pretty flower")`，`filter=Some("genre=sci-fi")`，`sort=Some(["price:asc"])`，`page=Some(2)`，`hits_per_page=Some(10)`，其余字段取默认。`from_index_query_federation` 把等于默认值的 offset/limit 归一成 `None`。`perform_search` 把过滤串解析成 `IndexFilter`，`prepare_search` 把 `q` 刷进 `milli::Search`，把 sort 串解析成 `AscDesc`，按有限分页算出 `offset=10, limit=10`。引擎侧 `resolve_query` 分词得到两个词项与一张 `QueryGraph`，`execute_search` 选完整规则链、`resolve_universe` 求候选，桶排后取第 11–20 条文档；`hits_per_page` 让响应带 `totalHits` 而不是 `estimatedTotalHits`。

**请求乙：** `POST /indexes/books/search` 只带 `{"filter":"genre=sci-fi","sort":"price:asc"}`。`SearchQuery.q` 留在默认值 `None`，`page`/`hits_per_page` 也是 `None`，`is_finite_pagination()` 为假，走 `offset`/`limit` 默认分页。`resolve_query` 的 `filter(|q| !q.trim().is_empty())` 直接把 `None` 变成占位分支，`query_graph` 为 `None`。`get_ranking_rules_for_placeholder_search` 跳过 words/typo/proximity 等规则，只留 `Sort`；`bucket_sort` 对全量候选按价格升序分桶，返回第一页。过滤仍然生效——占位搜索不是「忽略一切参数」，只是没有文本查询条件。

**请求丙：** 同上但 `q="the"`，且 `the` 是停用词。`extract_tokens` 产出的 `query_terms` 为空，源码走的是和「缺 q」同一个 `None` 出口，结果与乙一致。这正是「全停用词查询退化成占位搜索」的落点。

**请求丁：** `POST` 带 `{"q":"flower","sort":"rating:asc"}`，但索引只声明了 `price` 可排序。参数类型完全合法，`prepare_search` 也能把 `rating:asc` 解析成 `AscDesc`，但真正执行时 `execute_search` 第一行的 `check_sort_criteria` 发现 `rating` 不在 `sortable_fields` 里，返回 `InvalidSearchSortableAttribute`，并把合法字段列表与隐藏字段列表一起带进错误响应。这条路径说明「参数语法合法」与「参数值对这个索引合法」是两个独立关卡，分处编排层与引擎层。注意错误来自引擎而非路由：路由只负责把字符串解析成 `AscDesc`，它并不知道这个索引声明了哪些可排序字段——那张表只有引擎在读事务里才拿得到。

再看一眼请求甲的响应形状。因为带了 `page` 与 `hitsPerPage`，`is_finite_pagination()` 为真，响应里出现 `totalHits` 与 `totalPages` 而不是估算值；`show_matches_position` 若为默认假，`_matchesPosition` 不出现；若请求另有 `attributesToHighlight`，格式化阶段才会在 `_formatted` 里插入标签。也就是说，参数解析的产出不只在查询阶段消费，一部分字段一路留到响应格式化阶段才被读——这正是 `perform_search` 要用解构后的 `SearchQuery` 字段（而不是提前丢掉原结构）的原因。

最后补一个分页换算的边界。如果请求只带 `page=0&hitsPerPage=10`，`page.checked_sub(1)` 得到 `None`，`map_or((0, 0), ...)` 直接给出 offset=0、limit=0——引擎仍会走完整的候选解析，但返回零条文档，且因为 `is_finite_pagination()` 为真，响应带的是精确的 `totalHits`。这与「完全不传分页参数」并不相同：后者走默认 offset/limit，返回 `estimatedTotalHits`。

## 关键取舍

### 宽表结构体 vs. 按阶段拆分的多个结构

`SearchQuery` 把三十多个参数放在一层，配合 `#[routes::request]` 自动生成校验与 OpenAPI schema。收益是 GET/POST/联邦三套入口只维护一份字段定义，错误码也一一对应；代价是转换函数里必须手写字段搬运，`from_index_query_federation` 与 `into_index_query_federation` 各有一长串 `q, offset, limit, ...` 解构，字段变更时要同步改三处。源码用编译期穷尽解构（把结构体解成命名变量）当护栏：新增字段但没写进转换函数时，Rust 编译器会报错——这比运行时断言更可靠。

### 默认值归一化放在联邦边界

offset/limit 在 `SearchQuery` 里是必填 `usize`，在 `SearchQueryWithIndex` 里却是 `Option<usize>`。转换时把「等于默认值」折叠成 `None`，反向再展开。这让联邦请求跨网络传播时不携带无意义的默认分页值，也让「是否显式指定」在联邦层不可见——这是有意的损失，因为这一层只关心实际生效的分页。

### 占位搜索保留过滤与排序，丢掉的只是查询相关规则

如果空查询直接返回「未按任何规则排序的全部文档」，用户体验会很差；如果强行套完整规则链，words/typo 这些规则在没有查询词时无从计算。源码选中间路线：保留 sort，跳过所有依赖查询的规则。结果是「只过滤、纯排序」场景既有确定顺序，又不做无用计算。

### 校验分层：类型在入口，配置在引擎

`DeserrJsonError<InvalidSearchXxx>` 在反序列化层拦住类型错误；`check_sort_criteria` 在引擎入口拦住「字段没声明可排序」这类与索引配置相关的错误。两层都不重复对方的活：路由层读不到索引设置，引擎层不必再解析一遍 JSON。

## 边界与常见误解

**误解一：把占位搜索写成 `match_all` 查询。** 源码没有这个名字。分支载体是 `PlaceholderQuery`，装配函数是 `get_ranking_rules_for_placeholder_search`，日志步骤叫 `PlaceholderRanking`。

**误解二：以为空 `q` 会忽略过滤和排序。** 不会。占位分支只跳过依赖查询词的排名规则，`filter` 与 `sort` 照样在 `prepare_search` 里被刷到 `milli::Search` 上。

**误解三：以为 `page` 与 `offset` 同时生效。** `SearchQuery::is_finite_pagination()` 只看 `page`/`hits_per_page`；一旦为真，`offset`/`limit` 被完全忽略，改走 `page.checked_sub(1) * hitsPerPage` 的换算。

**误解四：以为 `limit` 可以无限大。** `prepare_search` 把 offset 与 limit 都用 `max_total_hits` 钳制，索引的 pagination 设置是硬上限。

**误解五：以为非法 sort 在路由层就被拒。** 类型错误（不是 `attr:asc` 形状）在 `AscDesc::from_str` 处报错；「字段未声明可排序」则在引擎侧 `check_sort_criteria` 才被拒，两处错误码不同。

**误解六：以为 `SearchQueryWithIndex` 是 `SearchQuery` 的字段引用。** 它不是，而是字段逐字复制的第二份结构，靠 `from_index_query_federation` / `into_index_query_federation` 与编译期穷尽解构保证不漂移。

**误解七：以为负词（`q="-cat"`）会进入查询图。** 不会。`parse_query` 把减号后面的词放进 `negative_words` 或 `negative_phrases`，`resolve_query` 单独解析成位图并从 universe 减去；图里只有正向词项。这是为什么 `used_negative_operator` 要单独记录——它不属于图的拓扑。

**误解八：以为 `page=0` 和「不传分页」等价。** 不等价。前者触发有限分页，`checked_sub(1)` 失败后 limit 取 0，返回零条但带 `totalHits`；后者走默认 offset/limit 并返回 `estimatedTotalHits`。

**误解九：以为 `filter: None` 表示「不过滤」。** `perform_search` 里 `query.filter.take()` 得到 `None` 时确实不下传过滤，但索引还有 auth filter 与联邦过滤的可能来源；参数层为空不等于整条链路没有过滤条件，只是这一层没加。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/meilisearch/src/routes/indexes/search.rs` | `search_with_url_query` / `search_with_post` / `DocumentSearch` | GET/POST 入口与搜索许可 |
| `crates/meilisearch/src/search/mod.rs` | `SearchQuery` / `SearchQueryWithIndex` / `SearchParams` | 请求结构与联邦转发壳 |
| `crates/meilisearch/src/search/mod.rs` | `prepare_search` / `perform_search` / `search_from_kind` | 参数装配与搜索种类分派 |
| `crates/index-scheduler/src/filter.rs` | `parse_local_index_filter` / `parse_filter_array` | 过滤串解析 |
| `crates/milli/src/search/mod.rs` | `resolve_query` / `ExtractedTokens` / `execute` | 查询图或占位查询的判定 |
| `crates/milli/src/search/new/mod.rs` | `execute_search` / `resolve_universe` / `check_sort_criteria` | 两条规则链与入口校验 |
| `crates/milli/src/search/new/ranking_rules.rs` | `PlaceholderQuery` / `RankingRuleQueryTrait` | 占位查询类型与规则泛型约束 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/meilisearch/src/search/mod.rs` 的请求装配与 `crates/milli/src/search` 的查询判定。
- [Meilisearch 官方文档：搜索参数](https://www.meilisearch.com/docs/reference/api/search)：`q`、`filter`、`sort`、分页参数的对外语义。
- [deserr 库](https://github.com/meilisearch/deserr)：`#[request(default, error = ...)]` 属性如何生成默认值与错误码。

## 与主核 / AI 的关系

主核 `engine/db/` 的查询入口把 SQL 语义一次解析成执行计划，meilisearch 则把一次 HTTP 搜索摊成「宽表参数 → 分阶段翻译 → 两种规则链」的流水线。三条做法对 agent 工程可直接借用。

1. **入口结构体既做校验又做文档。** `#[request]` 属性同时产出默认值、错误码与 OpenAPI schema，避免「文档写一套、代码跑另一套」。给 agent 暴露工具调用参数时，同样应让一份 schema 同时驱动校验与提示词说明。
2. **让「没有查询」成为一等公民。** 占位搜索不是错误分支，而是换一套规则链继续工作。agent 的检索工具在用户没给关键词时，也应该明确退化为「按过滤与排序返回候选」，而不是空手报错。
3. **跨层传参要在边界归一化。** offset/limit 在联邦边界折成 `Option` 再展开，既减少传输噪声，又保持了内部结构的简单。agent 在多轮工具调用间传递配置时，同样可以在边界上把「等于默认值」折叠掉，但要在收端明确展开，避免下游拿到半套配置。
