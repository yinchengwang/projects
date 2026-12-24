---
project: quickwit
feature: root-leaf-search-partial-hits
title: "根搜索、叶搜索与部分命中：先找候选和计数，再取回正文"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-proto/protos/quickwit/search.proto
    symbols: [SearchRequest, SearchResponse, LeafSearchResponse, PartialHit]
  - path: quickwit/quickwit-search/src/service.rs
    symbols: [SearchServiceImpl, SearchService]
  - path: quickwit/quickwit-search/src/root.rs
    symbols: [root_search, root_search_aux, search_partial_hits_phase, search_partial_hits_phase_with_scroll, is_metadata_count_request, get_count_from_metadata, fetch_docs_phase]
  - path: quickwit/quickwit-search/src/leaf.rs
    symbols: [leaf_search_single_split, multi_index_leaf_search, single_doc_mapping_leaf_search, simplify_search_request]
  - path: quickwit/quickwit-search/src/collector.rs
    symbols: [IncrementalCollector, QuickwitCollector]
---

# 根搜索、叶搜索与部分命中

## 先讲个场景

用户查今天新增的订单，希望页面显示十条，并返回标题、时间和一个小计。要交付订单正文，先要在各索引分片找到匹配的少量候选；部分命中告诉根“哪个分片、哪个段和位置、排序值是多少”，但它不必先把每份完整订单传回来。根挑选、排序后，才请文档服务返回所选的正文。若某一分片出了错，响应究竟是一个错误、一个说明失败分片的成功回复，还是空的候选列表，还要看这一层怎样汇报。

Quickwit 的 `SearchService` 把这几件事分成 `root_search`、`leaf_search`、`fetch_docs`。用 `search_partial_hits_phase`、`merge_fruits` 和 `fetch_docs_phase` 能沿一条真实路径，区分索引中怎样找候选、哪些字段能排序、哪些量表示成功处理了分片，以及何时才得到展示用文档。REST 的搜索分行与内部滚动、聚合及取字段是不同操作，本页以普通搜索的主要路径为起点。

## 一句话职责

根搜索根据条件规划分片、分派叶搜索并归并部分命中；叶搜索在本节点索引中取得分片候选、计数和聚合中间材料。根根据排好的候选取回文档正文，最后组装响应和可选的滚动状态。

## 机制是什么

### 职责分开：候选的位置不等于文档内容

<figure class="wiki-viz" data-viz="quickwit-f22-root-leaf-stages" data-kind="arch-layers" data-title="根规划与分派、叶本地搜索、根归并及回读正文是多个层次"></figure>

`SearchService` 的接口说明把三种操作分清：根找出待查的 split、调用叶并合并结果；叶对指定的一批 split 本地执行，不取正文，返回 `PartialHit`；`fetch_docs` 从文档服务把位置变成含内容的 `Hit`。候选的 `split_id`、`segment_ord` 和 `doc_id` 是局部的段内地址，不能当作全局唯一的业务 ID。根阶段的命中数、排序信息、部分高亮信息和完整源文不是同一份数据。

根调用超过一次叶搜索时，它的规划与各节点回复是多个工作。索引最新可搜分片、分片内段目录以及文档库正文也并非在根的一次操作中冻结；不同数据版本可能使位置所指的内容需另行核实。普通检索路径不靠重跑原查询来取每条正文。即使响应已有命中和统计，只要取回或聚合还失败，就不能把整个请求理解成所有展示内容都已形成。

### 响应记录的是局部工作，而不是事务状态

<figure class="wiki-viz" data-viz="quickwit-f22-search-counters" data-kind="matrix-grid" data-title="num_hits、成功分片、尝试分片和失败条目要分别阅读"></figure>

`LeafSearchResponse` 含匹配计数 `num_hits`、候选 `partial_hits`、`failed_splits`、`num_attempted_splits`、`num_successful_splits`、可选的聚合中间值及统计。协议明确区别：分片结果成功数量加失败条目是请求范围内的数量，而尝试数量还受重试影响。即使一个叶的 RPC 失败，根也能用其他成功的回复继续合并，另将失败留在部分结果中；其他内部错误会直接让调用的某些阶段失败。同一响应允许带失败分片的计数，不代表每个成功记录 ID 对应的正文已取回，更不代表全平台没有错误。

### 把叶回复交给增量收集器

`IncrementalCollector::add_result` 把收到的叶响应放入增量状态：匹配数相加，尝试与成功分片数相加，失败的条目接到已有列表，部分候选送入按请求键排序的 TopK；有中间聚合时再将其加入。`add_failed_split` 是将单个失败条目登记进来，并不自动把本次搜索转成完整成功。`finalize` 最后形成叶回复，按起始偏移处理候选后返回；已经找到的匹配总数不会因候选被截短而减少。它记录的是搜索的数据流与统计，不是给文档或存储句柄提交数据库事务。

### 从候选中保留根需要的部分

TopK 保存的是需要交出去的位置和排序材料。新增分片会重复把部分候选加入同一集合，靠比较键决定谁留下；同一文档涉及的位置和排序值才是它能否命中的条件，不能改以正文是否存在决定本阶段。容器按划分的匹配总数和候选上限选择保留量；候选超过容量时可减少待传记录，但累计的匹配数依然存在。若某一叶报错，后面的归并函数对该错误怎样处理要看调用链，已收到的数个候选中并不一定都留下了可用于取一代正文的位置。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="quickwit-f22-partial-hit-layout" data-kind="struct-layout" data-title="候选的定位和排序字段，与文档服务中业务 ID 和正文的边界"></figure>

`PartialHit` 的字段包括 `sort_value`、`sort_value2`、`split_id`、`segment_ord`、`doc_id`。后三者组合指分片、该分片内的段与段内位置。`SortByValue` 是可区分无符号整数、有符号整数、浮点和布尔的 oneof。排序字段和排序方向如何用在既有查询计划里，要按请求；没有 universal 的最大值顺序。排序另一路值的短缺、并列和片段或者业务字段的存在条件也不能只从名字推断。个文档在索引与存储中有两种查找方法，`Hit` 能带业务 ID 与源文档中的正文，不能用一个位置猜出它。许多查询在根收到部分候选后仍要执行多段比较，按排序配置的比较方向判断上下界；解析出的文本、命中的高亮小段和其他展示字段只在需要取回或另行汇总时提供。若只需要 `num_hits` 和某个聚合，候选列表可不必形成用户可见页，但索引检查与统计是否读入数据仍要看查询本身。

`num_hits` 是这一层的匹配数，支持把各自的命中计数归并；`num_successful_splits` 与 `num_attempted_splits` 是对搜索中的分片工作的计数。`SplitSearchError` 是失败条目的类型，含错误相关字段。统计中的资源信息另记录时间和内存等，在归并时可加工成根统计。不要让不同单位的数字参与同一个总和：同一匹配文档不会因为各分片贡献了几条候选，就被计作几份文档；对同一 split 的重试也不等于新增的永久分片。这些是对字段的解释，不将具体失败情形都折算成某一个固定整数。

`SearchRequest` 提供查询 AST、索引的匹配条件、`max_hits`、`start_offset`、排序、聚合、时间区间、正文片段和滚动请求，亦有选分片或索引等限制。`SearchResponse` 交付最终 `hits`、总数、聚合数据、失败信息、错误和 scroll ID 等。`scroll_id` 是可携带的入口，滚动上下文会让上一次选择或位置成为后续查询的条件；它不是存储全文或可替代所有请求的分片列表。普通搜索的最终 Hit 也必须依请求输出裁剪或摘录，因此不能以内部所有字段都可见来估用户的返回大小。失败列表则可带若干分片错误，一个分片的名字不是该位置列表中的用户正文标识。结构的字段是否实际有值还应以合法响应的语义为准；空列表可能表示本轮没有需要取回的片段，不会自动证明整个索引为空。

## 怎么实现的

### 根从规划到叶请求

`root_search` 先经规划获得 `split_metadatas` 与叶用的索引元信息；规划在检索实际执行前发生，可观察到待处理的分片数、相关元数据等。超过 `max_splits_per_search` 这样的限制会在派出执行前返回错误，若该配置设置。它再调用根内部阶段、记录耗时并交回结果。`root_search_aux` 没有把每一步成功都合并成一个布尔位，而是在某一步真的返回错误时沿问号传播。

`search_partial_hits_phase` 把满足条件的 split 编成叶任务。`collect_responses` 逐个 `next().await` 取得流中的叶调用结果，遇到错误就在该根阶段传播；取得叶回复后把它们的部分候选、计数和中间聚合纳入合并。因此一个叶返回的结构里可以记录某几个 split 失败并仍被正常收集，与这整次叶调用返回错误是不同的情形。协议允许根、叶操作共享节点，也允许不同节点；因此这两层的完整计算和收集不能一概理解为两个方向相同的事务。

### 不可省略的全局合并是边界

<figure class="wiki-viz" data-viz="quickwit-f22-fetch-sequence" data-kind="sequence-diagram" data-title="根收局部候选、局部最优进入全局比较，然后才读最终所需正文"></figure>

根先拿到若干叶响应，排序器在其候选中作比较。`merge_fruits` 与 `IncrementalCollector` 使用分片身份、段、位置与各自排序值判断相对位置，不取业务字段文本充当排序键。叶中最好的一项不一定进入根最后显示的一批，根只保留所需候选与已有计数。没有取回正文就位的中间阶段，不会因为 `num_hits` 很大而分配等量正文副本。聚合的中间编码可以在叶之间汇总、在根完成，普通匹配与复杂聚合所用累加器并不相同。

`is_metadata_count_request` 的检查有特定前提：AST 是 `MatchAll`、max_hits 为 0、没有时间范围和额外聚合或片段请求等。这时 `get_count_from_metadata` 可从分片元数据填入 num_docs 并产生空候选回复。一般查询即使最终不展示正文，也不一定能这样省掉读取，因为筛选和匹配必须实际计算。部分命中并没有把所有可执行的工作都取消，承担搜索的叶仍处理其负责范围。

### 取正文另有真实读取与错误边界

普通根路径在合并收到的部分命中后把选出的位置交给 `fetch_docs_phase`。它依靠索引资源、分片位置和文档库把文本、业务标识、需要的小段等组装，正文服务与索引分片服务可以是不同处理者。读取文档是第二次操作，不能把一个叶随机选择的旧版本正文绑定到另一个索引的快照。它只有与查询对应的索引版本和位置相符，移到最终响应中的数据才属于那个候选；若有正文缺失或读取失败，错误由这个阶段处理，之前算出的总数并不自动得失。

该查询的 `max_hits` 也可为后续某页而调整，因而叶收到的搜索上限与用户最终看到的条数不一定相同。滚动保留部分候选，后续页、缓存的起始偏移和超时由实际游标与存储处理；这里的 `scroll_id` 不是对全部分片结果的永久快照。

### 节点内、节点间及记录结果

`multi_index_leaf_search` 接已经发来的叶请求，其中包含索引 URI 与分片偏移等。如果缺少自己的 search_request 是错误；随后把 doc mapper 反序列化，经 `JoinSet` 按索引派发任务，有负责相应 split 的叶内部搜索。逐一加入结果时，单个任务返回的业务错误可变为一个失败的 split 条目；连接任务的错误会向上传播，不会一概忽略。所有 handles 收集后再完成增量候选、计数的 finalize。这里的“叶搜索”不是一颗本地训练好的图节点，而是索引检索的一个服务角色。

`leaf_search_single_split` 先看部分结果缓存，命中时直接返回。若可证明只是全匹配计数，还能用 split 的元数据。其余路径可能打开索引、抽取查询、使用查询规划或缓存过滤器，并做所需预读。查询处理中简化请求与实际收集命中有关，不能向用户解释为原先所有输出已保证可选。`single_doc_mapping_leaf_search` 等入口组织对应任务和归并。缓存键考虑数据身份与请求内容，部署不同可以先不同，即使命中缓存也不绕过要处理的范围和参数。

## 一次操作里数据怎么变

假设查一个分片较多的索引，希望输出十条命中，包含标题和小段正文。根先枚举符合条件的 split，再给各叶分片组；叶返回本地的 `PartialHit`、计数和可能需要的聚合信息。假设叶 A 对它负责的段落给出局部第一的订单，叶 B 的专卖商品分数可能更好，根归并时会重新比较两边。这里的部分命中是一组定位和排序材料，不是两张拆开的正文表。`num_hits` 可以很大，而取回多少正文要看最终筛选后的命中数、输出字段与实际返回大小，尚未到取回阶段的内容也不能拿来支持答案。

有了根的选择后，文档读取只针对所需文本、标签或片段。最终某条命中缺一个请求字段，可能是投影、原文档本来无此字段，或是该文档服务取回失败；有候选不等于必然拉回每一列。即便扫描和聚合成功，也不能先假定展示正文都已读出。因为后续取回自己有节点调用、错误和输出参数，只有返回的有效条目与实际字段才代表这一步交付的内容，审计时需区分哪些失败是允许留下的部分结果。

若中途一叶搜索失败，根可能给出一份含其他结果和失败条目的最终响应；若另一错误直接把函数返回为错，就看不到成功响应结构。两种状态下都不应拿看到的条数来声称多一个隐藏分片被搜过。客户端可重试，会增加尝试数而未必增加成功数，服务端收集器要按传入的返回统计处理，不把调用次数直接当作返回的记录。这种区分帮助查日志时判断问题在任务调度、索引读取，还是后来的取正文。

## 关键取舍

- **先传送部分命中再取回正文。** 根比较分片结果所需的是位置、排序值和小部分材料；大字段可只在用户真正需要时再查。代价是最后还要取得正文本体和合并状态，少一份命中就不能对等地说它字段都可用；有些内容读取错误只能后续暴露。滚动会缓存局部选择，不等于省去了后续版本判断。
- **允许叶先局部纳入结果，再根归并。** 可以让叶子只送上限内的候选，不必传全量，根比较后才输出整体最佳。这种局部筛选依赖排序和请求条件；其数量统计不等于上传的候选数。因此响应既有局部并发，也仍需要根的全局阈值、偏移与聚合结果。
- **把正常等待、分片失败和请求失败分层。** 一些部分失败可与完成计数一起返回，另一些错误会放弃整个返回，查询服务能表达需观察的具体范围。代价是调用方必须看结果而非只看 HTTP 状态；重试、不应缺少的索引及滚动状态要分别判断。有效完成的搜索并非保证所有输入源都可用或文档已恢复。

## 边界与常见误解

- **“根拿到每个命中就说明完整文档已读出；PartialHit 与 Hit 只是两个名字。”** 根前半段有位置和排序等，用户正文要经取回。它们的 id 和文本不能互换，隐藏字段也不会因有命中对象就能读出。响应含不同调用阶段计数，有一个成功反馈不能补足未执行的那步。
- **“一个叶一次请求只处理一个 split，叶数等于分片数或者 num_hits 是结果长度。”** 叶可处理多项，根收到接续的回复和聚合后还能失败部分结果。同一分片可能重试，局部命中数与总匹配数、成功及尝试数、最终正文条数都不同。分片分工并不限制只使用一个节点。
- **“成功取回了部分结果，就代表所有分片完成；出现失败列表，整个查询一定没有可用结果。”** 实际返回值是二者都要看的具体结构，记录的错误可能被留在响应、也可能直接变成函数错误。只计数或仅聚合的请求有独立处理。查进程日志要看请求、阶段和哪个 split 失败，不应直接调用另一个全局成功标志。
- **“无正文的查询都是只用元数据；索引候选就证明能取回任意版本。”** 只有特定查询形状可走元数据计数分支，匹配和范围检查可能仍需叶搜索。文档库、段内地址与查询时点也可能改变；索引能定位不意味着稳定地读出同一正文。缓存和 scroll ID 都不自动提供跨节点、跨时间或跨快照一致性的全量保证。

## 源码落点

- `quickwit/quickwit-proto/protos/quickwit/search.proto`：根/叶请求响应、部分命中地址、排序值、计数与失败类型。
- `quickwit/quickwit-search/src/service.rs`：`SearchService` 的根、叶和正文取回职责；服务接口不能凭单一方法名推断全过程。
- `quickwit/quickwit-search/src/root.rs`：`root_search`、根规划与分派、合并、部分命中阶段、元数据计数和取回正文。
- `quickwit/quickwit-search/src/leaf.rs` 以及 `collector.rs`：分片处理、叶内请求合并、局部候选和计数收集、TopK 与聚合状态。

## 参考

- [Quickwit 搜索协议](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-proto/protos/quickwit/search.proto)：`SearchRequest`、`PartialHit`、`LeafSearchResponse` 等定义。
- [Quickwit 搜索服务接口](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/service.rs)：根搜索、本地叶搜索和取文档的并列接口。
- [Quickwit 根搜索实现](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/root.rs)：部分命中归并与正文阶段。
- [Quickwit 叶搜索实现](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-search/src/leaf.rs)：分片读取、并行任务及本地收集。

## 与主核 / AI 的关系

RAG 系统也可采用先召回少量候选、按内容或业务属性排序，再拉取原始文档做回答的流程。要分清这里的检索分数与最终相关性，还要知道部分命中的位置只能取回对应版本；随后将模型答案引用到源文时，应记录文档身份和导致它的那次取回。缓存、滚动、压缩或副本没有使所有数据自动关于同一快照。Quickwit 的根叶职责和分层计数可用于处理失败与延迟观测，但不能单靠命中数或服务返回 200 判断其他搜索库、向量、嵌入或模型具有相同召回和内容一致性。