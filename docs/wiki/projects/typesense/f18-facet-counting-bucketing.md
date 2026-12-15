---
project: typesense
feature: facet-counting-bucketing
title: facet 计数与分桶：一次扫描按哈希定位桶，把计数与展示值分开存
page_type: feature
schema_version: 2
refs:
  - path: include/field.h
    symbols: [facet_count_t, facet_stats_t, facet, facet_info_t, facet_query_t, facet_value_t, facet_hash_values_t]
  - path: src/index.cpp
    symbols: [do_facets, compute_facet_stats, compute_facet_infos, search_field, get_distinct_id]
  - path: include/index.h
    symbols: [facet_index_v3, ARRAY_FACET_DIM, facet_map_t, array_mapped_facet_t]
  - path: src/collection.cpp
    symbols: [facet_count_compare, facet_value_to_string]
  - path: include/collection.h
    symbols: [facet_count_compare, facet_value_to_string]
---

# facet 计数与分桶：一次扫描按哈希定位桶，把计数与展示值分开存

## 先讲个场景

在电商搜索里输入「headphones」搜到一千条结果，页面左侧通常会有一栏「品牌」：Apple (120)、Sony (85)、Bose (43)……用户点一下 Sony，结果立刻收窄。这一栏就是 facet，它要回答的问题不是「哪篇文档相关」，而是「在已命中的这批文档里，每个品牌各有多少篇」。如果为每个品牌单独发一次带品牌过滤的查询去数 count，一千条结果、几十个品牌就要发几十次查询，延迟无法接受。

Typesense 的做法是在主检索拿到命中 ID 集合之后，对这批 ID 做一次线性扫描，同时把所有声明为 facet 的字段的计数全部算出来。关键技巧是「按值哈希定位桶」：每个 facet 值（比如字符串 Apple）在写入时已经被压成一个 64 位哈希存进倒排式的 `facet_index_v3`，查询期对每个命中文档取出它自带的哈希数组，直接以哈希为键在 `result_map` 里自增计数。整批文档扫一遍，所有品牌、所有价格区间、所有标签的计数同时完成——这就是「一次扫描算出所有分面」的含义。这一页把这条从值哈希、到桶累加、再到取出代表文档还原展示字符串的完整链路讲清楚。

还有一个容易被忽视的细节：facet 结果里既有「计数」也有「带高亮的展示值」。用户搜 `app` 时希望看到「**App**le」而不是干巴巴的 Apple。源码把这两件事分开存——`facet_count_t` 只存计数与「去哪取原值」的坐标，`facet_value_t` 才存最终的高亮字符串。理解这个分工，才能明白为什么计数阶段完全不碰原文、直到最后一步才回 store 取文档。

## 一句话职责

`Index::do_facets` 遍历命中的文档 ID，按文档的 seq_id 分片定位到 `facet_index_v3` 里的哈希数组，对每个哈希在 `facet.result_map` 对应桶上累加计数，并把代表文档的 seq_id 与数组下标记进桶；`compute_facet_infos` 先解析 facet_query 的模糊查找得到「哪些值该被计入」，`Collection` 最后用代表文档从 store 还原展示字符串并生成高亮。

## 机制是什么

### 一次扫描、多字段并发的分面模型

分面计算发生在 `run_search` 的收尾阶段：主检索已经把命中文档收集进 `all_result_ids`。`run_search` 检查 `facets` 非空后，把结果数组切成 `num_threads` 个窗口，每个窗口交给一个线程池任务，任务内调用 `do_facets` 处理自己那段 ID。每个线程持有独立的 `facet_batches[thread_id]`，互不竞争；全部完成后主线程按桶合并——普通模式累加 `count`，分组模式合并 `hash_groups` 集合。这套「切片独立算、末尾归并」的结构，让分面扫描能与命中数线性扩展而不引入锁竞争。

### 写时存哈希，查时按哈希分桶

facet 的速度来自写入期就做好的准备。`facet_index_v3` 是以字段名为键、以四片 `facet_map_t*` 数组为值的映射；每个分片里是 `seq_id -> facet_hash_values_t`，后者是一个长度加一段 `uint64_t*` 数组，装着这篇文档该字段所有值的哈希。数组字段有多个值，就存多个哈希。写入时 `compute_token_offsets_facets` 把值压成哈希塞进去；查询时 `do_facets` 用 `doc_seq_id % ARRAY_FACET_DIM` 定位分片，取出哈希数组，对每个哈希累加。这意味着查询期完全不需要重新分词、不需要字符串比较，只有整数哈希查表。

### 计数与展示值分离

`facet_count_t` 只有三个 32 位字段：`count`、`doc_id`、`array_pos`。前三个里没有一个字节存字符串——`doc_id` 与 `array_pos` 合起来是一个「坐标」：去哪篇文档、取它数组里第几个元素。`facet_value_t` 才是给展示用的：`value`、`highlighted`、`count`。计数阶段只碰前者，纯整数运算；直到 `Collection` 拼装响应时，才用 `facet_count_t.doc_id` 回 store 取原始文档，由 `facet_value_to_string` 按 `array_pos` 还原真实值，再生成带高亮的 `highlighted`。这个分离让最热的累加循环不碰 JSON 解析与字符串处理。

<figure class="wiki-viz" data-viz="typesense-facet-count-layout" data-kind="struct-layout" data-title="facet_count_t 的计数坐标与 facet_value_t 的展示值分开存"></figure>

### facet_query 的模糊值查找

用户不只会看分面，还会在分面里搜值——「在品牌里找 App」。`facet_query_t` 只有 `field_name` 与 `query` 两个字符串。`compute_facet_infos` 在正式计数前，若发现 facet_query 命中当前字段且 query 非空，会走一遍 `search_field` 做带 typo 的模糊查找：`Tokenizer` 切词，末词标记为前缀，用 `facet_query_num_typos` 允许的编辑距离在 `facet_field.faceted_name()` 这棵专用 ART 上搜，收集到 `query_hashes` 集合与 `searched_queries`。之后 `do_facets` 对每个文档哈希先查 `fquery_hashes.find(fhash)`，只有命中才计入并记下 `hash_tokens[fhash]` 供高亮。这就是「品牌名打错也能聚合」的实现路径。

### 分组计数：从 count 到 distinct set

当请求带 `group_by_fields` 与 `group_limit` 时，计数语义从「文档数」变成「不同分组数」。`do_facets` 里 `group_limit` 非零时不再 `facet_count.count += 1`，而是先 `get_distinct_id(group_by_fields, doc_seq_id)` 算出这篇文档所属组的哈希，再把 distinct_id 塞进 `a_facet.hash_groups[fhash]` 这个 set。合并阶段也相应改成合并 set 而非累加整数。这样同一个品牌下若有 5 篇文档都属于「同一分组」，facet 计数只算 1，而不是 5——这正是分组结果里分面计数的正确语义。

## 数据结构长什么样

### facet_count_t：三十二位计数加坐标

`include/field.h` 里 `facet_count_t` 声明为三个无符号 32 位整数：`count = 0`、`doc_id = 0`、`array_pos = 0`。它不持有任何指向字符串的指针，也不持有值本身。这种极简结构让 `spp::sparse_hash_map<uint64_t, facet_count_t> result_map` 能以值为键高效累加——桶的值只有一个整数加两个坐标，拷贝与更新都是几个机器字。`doc_id` 与 `array_pos` 是「代表元信息」：它们记录的是第一个把该哈希计入的文档，因为同一分面值在多篇文档里值相同，取任意一篇的代表文档都能还原同一个字符串。

### facet_stats_t：数值分面的聚合统计

除计数外，数值类型分面还要算 min、max、sum、count。`facet_stats_t` 用四个 double：`fvmin`（初值为 `numeric_limits<double>::max()`）、`fvmax`（初值为负的最大值）、`fvcount`、`fvsum`。`compute_facet_stats` 按字段类型把 `raw_value` 解释成 int32、int64 或 float，然后更新这四个统计量。字符串与布尔字段在 `compute_facet_infos` 里被标记 `should_compute_stats = false`，跳过这一步——对它们算数值统计没有意义。

### facet 与 facet_info_t：结果容器与查询计划

`struct facet` 持有 `field_name`、`result_map`（哈希到 `facet_count_t`）、`hash_tokens`（哈希到解析出的词列表，供高亮）、`hash_groups`（分组模式下的 distinct set）与 `stats`。它是每个分面字段一份的累加容器。`facet_info_t` 则是查询期的「计划」：`hashes`（facet_query 模糊命中的哈希到词列表）、`use_facet_query`、`should_compute_stats`、`facet_field` 字段定义。两者分工清晰：一个存结果，一个存参数，避免把查询态混进累加态。

### facet_hash_values_t：写入期的哈希数组

`facet_hash_values_t` 是 `length` 加 `uint64_t* hashes`。`facet_index_v3[field][seq_id % 4][seq_id]` 就是它。这个结构是所有分面加速的根：一篇文档某字段的每个值对应一个哈希，数组字段对应多个。查询期 `do_facets` 通过 `array_pos = j` 记住是哪个下标命中，最后 `facet_value_to_string` 用这个下标去原始 JSON 数组里取值——哈希数组与原始数组的下标一一对应，这是数组字段分面能还原正确值的前提。

### 四片哈希映射：按 seq_id 取模分片

`ARRAY_FACET_DIM = 4`，`array_mapped_facet_t` 是四个 `facet_map_t*` 的数组。写入 `facet_index_v3[afield.name][seq_id % ARRAY_FACET_DIM]->emplace(seq_id, fhashvalues)` 把每篇文档散到四片之一。分片的目的不是并发写（写入是单线程建索引），而是查询期配合窗口切分降低单片哈希冲突——四个独立的 sparse_hash_map 各自承担四分之一的 seq_id。查询期定位公式与写入期完全一致：`field_facet_mapping[doc_seq_id % ARRAY_FACET_DIM]->find(doc_seq_id)`，一个取模就能找到文档的哈希数组。

### facet_value_t：最后一步的展示产物

`facet_value_t` 有 `value`、`highlighted` 三个字段加 `count`。`Collection` 在拿到 `facet.result_map` 后，先 `nth_element` 按 count 取 top K，再对每个桶取代表 `doc_id` 回 store 读文档、`facet_value_to_string` 还原值，最后用 `hash_tokens[fhash]` 里的词位置做两遍扫描生成高亮。这一层完全是响应组装，与计数循环解耦——所以计数阶段可以用纯整数跑得飞快，高亮只在 top K（通常几十个）上做。

<figure class="wiki-viz" data-viz="typesense-facet-count-steps" data-kind="step-machine" data-title="do_facets 对一条命中按哈希定位桶并自增计数的推进"></figure>

## 怎么实现的

### do_facets 的双层循环

`do_facets` 主体是两层循环：外层遍历 `facets`（每个声明为 facet 的字段），内层遍历 `result_ids`（本线程负责的那段命中 ID）。外层先取 `facet_infos[findex]` 里的查询计划——`use_facet_query`、`fquery_hashes`、`should_compute_stats`——再查 `facet_index_v3.find(a_facet.field_name)`，字段没建 facet 索引就跳过整个字段。这个结构让「一次扫描算所有 facet」成立：命中 ID 的内层循环对每个 facet 字段都跑一遍，但每个字段的桶累加互相独立，不存在字段间的串行依赖。

### 按 seq_id 定位哈希数组

内层循环对每个 `doc_seq_id`，用 `field_facet_mapping[doc_seq_id % ARRAY_FACET_DIM]->find(doc_seq_id)` 取出该文档的哈希数组。找不到就 `continue`——文档没有这个 facet 字段的值（optional 字段缺席）时不计数。找到后遍历 `facet_hashes.hashes[j]`：每个 `fhash` 就是这篇文档在该字段上的一个值的 64 位哈希。数组字段有多个哈希，标量字段只有一个。这一步是纯整数查表，没有任何字符串操作，这正是写入期预存哈希的回报。

### 统计累加：compute_facet_stats

若 `should_compute_stats` 为真，对每个哈希调用 `compute_facet_stats(a_facet, fhash, facet_field.type)`。它按字段类型把 `raw_value`（就是那个哈希的数值）重新解释成 int32、int64 或 float——因为数值字段的哈希其实就是其数值本身的有序编码——然后更新 `fvmin`、`fvmax`、`fvsum`、`fvcount`。注意浮点用 `reinterpret_cast<float&>(raw_value)` 把位模式读回浮点，与写入时 `float_to_in64_t` 的编码对称。字符串与布尔字段在 `compute_facet_infos` 已被排除，不会走到这里。

### 计数累加：命中 facet_query 才计

真正的内容计数发生在 `if(!use_facet_query || fquery_hashes.find(fhash) != fquery_hashes.end())` 这个条件里：没有 facet_query 时所有值都计入；有 facet_query 时只有模糊查找命中的值计入。满足条件后取 `facet_count_t& facet_count = a_facet.result_map[fhash]`，记下 `doc_id = doc_seq_id`、`array_pos = j`。接着按是否分组分叉：分组模式把 `distinct_id` 塞进 `hash_groups[fhash]`，普通模式 `facet_count.count += 1`。若用了 facet_query，还要记 `hash_tokens[fhash] = fquery_hashes.at(fhash)`，把模糊匹配到的词列表留给高亮阶段。

### compute_facet_infos 的退化与统计标记

`compute_facet_infos` 开头先看 `all_result_ids_len == 0`：一批命中都没有时直接返回，后面的模糊查找与分桶准备全部跳过——这是最外层的退化保护。否则对每个 facet 字段先填 `facet_infos[findex].use_facet_query = false` 作为默认，再从 `search_schema.at(a_facet.field_name)` 取出 `field` 填进 `facet_infos[findex].facet_field`。紧接着算 `should_compute_stats`：字段类型只要不是 STRING、BOOL、STRING_ARRAY、BOOL_ARRAY 四种，就置为 true。注意这个判定只看类型，不看字段是否真的有值——数值字段即使某些文档缺席，统计逻辑也会在 do_facets 里因找不到哈希数组而跳过，不会出错。

### do_facets 的字段存在性检查

进入 `do_facets` 的外层循环，每个 facet 字段第一步就是 `facet_index_v3.find(a_facet.field_name)`。字段没有建 facet 索引（比如 schema 里有但没声明 facet 的字段被误传进来）时 `continue` 跳过整个字段，内层的结果 ID 循环根本不会跑。这层检查让 do_facets 对「声明了 facet 但索引尚未建立」的中间态保持宽容——alter 重建期间可能出现这种短暂不一致。取到 `field_facet_mapping` 后，再从 `facet_infos[findex]` 解出 `use_facet_query`、`fquery_hashes`、`should_compute_stats` 三个查询期参数，它们在整个内层循环里保持不变，可以提到循环外只读。

### facet_query 的布尔归一

`compute_facet_infos` 处理 facet_query 时，若 `facet_field.is_bool()` 为真，会先把 query 字符串归一：值是 "true" 就改成 "1"，"false" 改成 "0"。这是因为布尔值在 facet 哈希里存的是 0/1 编码，而用户写的是 true/false 文本；不归一就匹配不上。归一后 `Tokenizer(facet_query.query, true, !facet_field.is_string(), ...)` 切词——第二个参数 true 表示做 normalize，第三个参数对非字符串字段为 true 表示保留数字原样。末词 `is_prefix = true`，这样搜 "app" 能匹配 "apple"。

### field_result_ids 的前 1000 限制与 contains 核对

从 `search_field` 拿到 `field_result_ids` 后，`compute_facet_infos` 只遍历前 1000 个——源码写的是 `std::min<size_t>(1000, field_result_ids_len)`。这是一个明确的上限：facet_query 的模糊查找只为聚合服务，没必要把全部命中都纳入值解析。对每个 seq_id，还要先确认它真的包含当前 searched_query 的所有 posting（`posting_t::contains` 逐个查），因为 `field_result_ids` 是跨所有模糊查询的并集，某篇文档可能只命中其中一条查询，而非全部词。只有全部 posting 都包含的文档，才继续取它的 facet 哈希。

### 数组字段的 array_indices 与哈希对应

若 facet 字段是数组，`compute_facet_infos` 用 `posting_t::get_matching_array_indices(posting_lists, seq_id, array_indices)` 取出这篇文档里真正匹配查询词的那些数组下标，再对每个下标 `array_index` 取 `doc_fvalues_it->second.hashes[array_index]`，塞进 `facet_infos[findex].hashes`。这个下标与 `do_facets` 里 `array_pos = j` 用的是同一套编号——写入期哈希数组的下标与原始 JSON 数组的下标一一对应。标量字段则直接取 `hashes[0]`。这条不变量是数组字段分面能还原正确值的基础：计数阶段记下 j，还原阶段用 j 去原文数组取值。

### 归并阶段的代表元信息

run_search 的归并把各线程的 facet_batch 折进累加器。分组模式下 `acc_facet.hash_groups[fhash]` 直接 insert 各线程的同名 set；普通模式下按哈希累加 count。除了 count，代码还无条件把 `doc_id` 与 `array_pos` 从每个线程拷进累加器（后写覆盖先写），并把 `hash_tokens[fhash]` 也拷过来。因为同一哈希在各线程代表的都是同一个值，取哪个线程的坐标都一样，拷贝不做合并判定。数值 `stats` 则分开处理：fvcount 与 fvsum 相加，fvmax 取各线程最大值，fvmin 取最小值——这四个量各自可交换可结合，所以多线程拆分不会改变结果。

### 置顶补算的串行约束

主扫描与归并完成后，代码又构造一组全新的 `facet_infos`，对 `included_ids_vec`（置顶文档 ID）单独 `compute_facet_infos` 与 `do_facets`。这次没有走线程池——置顶文档数量通常很小，串行补算比再切窗口更省事。补算直接累加进主 `facets`，于是置顶文档也进入分面计数。这里有个隐含顺序：必须先完成主扫描与归并，再补算置顶，否则归并会覆盖掉补算的结果。源码把补算放在 `all_result_ids_len += curated_topster->size` 之前，正是这个顺序约束的体现。

### Collection 的响应拼装顺序

`Collection` 拼 facet 响应时顺序固定：先 `result["facet_counts"] = json::array()`，再对每个 facet 建一个 object，写 `field_name`，把 `result_map` 倒进 vector，用 `nth_element` 按 `facet_count_compare` 取 top K，然后对每个桶回 store 读文档、`facet_value_to_string` 还原值、生成高亮。`max_facet_values` 决定 K——它限制的是每个 facet 字段返回多少个值，而不是限制扫描多少文档。这个顺序把「计算」与「渲染」彻底分开：Index 只管算出 result_map，Collection 只管把它翻译成用户看到的结构。

### facet_count_compare 的排序方向

`facet_count_compare` 决定 top K 怎么取。它按 `count` 降序排——count 大的排前面——这样 `nth_element` 后取前 max_facets 个就是命中最多的值。注意 `nth_element` 不保证前 K 个内部有序，只保证它们都大于等于后面的元素；如果响应需要严格按 count 排序，调用方还得再排一次。对 facet 展示而言这个细节通常无关紧要，因为用户主要看「哪些值最常见」。源码选择 nth_element 而非全排序，是因为 K 远小于桶总数时前者是线性时间、后者是 O(n log n)。

### 高亮的两遍扫描与前缀处理

`Collection` 用两个 `Tokenizer`：一个对原值做分词并记录 `tok_start`/`tok_end`（用于定位偏移），另一个 `word_tokenizer` 只对西里尔文做二次分词。建好 `token_offsets`（按偏移排序的 map）后，第一遍扫描找出需要高亮的 token 区间，第二遍按偏移拼字符串、在匹配区间前后插 `highlight_start_tag` 与结束标签。末词若等于 facet_query 的最后一个 token，用 `facet_query_last_token.size()` 做前缀高亮——这让用户搜 "app" 时 "Apple" 高亮 "App" 而不是整个词。两遍而非一遍，是因为要先知道所有匹配区间才能正确拼接而不重叠。

分组模式下 `get_distinct_id(group_by_fields, doc_seq_id)` 以初值 1 开始，对每个 group_by 字段去 `facet_index_v3` 取该文档的哈希数组，把每个哈希用 `StringUtils::hash_combine` 折进 `distinct_id`。这样「由一组分组字段值确定的组」被压成一个 64 位数，同一组的所有文档得到同一个 distinct_id。把它塞进 set 再去重，就实现了「按组计数而非按文档计数」。源码注释写明这是「预过滤 group_by_fields 避免 find 检查」的优化版本——只遍历真正有 facet 索引的分组字段。

### compute_facet_infos 的模糊查找准备

`compute_facet_infos` 先处理 `all_result_ids_len == 0` 的退化情况直接返回。否则对每个 facet 字段填 `facet_infos[findex]`：填 `facet_field`、算 `should_compute_stats`。若 `a_facet.field_name == facet_query.field_name` 且 query 非空，进入模糊查找分支：布尔值先把 "true"/"false" 归一成 "1"/"0"；`Tokenizer` 切词并把末词设为前缀；每个词构造 `token_t`，末词 `is_prefix = true`。然后调 `search_field` 在 `facet_field.faceted_name()` 这棵专用 ART 上做带 typo 的搜索，允许 `facet_query_num_typos` 个错误。

### 从 searched_queries 到 query_hashes

`search_field` 返回 `searched_queries`（每条模糊查询命中的叶子列表）与 `field_result_ids`（跨所有查询的并集 ID）。`compute_facet_infos` 随后遍历 `searched_queries`，对每组叶子收集 posting 列表与词字符串；对 `field_result_ids` 的前 1000 个 ID，逐个确认它真的包含当前查询的所有 posting（`posting_t::contains`），再从该文档的 facet 哈希数组里按 `array_pos` 取出对应哈希，塞进 `facet_infos[findex].hashes`。这一步把「模糊匹配到的词」与「该词在文档 facet 数组里的哈希」对应起来，是 facet_query 高亮与精确计数的桥梁。

### 多线程分面与归并

`run_search` 把 facet 计算切成窗口：`num_threads = min(concurrency, all_result_ids_len)`，`window_size` 向上取整。每个线程用 `thread_pool->enqueue` 跑 `do_facets` 处理自己那段，完事后拿 mutex 给 `num_processed++` 并通知条件变量；主线程 `cv_process.wait` 等所有线程完成。归并阶段遍历 `facet_batches`：分组模式合并每个哈希的 `hash_groups` set，普通模式累加 `count`，同时把 `doc_id`、`array_pos`、`hash_tokens` 从任意线程拷进累加器，数值 `stats` 则按 fvcount/fvsum/fvmax/fvmin 分别合并。这套归并保证了「每个桶只留一个代表文档坐标」——count 可以加，坐标只需要任意一个。

### 置顶文档的分面补算

分面统计的主扫描针对 `all_result_ids`，但置顶（curated）文档不在其中。代码在归并完成后，又单独对 `included_ids_vec`（置顶文档 seq_id）跑一遍 `compute_facet_infos` 与 `do_facets`，把它们计入分面。这保证置顶文档也出现在 facet 计数里——用户看到「Sony (85)」时，被置顶的 Sony 文档也包含在 85 里面。这一步是串行的小规模补算，因为置顶文档数量通常很少。

### Collection 的 top K 与代表文档还原

`Collection` 拼装响应时，把每个 facet 的 `result_map` 倒进 `facet_hash_counts` 向量，用 `std::nth_element` 配合 `facet_count_compare` 取前 `max_facet_values` 个。对每个桶，用 `facet_count.doc_id` 组 `get_seq_id_key` 回 store 读原始 JSON，`facet_value_to_string` 按字段类型还原值：标量直接取，数组用 `array_pos` 下标取。若文档里字段缺席（optional）或下标越界就跳过并记录错误。这一步把「哈希桶」翻译回「人类可读的品牌名」。

### 高亮的两遍扫描

`Collection` 用 `a_facet.hash_tokens[kv.first]` 取出该哈希对应的词列表，建 `ftoken_pos` 词到位置的映射。然后 `Tokenizer` 对还原出的原值重新分词并记录 `tok_start`/`tok_end`；两遍扫描：第一遍找出哪些原始 token 需要高亮，第二遍按偏移拼接出带 `<em>` 标签的 `highlighted` 字符串。末词是 facet_query 最后一个 token 时做前缀高亮——这正是「搜 app 显示 **App**le」的来源。布尔值还把 "1"/"0" 还原成 "true"/"false"。

<figure class="wiki-viz" data-viz="typesense-facet-query-fuzzy" data-kind="flow-chart" data-title="facet_query 带 typo 时的二次模糊查找与 query_hashes 汇入计数"></figure>

## 一次操作里数据怎么变

把计数过程落到具体文档上，最能看清「一次扫描算所有分面」是怎么发生的。设命中文档有 seq_id 3、7、11，声明了两个 facet 字段：`brand`（字符串）与 `price`（浮点）。

### 起点：命中集合与写入期哈希

`all_result_ids = [3, 7, 11]`。写入期这三篇文档在 `facet_index_v3` 里已经各存好哈希：`brand` 字段 seq_id 3 是「Apple」、7 是「Sony」、11 是「Apple」，对应哈希 h_apple、h_sony；`price` 字段各自存着浮点值的有序编码哈希。每个 seq_id 按 `%4` 散在四片之一。此刻还没有任何计数结果，`facet.result_map` 是空的。

### 命中文档与哈希数组的一一对应

要理解后面的累加，先看清写入期留下了什么。以 seq_id 3 为例，写入 `compute_token_offsets_facets` 时，它的 brand 值 "Apple" 被压成 h_apple 存进 `facet_hash_values_t`：length=1、hashes=[h_apple]；price 值 19.9 经 `float_to_in64_t` 编成整数后也存成一段哈希。这两段分别挂在 `facet_index_v3["brand"][3%4][3]` 与 `facet_index_v3["price"][3%4][3]`。查询期 `do_facets` 取的就是这几段——它不再碰原始 JSON，不知道 "Apple" 这三个字符是什么，只看到一个 64 位整数 h_apple。整个计数过程对文档内容是完全盲的，这正是它快的原因。

### 若某文档缺少该 facet 字段

假设 seq_id 11 是 optional 字段缺席的文档，`facet_index_v3["brand"][11%4]->find(11)` 会返回 end，`do_facets` 直接 `continue`。它既不会给任何品牌桶加一，也不会让统计出错。这解释了一个常见疑问：facet 计数的分母不是命中文档总数，而是「命中里拥有该 facet 字段的文档数」。当页面显示「Apple (2)」而结果有 3 条时，第三条可能根本没声明品牌字段。

### 若命中集合为空

`run_search` 里 `num_threads = min(concurrency, all_result_ids_len)`。命中为 0 时 num_threads 是 0，window_size 也是 0，线程循环一次都不会进；`compute_facet_infos` 也因 `all_result_ids_len == 0` 直接返回。最终 facets 的 result_map 全部为空，`Collection` 输出空的 facet_counts 数组。这条退化路径很安静——没有 facet 结果，也没有异常，正好是零命中搜索应有的表现。

### 第一步：线程处理 seq_id 3

`do_facets` 外层取 brand 字段，内层 i 指向 3。`field_facet_mapping[3%4]->find(3)` 拿到 brand 的哈希数组 `[h_apple]`。`should_compute_stats` 对字符串为 false，跳过统计。没有 facet_query，`h_apple` 直接取桶：`result_map[h_apple]` 的 `count` 从 0 变 1，`doc_id=3`、`array_pos=0`。再取 price 字段，同样定位到 seq_id 3 的 price 哈希，`compute_facet_stats` 更新 fvmin/fvmax/fvsum/fvcount。

### 第二步：线程处理 seq_id 7

brand 的哈希数组是 `[h_sony]`，`result_map[h_sony].count` 变 1、`doc_id=7`。price 的统计桶继续累加。注意两篇文档的品牌不同，落在两个不同的哈希桶里——这就是「按值分桶」：相同值汇聚到同一个桶，不同值各占一个桶，一次扫描自然形成了「每个品牌多少篇」。

### 第三步：线程处理 seq_id 11

brand 哈希又是 `h_apple`，`result_map[h_apple].count` 从 1 变 2。代表坐标 `doc_id` 保持第一次写入的 3，不覆盖成 11——因为 Apple 的品牌名从哪篇文档取都一样。此刻 brand 的 `result_map` 是 `{h_apple: count=2, doc_id=3}`, `{h_sony: count=1, doc_id=7}`。price 的 fvcount 累计到 3。

### 第四步：归并并还原展示值

若用了多线程，各线程的 `result_map` 按哈希累加：Apple 的 2、Sony 的 1 合并进累加器。`Collection` 用 `nth_element` 按 count 排序，取 Apple、Sony。对 Apple 用 `doc_id=3` 回 store 读到 `{"brand":"Apple",...}`，`facet_value_to_string` 还原出 "Apple"；facet_query 若搜过 "app"，`hash_tokens[h_apple]` 给出 "app" 的位置，两遍扫描生成 `highlighted = "<em>App</em>le"`。最终响应里出现 `[{value:"Apple",count:2,highlighted:"<em>App</em>le"}, {value:"Sony",count:1}]`。

### 若带分组条件

假设 `group_by_fields=["category"]`，seq_id 3 与 11 都属于 category 哈希 g1，7 属于 g2。brand 计数不再按文档数：Apple 桶的 `hash_groups[h_apple]` 收到 `{g1, g1}`（set 去重后仍是 `{g1}`），Sony 桶收到 `{g2}`。归并后 Apple 的分组数是 1、Sony 是 1——反映「两个品牌各覆盖多少个不同分类」，而不是「多少篇文档」。

## 关键取舍

**按哈希分桶换来了零字符串比较，代价是只能在最后还原 top K。** 累加循环全是整数运算，极快；但每个桶只留一个代表文档坐标，不保留每个值的原文。要显示品牌名必须回 store 读文档，所以只对 top K 做还原——这也是 `max_facet_values` 参数存在的原因：还原成本与 K 成正比。

**写入期预存哈希换来了查询期零分词，代价是多一份哈希数组内存。** 每篇文档每个 facet 字段都要存一段 `uint64_t*` 哈希数组。对高基数字段（如用户 ID）这笔开销不小，但换来的是查询期完全跳过分词与字符串比较——典型的「以空间换时间」。

**多线程切片换来了线性扩展，代价是末尾归并的复杂度。** 每个线程独立累加，无锁；但归并阶段要按哈希合并 count、统计量与分组 set，还要处理代表文档坐标的选择。代码用「任意线程坐标即可」简化了坐标归并——因为同值文档的展示串一致。

**计数与展示分离换来了热循环的纯粹，代价是两阶段理解成本。** `facet_count_t` 与 `facet_value_t` 分家让累加阶段极简，但读者要跨 `Index` 与 `Collection` 两个文件才能看懂完整链路。这是把「算」与「显」解耦的必然结果。

## 边界与常见误解

1. **误解：「facet 计数要为每个值单独发一次查询。」** 实际是对命中 ID 做一次线性扫描，按值哈希同时累加所有字段的桶。几十个品牌与一个品牌的扫描成本几乎一样。

2. **误解：「facet_count_t 里存了品牌字符串。」** 它只有 count、doc_id、array_pos 三个整数。字符串在最后一步用 doc_id 回 store 读文档还原，与计数阶段完全分离。

3. **误解：「有 facet_query 时先过滤结果再数 facet。」** 不是。主结果集不变，facet_query 只通过 `fquery_hashes` 决定哪些哈希桶计入分面，实现「品牌里找 App」而不改变搜索结果。

4. **误解：「分组计数与普通计数一样按文档累加。」** 分组模式下累加的是 `hash_groups` 里的 distinct_id 集合，同组多篇只算一次。语义从文档数变成组数。

5. **误解：「数组字段分面会把整篇文档算一次。」** 数组字段每个值一个哈希，`array_pos` 记住下标；一个文档若在品牌数组里有两个值，会分别计入两个桶。

6. **误解：「facet 统计对字符串也算 min/max/sum。」** `compute_facet_infos` 把字符串与布尔的 `should_compute_stats` 置为 false，只有数值字段走 `compute_facet_stats`。

7. **误解：「置顶文档不参与 facet。」** 主扫描不含置顶，但代码在归并后又对 `included_ids_vec` 单独补算一次，置顶文档仍计入分面。

8. **误解：「多线程归并会保留每篇文档的坐标。」** 每个桶只保留一个代表 `doc_id`——第一个把哈希计入的线程留下的坐标，因为同值文档展示串一致，取谁都一样。

## 源码落点

分面结构定义在 `include/field.h`（`facet_count_t`、`facet_stats_t`、`facet`、`facet_info_t`、`facet_query_t`、`facet_value_t`、`facet_hash_values_t`），索引容器在 `include/index.h`（`facet_index_v3`、`ARRAY_FACET_DIM`、`facet_map_t`）。计数核心在 `src/index.cpp` 的 `Index::do_facets`（双层循环、按哈希定位桶、count 与 distinct set 累加）、`Index::compute_facet_stats`（数值统计）与 `Index::compute_facet_infos`（facet_query 模糊查找、`get_distinct_id` 分组哈希）。多线程切片与归并在同文件的 `run_search`。响应组装在 `src/collection.cpp` 的 `facet_count_compare` 与 `facet_value_to_string`（top K、代表文档还原、两遍高亮扫描）。

## 参考

- [Typesense 官方文档：分面过滤](https://typesense.org/docs/guide/faceting.html)
- [Typesense GitHub 源码：do_facets 与 compute_facet_infos](https://github.com/typesense/typesense/blob/master/src/index.cpp)
- [Typesense 官方文档：分组搜索](https://typesense.org/docs/guide/grouping.html)

## 与主核 / AI 的关系

facet 的「写时存哈希、查时按哈希分桶」对 AI 检索里的聚合场景很有参考价值。知识库搜索常要按作者、年份、标签做分面，如果每次都重新对文本值做哈希或比较，成本会随命中数线性叠加。Typesense 把哈希前置到写入期，查询期只做整数累加——对 agent 的启示是：**凡是查询期反复出现的字符串归组操作，都应考虑在写入期预计算成定长键**，把昂贵的转换挪到一次性路径上。

另一个启发是「计数与展示分离」。累加循环只碰整数，高亮只在 top K 上做，这让最热的代码路径保持纯粹。对 agent 的启示是：**当一个计算同时服务「聚合」与「展示」两种目的时，把它们拆成两个数据结构、两阶段执行**，往往比一个兼顾两者的结构更快也更好维护。代价是理解链路要跨多处代码，需要用清晰的注释与命名补偿——这也是这一页存在的意义。
