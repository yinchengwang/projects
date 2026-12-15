---
project: typesense
feature: run-search-pipeline
title: 一次 search 请求的多阶段流水线：从分词、候选到 Topster 的固定顺序
page_type: feature
schema_version: 2
refs:
  - path: src/index.cpp
    symbols: [run_search, do_filtering, fuzzy_search_fields, do_infix_search, compute_facet_infos, aggregate_topster, search_candidates, process_curated_ids, RETURN_CIRCUIT_BREAKER]
  - path: src/collection.cpp
    symbols: [search, parse_search_query, process_filter_overrides, populate_result_kvs, field_query_tokens]
  - path: src/collection_manager.cpp
    symbols: [do_search, get_collection, RANK_TOKENS_BY, MAX_SCORE, FREQUENCY]
  - path: include/index.h
    symbols: [search_args, token_t, tok_candidates, query_tokens_t, search_field_t, FIELD_LIMIT_NUM, COMBINATION_MIN_LIMIT, COMBINATION_MAX_LIMIT, MAX_CANDIDATES_DEFAULT]
  - path: include/topster.h
    symbols: [Topster, KV, MAX_SIZE]
---

# 一次 search 请求的多阶段流水线：从分词、候选到 Topster 的固定顺序

## 先讲个场景

一个用户在电商站搜索框里敲入“无线 蓝牙 耳机”，URL 里同时带着 `filter=price:<300`、`facet_by=brand`、`sort_by=popularity:desc`、`per_page=20`。用户只看到一页结果，引擎却在后台做了十几件事：把查询按每个 `query_by` 字段切词、为每个词在 ART 树上找精确与前缀与纠错候选、把候选词的倒排表求交、对每个命中文档算文本分与排序分、用 filter 收窄、把 facet 计数汇总、最后只留前 20 条。这些事必须按固定顺序做：先算 filter 才能知道哪些文档根本不用打分；先枚举候选组合才能知道要交哪些倒排表；先打分才能往 Topster 里放。顺序错了不只是慢，还会得到错误结果——把被 filter 排除的文档算进 facet 计数，或把置顶文档重复计分，都是真实会发生的 bug。这一页把这条固定顺序从头走一遍，指出每一步的输入、输出以及它为什么必须排在这个位置。

## 一句话职责

把一次带 q/filter/facet/sort 的 search 请求，按“参数归一 → 过滤 → 候选枚举 → 倒排求交与打分 → Topster 汇总 → facet 统计”的固定阶段依次执行，任何阶段发现结果已够或超时就短路返回，最终只输出前一页。

## 机制是什么

### 三层职责边界

`CollectionManager::do_search` 负责 HTTP 参数解析：它把 `rank_tokens_by` 翻译成 `token_order`（`DEFAULT_SORTING_FIELD` 映射为 `MAX_SCORE`，`FREQUENCY` 映射为 `FREQUENCY`），把未指定的 `max_candidates` 填成默认档——普通搜索是 `MAX_CANDIDATES_DEFAULT`（4），`exhaustive_search` 时抬到 `COMBINATION_MAX_LIMIT`（10000）——再调 `get_collection` 找到集合。`Collection::search` 负责集合级校验与查询切词：它检查 `query_by` 是否为空、权重数量是否匹配、`group_limit` 是否越界，然后 `parse_search_query` 把原始查询拆成包含词、排除词、短语、同义词，跑 `process_filter_overrides`，把结果填进 `field_query_tokens`，最后 new 一个 `search_args`。`Index::run_search` 只是把 `search_args` 的几十个字段逐个展开传给 `Index::search`——它不做事，是三层之间的适配层。理解这层边界，才知道调一个参数时该去哪层找。

### 一个总开关控制整条流水线

`RETURN_CIRCUIT_BREAKER` 是一个宏，在 `search_all_candidates`、`search_candidates`、`fuzzy_search_fields` 这几个长循环里被反复调用：它比较当前时间与 `search_begin` 的差值，一旦超过 `search_stop_ms` 就置 `search_cutoff = true` 并直接从当前函数返回。这意味着超时不会抛错，而是让流水线“提前收工”——已经进 Topster 的结果照样返回，只是没扫完。调用方通过 `search_params->search_cutoff_ms` 把超时预算传下来，`Collection::search` 在构造期把它写进线程局部的 `search_stop_ms`。这就是为什么一个大查询可以既“很快返回”又“结果不是全局最优”：总开关在各阶段循环里统一生效，不需要每阶段自己实现超时。

### 阶段之间靠集合传递

相邻阶段不传文档对象，传的是三类集合：ID 数组（如 `filter_ids`、`all_result_ids`、`excluded_result_ids`）、候选数组（`token_candidates_vec`、`query_suggestion`）、以及收集器 `Topster`。`do_filtering` 输出 `filter_ids`，它作为 `result_iter_state_t` 的一部分喂给倒排求交；求交回调里每命中一个 `seq_id` 就调 `score_results` 生成 `KV` 塞进 `Topster`；facet 阶段再把 `all_result_ids` 切片分给线程池。这种“集合作为契约”的设计让每个阶段可以独立替换——比如把 wildcard 查询换成普通查询，后面的 facet 阶段完全不用改。

<figure class="wiki-viz" data-viz="typesense-run-search-stage-flow" data-kind="flow-chart" data-title="run_search 从分词到 Topster 的阶段划分：filter 先行、facet 收尾"></figure>

## 数据结构长什么样

### search_args：一次搜索的输入与输出总容器

`search_args` 定义在 `include/index.h`，构造时接收近四十个参数：输入侧有 `field_query_tokens`、`search_fields`、`filters`、`facets`、`sort_fields_std`、`num_typos`、`prefixes`、`infixes`、`num_typos`、`drop_tokens_threshold`、`typo_tokens_threshold`、`group_by_fields`、`max_candidates`、`concurrency`、`search_cutoff_ms`；输出侧有 `topster`、`curated_topster`、`all_result_ids_len`、`searched_queries`、`qtoken_set`、`raw_result_kvs`、`override_result_kvs`、`groups_processed`。构造体把它们全部登记为成员，析构负责释放自己 new 出来的对象。把它当成一个“搜索事务上下文”就对了：上层只跟这个对象打交道，所有阶段从它读配置、往它写结果，阶段之间不直接互相调用。

### field_query_tokens 与 query_tokens_t

每个搜索字段对应一个 `query_tokens_t`，里面四个向量：`q_include_tokens`（要命中的词，每个是带 `position`、`value`、`is_prefix_searched`、`root_len`、`num_typos` 的 `token_t`）、`q_exclude_tokens`（排除词）、`q_phrases`（短语）、`q_synonyms`（同义词展开）。非 pre-segmented 查询只在第 0 个字段上跑一次 `parse_search_query`，然后把它整体复制到其余字段——这意味着各字段共享同一份切词结果，但各自维护自己的 ART 索引。`num_search_fields` 取字段数与 `FIELD_LIMIT_NUM`（100）的较小值，字段再多也只搜前 100 个。

### 阶段间的中间集合

`filter_ids` 是过滤后的候选 seq_id 数组；`excluded_result_ids` 是排除词命中的 ID 与 `curated_ids_sorted` 的并集，作为“不许重复计分”的黑名单；`token_candidates_vec` 是每个 token 的候选词数组，长度等于查询词数，组合数是各数组长度的乘积；`all_result_ids` 是所有阶段命中的 seq_id 并集，供 facet 统计；`searched_queries` 记录每轮实际使用的叶子组合，供高亮反查。这些集合的大小决定了后续开销——`max_candidates` 限制的是候选词数量而非文档数量，而 `COMBINATION_MIN_LIMIT`（10）与 `COMBINATION_MAX_LIMIT`（10000）限制的是组合枚举轮数。

### 中间集合为何不用文档对象

各阶段传的是整数 ID 数组与叶子指针，而不是完整的 JSON 文档。原因有两层：一是打分只需要文档里几个可索引字段（数值排序值、geo 坐标、数组标记），这些都预先编码进 `field_values` 或倒排表的 offset 里；二是完整文档存在 RocksDB，取回要反序列化，搜索热路径不值得为每条候选付这个成本。只有在结果装配完毕、客户端要求返回原文时，`Collection::search` 才按 seq_id 从 store 取回文档 JSON。这种“搜索期只碰索引结构、装配期才碰原文”的分工，决定了中间集合全是可以放进连续数组的 32 位整数，也决定了 facet 计数为什么能直接在 ID 数组上做而不用解析文档。

### 黑名单是集合运算的产物

`excluded_result_ids` 不是一个写死的列表，而是 `exclude_token_ids`（排除词命中的文档）与 `curated_ids_sorted`（置顶文档）的 `ArrayUtils::or_scalar` 并集。置顶文档之所以进黑名单，是因为它们已经单独进了 `curated_topster`，不能再参与普通文本打分，否则结果里会出现两条同一个文档。黑名单以 `result_iter_state_t` 的形态传进倒排求交器，求交器推进游标时跳过其中的 ID——这是一个“流式过滤”而非“打分后过滤”，保证同一文档从第一次命中起就不会被重复计分。理解这一点，才能明白为什么 f07 的 `or_iterator_t` 和 f08 的 `id_list_t` 都把 excluded 作为构造参数。

<figure class="wiki-viz" data-viz="typesense-search-call-chain" data-kind="sequence-diagram" data-title="CollectionManager → Collection → Index 的调用链：参数在三层间如何变形"></figure>

## 怎么实现的

### 第一步：manager 解析 HTTP 参数

`CollectionManager::do_search` 从 `req_params` 里取 `collection`、`q`、`query_by`、`filter_by` 等字段，逐项转成强类型。`token_order` 的翻译在末尾：`rank_tokens_by` 等于 `DEFAULT_SORTING_FIELD` 时取 `MAX_SCORE`，等于 `FREQUENCY` 时取 `FREQUENCY`。`max_candidates` 为 0 时按 `exhaustive_search` 二选一填默认值。这一步不碰索引，只做“字符串到结构体”的归一化，调用 `get_collection` 拿到集合的加锁视图后把其余参数交给下一层。

### 第二步：collection 校验并切词

`Collection::search` 先设线程局部的 `search_stop_ms`、`search_begin`、`search_cutoff`，然后做一批快速拒绝：无 `query_by` 返回 400，权重数量不符返回 400，`group_limit` 越界返回 400，排序字段数量与 typo 数量不符也会拒绝。接着按是否 `pre_segmented_query` 分两条路切词；非预切词路径调 `parse_search_query` 产出包含词、排除词、短语，再调 `index->process_filter_overrides` 让 override 规则先改写查询与过滤器——源码注释明确说这个顺序很重要，必须在同义词之前。

### 第三步：run_search 只是参数展开

`Index::run_search` 的函数体没有逻辑：它把 `search_params` 的字段逐个取出，按 `Index::search` 的形参顺序传下去。这是三层架构里最薄的一层，存在的意义是让 `search_args` 与内部 `search` 函数解耦——将来给 `search` 加参数时，只要改这两个函数，不用动 `Collection::search` 的调用点。读源码时很容易忽略它，但它正是“上层不需要知道索引内部有多少参数”的边界。

### 第四步：search 先拿读锁并求 filter

`Index::search` 开头取 `shared_lock lock(mutex)`，整个搜索期间持有读锁，与批量写入互斥。然后立刻 `do_filtering` 把 filter 表达式求值成 `filter_ids`。如果 filters 非空而 `filter_ids_length == 0`，直接 `return`——连候选都不枚举。把过滤放在最前面是整条流水线的第一个剪枝点：被过滤掉的文档既不会进倒排求交，也不会进 facet 计数，更不会占 Topster 的槽位。

### 第五步：处理置顶与隐藏

`process_curated_ids` 把 `included_ids`（置顶）与 `excluded_ids`（隐藏）分开处理：置顶项进 `curated_topster` 并登记到 `included_ids_map`，隐藏项与排除词的命中合并成 `excluded_result_ids`。随后 `curated_ids_sorted` 被排好序，作为后续倒排求交的黑名单。注意置顶结果走的是独立收集器，最后与正常结果拼接——这样“置顶”不会被文本相关性分数挤掉，也不会因为 filter 而被误删（`filter_curated_hits` 开关决定是否让 filter 作用于置顶项）。

### 第六步：短语与排除词先于候选枚举

若查询含短语，`do_phrase_search` 在已有 `filter_ids` 上再收窄一次，收窄到空就直接返回。`handle_exclusion` 计算排除词命中的 ID，与 `curated_ids_sorted` 做 `or_scalar` 得到最终黑名单。这两步必须早于候选枚举：短语相当于一个额外的与条件，排除词相当于一个非条件，提前把它们折进过滤器，后面的每个候选组合都自动继承这些约束，不必在每个组合里重算。

### 第七步：排序映射先行

`populate_sort_mapping` 把 `sort_fields_std` 拆成三样东西：`sort_order[3]`（每项 1 或 -1）、`geopoint_indices`（哪些排序项是 geo 距离）、`field_values`（seq_id 到排序值的映射数组）。这一步必须在打分之前，因为 `score_results` 要用它决定 `scores[3]` 每一槽放什么值、是否取负。没有排序映射，打分函数就只能算文本分，没法把 `popularity` 或 geo 距离塞进同一个比较元组。

### 第八步：wildcard 与 synonym 两条入口

若第一个包含词是 `*`，走 `search_wildcard`：它不需要 ART 候选枚举，直接按过滤后的 ID 集合打分。非 wildcard 路径先做同义词归约：`synonym_index->synonym_reduction` 把同义词展开成多组 token，每组追加到 `all_queries`，同时记下 `syn_orig_num_tokens`——这个数字后面会覆盖 `unique_tokens_found`，让同义词查询的分数按原查询词数计算，而不是按展开后的词数虚高。

### 第九步：fuzzy_search_fields 枚举候选

主查询走 `fuzzy_search_fields`：它为每个 token 在多个字段上跑 `art_fuzzy_search`，把找到的叶子收进 `tok_candidates` 的 `candidates` 数组，连同 `token`、`cost`、`prefix_search` 一起 push 到 `token_candidates_vec`。当所有 token 都有候选（长度等于查询词数）时，调用 `search_all_candidates` 进入组合阶段。长循环开头有 `RETURN_CIRCUIT_BREAKER`，超时就整体返回。这里的关键认知是：候选是“词”级别的，不是“文档”级别的；一个 token 可能有几十个候选词，但真正要交的倒排表由后面选中的组合决定。

### 第十步：search_all_candidates 裁剪候选

若最后一个 token 的候选数超过 `max_candidates`，`search_all_candidates` 先做一轮裁剪：调 `find_across_fields` 拿到该 token 在其他词约束下的可行 ID，再对每个候选词做 `art_search` 加 `posting_t::contains_atleast_one`，只保留至少命中一个可行 ID 的候选，最多留 `max_candidates` 个。这一步把“前缀匹配出来的一大堆长尾词”砍到可控范围。随后算组合总数 `N`（各 token 候选数乘积），`combination_limit` 在单字段且前缀搜索时是 `max_candidates`，否则是 `max(COMBINATION_MIN_LIMIT, max_candidates)`——默认 4 被抬到 10，是防止 combinations 太少漏掉明显结果。

### 第十一步：search_candidates 的组合循环

`search_candidates` 是实际打分的主循环：`for n < N && n < combination_limit`，每轮 `next_suggestion` 用 `ldiv` 把整数 n 分解成各 token 的候选下标，生成 `query_suggestion`、`actual_query_suggestion`、`token_bits` 与 `qhash`。`qhash` 用来跳过重复组合——不同 n 可能落到同一组叶子（尤其有同义词时）。每轮先算 `excluded_result_ids`，把选中的候选叶子取出 `posting_t` 放进 `posting_lists`，再构造 `result_iter_state_t` 把黑名单和 filter 交给求交器。循环开头同样有 `RETURN_CIRCUIT_BREAKER`，超时后整条流水线就停在已完成的那几轮。

### 第十二步：并行求交与打分

`posting_t::block_intersector_t(posting_lists, iter_state, thread_pool, 100).intersect(...)` 按倒排表块切窗，把窗口分给 `concurrency` 个线程（collection 层固定传 4）。每个线程拿一个 `new Topster(topster->MAX_SIZE, topster->distinct)` 独立收集。求交回调里，每个 `seq_id` 调 `score_results`，它算 `match_score`、填 `scores[3]`、构造 `KV` 并 `add` 到本线程的 Topster，同时把 `seq_id` 记进 `result_id_vecs[index]`。回调里还会判断 `single_exact_query_token`：单词查询且 `total_cost == 0` 时打开逐字匹配校验，让“完全一样”的文档拿到额外加分。

### 第十三步：汇总 Topster 与 ID 并集

所有线程跑完后，`aggregate_topster` 遍历每个线程 Topster 的 `kv_map`（分组模式遍历各子 Topster），逐个 `add` 到全局 Topster——因为 `add` 自带小顶堆剪枝，汇总后仍是全局前 K。同时各线程的 `result_id_vecs[i]` 用 `or_scalar` 并入 `all_result_ids`。`exhaustive_search` 时走 `id_buff` 缓冲，超过十万条才去重并入，避免频繁 OR 大数组。这一阶段把“并行收集的局部最优”收敛成“全局最优”，是固定容量收集器的关键配合点。

### 第十四步：drop tokens 与 infix 兜底

若结果数小于 `drop_tokens_threshold`，`search` 会对每条查询做最多 `2*(词数-1)` 轮丢词：先从左丢再从右丢，每轮调一次 `fuzzy_search_fields` 找更宽松的结果，直到结果够了或词丢完。之后 `do_infix_search` 处理 infix 字段：只有 `infix_t` 为 `always`，或为 `fallback` 且前面没结果时才走；它对 `search_infix` 的 ID 去重、排除置顶、与 filter 求交，调 `score_results2` 打分后并进 `all_result_ids`。这两个阶段都是“前面不够才补”的兜底，顺序不能颠倒——先丢词再 infix，保证最便宜的放宽先试。

### 第十五步：facet 并行统计与结果装配

最后若 `facets` 非空，把 `all_result_ids` 按线程数切片，每个线程跑 `do_facets` 填自己的 `facet_batches`，主线程等条件变量后把各批的 `result_map` 计数相加、合并 `hash_groups`。`Collection::search` 拿到 `search_params` 后调 `topster.sort()` 与 `curated_topster.sort()`，再 `populate_result_kvs` 展开成分组结果；`total_found` 取 `all_result_ids_len`（分组时取 `groups_processed.size()`）。至此一次请求的全部阶段闭合，用户拿到的就是排好序的一页结果加 facet 计数。

<figure class="wiki-viz" data-viz="typesense-candidate-topster-accumulate" data-kind="collection-state" data-title="各阶段候选汇入 Topster 的累积：黑名单排除与固定容量剪枝"></figure>

## 一次操作里数据怎么变

设查询为 `q=blue tooth`、`filter=price:<100`、两个字段 `title`/`desc`，`per_page=2`，`max_candidates=4`。下表跟踪关键集合的变化。

| 阶段 | `filter_ids` | `token_candidates_vec` | `all_result_ids` | Topster（差→好） |
|---|---|---|---|---|
| do_filtering | [12, 15, 20, 31] | — | — | 空 |
| curated 处理 | 不变 | — | — | 置顶项进 curated_topster |
| fuzzy_search_fields | 不变 | blue:[blue,blu] tooth:[tooth,teoth] | — | 空 |
| search_all_candidates | 不变 | 组合数 4，未超上限 | — | 空 |
| 组合 n=0 | 不变 | blue + tooth | [12] | [KV(12,6)] |
| 组合 n=1 | 不变 | blu + tooth | [12,20] | [KV(12,6), KV(20,9)] |
| 组合 n=2 | 不变 | blue + teoth | [12,20] | 同前（qhash 或分数更差被挡） |
| infix 兜底 | 不变 | — | [12,20] | 未触发（结果已够） |
| facet | 不变 | — | [12,20] | 不变 |
| sort + 展开 | 不变 | — | 不变 | [KV(20,9), KV(12,6)] |

几点值得注意：`filter_ids` 在第一步就定死，后面所有阶段只用它不重算；`all_result_ids` 是并集，同一 `seq_id` 在多轮命中只记一次；Topster 收集时堆顶是最差项，最后 `sort()` 才变成从好到差；`qhash` 让 n=2 这种重复组合被跳过，避免同一文档被重复打分。

### 一轮组合里 seq_id 的完整轨迹

跟踪组合 n=1（`blu` + `tooth`）的单个候选 seq_id=20。`next_suggestion` 把 n 分解成两个候选下标，取出 `query_suggestion`；`result_iter_state_t` 带着 `filter_ids=[12,15,20,31]` 与 `excluded_result_ids=[7]` 构造；`posting_t::block_intersector_t` 把两列倒排表按块切给 4 个 worker，其中一个 worker 的游标同时落在 20 上，触发回调。回调先算 `total_cost`（这里是 2，因为 `blu` 是带一个 typo 的候选），再用 `posting_list_t::get_offsets` 取两个词在文档里的位置数组交给 `Match` 算邻近度，得到 `match_score`；`populate_sort_mapping` 已把 `popularity` 映射到 `field_values[0]`，于是 `scores[0]=match_score`、`scores[1]=popularity[20]`；最后构造 `KV(field_id=0, query_index=1, token_bits=0b11, seq_id=20, distinct_id=20, ...)` 加进本线程的 Topster，并把 20 追加到 `result_id_vecs[worker]`。这一条轨迹覆盖了流水线里最热的路径——组合、求交、位置、排序映射、收集五件事在一行回调里依次发生。

### qhash 去重与重复命中

同一组候选叶子可能由不同的 n 产生（尤其有同义词展开时）。`next_suggestion` 把选中叶子的地址逐个 `hash_combine` 成 `qhash`；`search_candidates` 用 `query_hashes` 集合跳过已处理的 qhash。注意这里用的是叶子地址而非词文本——不同 ART 树里相同文本的叶子地址不同，所以同一个词在两个字段上的命中不会被误判为重复，而同义词归约到同一叶子时会被正确跳过。与 Topster 的 `kv_map` 相比，这是两道不同层次的去重：qhash 跳过的是“整轮组合”，kv_map 跳过的是“同一文档重复入堆”。

### facet 的分片归并

facet 阶段把 `all_result_ids` 按 `num_threads = min(concurrency, all_result_ids_len)` 切片，`window_size` 向上取整。每个线程只处理自己那一段 ID，填一份独立的 `facet_batches[thread_id]`；主线程等条件变量后按 facet 下标把各批的 `result_map` 计数相加，`hash_groups` 则在分组模式下按组插入合并。这里的并行安全来自“每线程一份独立 map”，不需要锁；代价是末尾要归并一次。因为 `all_result_ids` 已经在前面被 filter 收窄，facet 不会数到被过滤掉或排除词命中的文档。

## 关键取舍

### 过滤前置 vs 打分后过滤

前置让被排除的文档不进任何后续阶段，代价是 filter 必须能在倒排求交前求值（数值/字符串字段都要有辅助索引）。若放到打分后过滤，Topster 可能被本该排除的文档占满，前 K 反而不是有效结果。

### 组合数上限 vs 召回完整

`combination_limit` 默认只有 10（单字段前缀时 4），显然会漏掉长尾组合。换来的是查询耗时可控——每个组合都要跑一次多线程倒排求交，开销与组合数线性相关。`exhaustive_search` 把上限抬到 10000，是给用户一个“我要全”的显式开关，默认路径不为极端查询买单。

### 并行收集 vs 单一收集器

每线程一个 Topster 避免锁竞争，代价是要在末尾 `aggregate_topster` 做一次归并。因为 `add` 自带剪枝，归并仍是 O(线程数 × K × log K)，比给单一收集器加锁便宜得多。

### 兜底阶段后置 vs 全程宽松

drop tokens 与 infix 都放在主查询之后，只有结果不足才启动。代价是极端查询要多扫几轮，好处是绝大多数查询只跑一次精确/前缀/纠错流程，不被宽松匹配拖慢。

## 边界与常见误解

**误解一：以为 `Index::run_search` 里藏着搜索逻辑。** 它只是把 `search_args` 的字段展开传给 `Index::search`，函数体没有分支、没有计算。真正的工作全在 `search` 及其调用的函数里。

**误解二：以为超时会报错。** `RETURN_CIRCUIT_BREAKER` 只是置位 `search_cutoff` 并从当前函数返回，已经收集的结果照常输出。所以一次“成功”的搜索可能是被截断的，客户端需要看 `search_cutoff` 才知道。

**误解三：以为 `max_candidates` 限制返回的文档数。** 它限制的是每个 token 的候选词数与组合枚举上限，返回条数由 `per_page` 与 Topster 容量决定。把它当分页参数调会完全不起作用。

**误解四：以为 filter 在 facet 阶段生效。** filter 在 `search` 开头就求值完毕，`all_result_ids` 已经是过滤后的集合，facet 只在这个集合上计数。反过来想让 facet 统计全库——源码里没有这个开关。

**误解五：以为置顶结果和普通结果共用同一 Topster。** `included_ids` 走 `curated_topster`，最后才与 `raw_result_kvs` 拼接。这让置顶项不受文本分挤占，也解释了为什么 `filter_curated_hits` 需要单独控制。

**误解六：以为 infix 总会执行。** 只有 `infix_t` 为 `always`，或为 `fallback` 且主查询零结果时才执行。给字段配了 infix 却没看到效果，先查这两条分支。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/collection_manager.cpp` | `do_search`、`RANK_TOKENS_BY`、`MAX_SCORE`、`FREQUENCY` | HTTP 参数归一与 `token_order` 翻译 |
| `src/collection.cpp` | `search`、`parse_search_query`、`process_filter_overrides` | 校验、切词、override 先行 |
| `src/index.cpp` | `run_search` | `search_args` 到 `search` 的参数展开 |
| `src/index.cpp` | `search` | filter、curated、synonym、drop、infix、facet 的固定顺序 |
| `src/index.cpp` | `fuzzy_search_fields`、`search_all_candidates`、`search_candidates` | 候选枚举、裁剪与组合循环 |
| `src/index.cpp` | `aggregate_topster`、`do_infix_search`、`compute_facet_infos` | 汇总、兜底与 facet 统计 |
| `src/index.cpp` | `RETURN_CIRCUIT_BREAKER` | 贯穿各阶段循环的超时总开关 |
| `include/index.h` | `search_args`、`token_t`、`tok_candidates`、`query_tokens_t` | 搜索上下文与中间集合的数据结构 |
| `include/topster.h` | `Topster`、`KV`、`MAX_SIZE` | 固定容量收集与末端排序 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：本文全部符号与阶段顺序的出处。
- [Typesense 官方文档：搜索参数](https://typesense.org/docs/guide/search.html)：`query_by`、`filter_by`、`facet_by` 等用户侧参数语义。
- [Top-K 选择与堆](https://en.wikipedia.org/wiki/Binary_heap)：Topster 小顶堆收集与末端排序的背景。
- [Typesense DESIGN.md](https://github.com/typesense/typesense/blob/master/DESIGN.md)：索引与查询管线的设计背景。

## 与主核 / AI 的关系

主核（`engine/db/`）的查询通常是一条线性执行路径；Typesense 把一次搜索拆成可独立替换的阶段，并用集合作为阶段间契约。五条工程启示：

1. **固定顺序要写进代码结构，而不是注释。** `search` 的调用序列本身就是文档，filter 永远在候选之前，facet 永远在打分之后。
2. **超时要做成横切开关。** `RETURN_CIRCUIT_BREAKER` 一个宏贯穿所有长循环，比每阶段自己判超时更不容易漏。
3. **兜底阶段后置。** drop tokens 与 infix 只在结果不足时启动，默认路径不被宽松匹配拖慢——给 agent 设计检索管线时同样适用。
4. **并行收集加末端归并。** 每线程独立 Topster 换掉锁竞争，靠 `add` 的剪枝让归并仍然便宜。
5. **看清参数的真实作用域。** `max_candidates` 管候选词而非返回条数，`combination_limit` 管组合轮数；调错旋钮比不调更糟。
