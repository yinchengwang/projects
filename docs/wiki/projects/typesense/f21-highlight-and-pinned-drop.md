---
project: typesense
feature: highlight-and-pinned-drop
title: 高亮与 pinned/drop 结果编排：置顶集占位合并、隐藏集排除、高亮按 infix 分叉
page_type: feature
schema_version: 2
refs:
  - path: src/collection.cpp
    symbols: [curate_results, parse_pinned_hits, highlight_result, highlight_text, process_highlight_fields, populate_result_kvs]
  - path: include/collection.h
    symbols: [CURATED_RECORD_IDENTIFIER, curate_results, parse_pinned_hits, highlight_result, highlight_text, process_highlight_fields]
  - path: src/index.cpp
    symbols: [collate_included_ids, process_curated_ids]
  - path: include/index.h
    symbols: [Topster, collate_included_ids, process_curated_ids]
---

# 高亮与 pinned/drop 结果编排：置顶集占位合并、隐藏集排除、高亮按 infix 分叉

## 先讲个场景

运营在后台配了一条规则：搜「耳机」时把三款主推商品钉在前三位，同时把某个缺货商品从结果里拿掉；用户搜「蓝牙耳」只打了半个词，结果里「蓝牙耳机」这四个字还要被标成高亮片段。三件事看起来都发生在「搜索返回之后」，但它们其实在检索管线的不同位置：置顶与屏蔽是在拿到候选文档之后按位置重排、把指定文档塞进或踢出结果列表；高亮是在最终返回的那一页命中里，按字段逐个把匹配到的词包上起始/结束标签。

为什么不能把它们都简单理解成「过滤」？因为 pinned 的文档未必满足查询词的匹配条件，却仍要出现在结果里；drop 的文档即使匹配了查询也要从结果消失；而 filter 是缩小候选集，被过滤掉的文档根本不进入打分。Typesense 把这三件事分成三种机制：`curate_results` 处理 hidden / override / pinned 三类编排，`Topster` 与 `curated_topster` 两张收集器表在最后合并时按位置交错，高亮则由 `highlight_result` 对每个字段分别处理。

## 一句话职责

`curate_results` 把 `hidden_hits`、override 的 `drop_hits` 转成 `excluded_ids`，把 override 的 `add_hits` 与 `pinned_hits` 转成带位置的 `included_ids`（`parse_pinned_hits` 把 `id:pos` 列表解析成 `map<位置, vector<id>>`）；搜索结果里 `curated_topster` 与常规 `topster` 按位置交错合并成最终列表并给置顶项打 `CURATED_RECORD_IDENTIFIER`；`highlight_result` 只在返回页内对字符串字段生成 snippet / indices / values，infix 查询走子串匹配分支，普通查询走倒排位置分支。

## 机制是什么

### 它解决什么

**第一，解决「指定位置插入」而不打乱后续排序。** `pinned_hits` 是 `id:位置` 的映射，位置从 1 开始；合并时 `curated_topster` 的条目按 `distinct_key`（位置）排在结果列表的对应槽位，常规结果按原顺序填满其余槽位。被钉住的文档带 `CURATED_RECORD_IDENTIFIER` 标记，输出里以 `curated: true` 区分，不参与 `text_match` 排序分。位置 1 到 3 各放一条，就等于占掉前三槽，后面的常规结果从第 4 槽开始顺延。

**第二，解决「屏蔽优先于置顶」。** `curate_results` 先把 `hidden_hits` 的 id 经 `doc_id_to_seq_id` 转成 seq_id 放进 `excluded_ids` 与 `excluded_set`；随后遍历 override 时，`drop_hits` 也进这两个集合；`add_hits` 与 `pinned_hits` 在加入 `included_ids` 前都会检查 `excluded_set.count(seq_id)`，被屏蔽的文档不会被重新塞回来。源码注释写明两层优先关系：hidden hits 优先于 included hits，dropped hits 优先于 added hits。

**第三，解决「子串命中也能高亮」。** 普通前缀/分词查询的高亮靠倒排 posting list 给出 token 位置，再用 `get_array_token_positions` 定位数组元素与偏移；而 infix（子串）查询没有完整 token 边界，`highlight_result` 走另一条分支：把字段文本转小写后 `text.find(raw_query_tokens.front())`，找到就用同样的 `highlight_text` 把整段子串包上标签。两条分支共用同一套 snippet 裁剪与标签包裹逻辑。

### 它不解决什么

**其一，不改候选集的打分。** `included_ids` 只是额外加进结果列表的条目，不参与 BM25/匹配分计算；它们以 `curated: true` 出现，没有 `text_match` 字段。想影响排序仍要靠 override 的 `filter_by` 或排序字段。

**其二，pinned 位置不是绝对的。** 合并算法按「当前结果列表长度 + 1 是否等于 override 位置」来决定是否插入置顶项；如果置顶位置大于最终结果条数，剩余置顶项在循环结束后追加到列表末尾。位置值不会凭空创造空槽。

**其三，高亮只对字符串字段生效。** `Collection::search` 里只有 `STRING` 与 `STRING_ARRAY` 类型字段会调 `highlight_result`；数值、布尔、地理点字段没有高亮。并且 `query == "*"` 时完全跳过高亮字段处理。

**其四，infix 高亮有长度上限。** infix 分支要求 `text.size() < 100`，更长的字段不做子串高亮，避免在大文本上逐个字符扫。

### 上下游是谁

上游是 `Collection::search` 的 HTTP 参数：`pinned_hits` 字符串（如 `"p1:1,p2:2"`）由 `parse_pinned_hits` 解析成 `pinned_hits` 映射，`hidden_hits` 字符串按逗号拆成 `hidden_hits` 列表，`enable_overrides` 决定是否应用集合上保存的 override 规则。`curate_results` 产出的 `included_ids` / `excluded_ids` / `filter_overrides` 交给 `Index::run_search`，其中 `process_curated_ids` 把 included 按位置填进 `included_ids_map`，`collate_included_ids` 把文档塞进 `curated_topster`。下游是 `Collection::search` 的合并循环：`populate_result_kvs` 把两张 Topster 转成 KV 列表，按位置交错成 `result_group_kvs`，再对当前页逐条调 `highlight_result`。

<figure class="wiki-viz" data-viz="typesense-pinned-hits-steps" data-kind="step-machine" data-title="parse_pinned_hits 把位置键映射到文档 ID"></figure>

## 数据结构长什么样

### pinned_hits 的映射与 parse 规则

`parse_pinned_hits(const std::string&, std::map<size_t, std::vector<std::string>>&)` 把 `"id1:1,id2:1,id3:3"` 解析成 `map<size_t, vector<string>>`：键是 1 起始的位置，值是该位置上的多个文档 id。实现细节有三点：按逗号切分每段后用「从末尾向前找最后一个 `:`」切出 id 与 pos（因此 id 本身含冒号也能保留）；`index == 0` 判非法格式（冒号在最前面说明 id 为空）；`pos` 必须为正整数且不能为 0，否则返回 400 错误。同一个位置出现多次时 `pinned_hits[position].emplace_back(pinned_id)` 追加，所以位置 1 可以钉多篇文档——它们按加入顺序连续占据该位置之后的结果槽位。

### curate_results 的三个输出集合

`curate_results` 的签名里有六个关键参数：输入是 `pinned_hits`、`hidden_hits`、`enable_overrides`、`already_segmented`，输出是 `included_ids`（`vector<pair<uint32_t, uint32_t>>`，第二项是位置）、`excluded_ids`（`vector<uint32_t>`）、`filter_overrides`（`vector<const override_t*>`）与 `filter_curated_hits`。内部维护 `std::set<uint32_t> excluded_set` 与 `excluded_ids` 同步：前者用于 O(log n) 判重，后者按顺序交给索引层。`included_ids` 里位置值来自 override 的 `hit.position` 或 `pinned_hits` 的位置键。

### curated_topster 与 topster

`search_params` 里有两个 `Topster` 指针：`topster` 存常规检索的命中，`curated_topster` 存被 included 的文档。`Topster` 的条目带 `distinct_key` 字段，合并时 `override_result_kvs` 按 `distinct_key`（位置）排序，常规 `raw_result_kvs` 按原有排序保留。`CURATED_RECORD_IDENTIFIER` 是定义在 `include/collection.h` 的常量 `100`，被写进置顶条目的 `match_score_index`，输出阶段据此判断写 `"curated": true` 还是 `"text_match": scores[...]`。

### highlight_t 与 highlight_field_t

`highlight_result` 的输出 `highlight_t` 包含 `field`（字段名）、`match_score`、`matched_tokens`（命中的原文片段）、`snippets`（包好标签的片段）、`indices`（数组字段命中下标）、`values`（`highlight_full_fields` 时整字段高亮结果）。`process_highlight_fields` 生成的 `highlight_field_t` 描述要处理哪些字段、是否 `fully_highlighted`、是否 `infix`。`highlight_text` 接收 `token_offsets`（`map<size_t, size_t>`，起止字节偏移）、`snippet_start_offset` / `snippet_end_offset`、`index_symbols`（哪些字符算索引符号），按偏移把匹配段用 `highlight_start_tag` / `highlight_end_tag` 包起来。

### 高亮参数与四个边界值

`highlight_result` 的入参里四个数值决定片段形态：`snippet_threshold`（默认 5，命中 token 数不超过它就整段高亮）、`highlight_affix_num_tokens`（命中词前后各保留多少上下文 token）、`highlight_start_tag` / `highlight_end_tag`（默认 `<mark>` / `</mark>`，可自定义成 `<em>` 等）。`highlight_fully` 为真时额外生成整字段高亮结果 `values`，并关闭「超过阈值提前 break」的裁剪。`index_symbols` 是长度 256 的 `uint8_t` 数组，把 `symbols_to_index` 里的字符标成 1，供 `highlight_text` 判断尾随字符是不是应保留的标点：只有当字符「不是字母数字、是 ASCII、且不是索引符号」时才从结束偏移里剔除。

### 输出 JSON 的两种形状

单值字符串字段的 `h_json` 形状是 `{field, matched_tokens, snippet, value?}`；数组字符串字段（`STRING_ARRAY`）是 `{field, matched_tokens, indices, snippets, values?}`——`matched_tokens` 与 `snippets` 是数组，`indices` 指出命中发生在数组的第几个元素。判断依据是 `highlight.indices` 是否为空。`highlights` 数组在写入 `wrapper_doc` 前会按 `highlight_t` 的排序规则排一次序，保证同一文档里多个字段的高亮顺序稳定。输出阶段还有一个分支：若该条目的 `match_score_index == CURATED_RECORD_IDENTIFIER`（常量 100），写 `"curated": true` 而不写 `text_match`；否则写 `text_match` 分数。这就是调用方区分「这条是置顶塞进来的」与「这条是按分数搜出来的」的唯一标志。

<figure class="wiki-viz" data-viz="typesense-curated-topster-merge" data-kind="collection-state" data-title="curated_topster 与常规 Topster 的合并"></figure>

## 怎么实现的

### 第一步：解析 pinned_hits 与 hidden_hits

`Collection::search` 先调 `parse_pinned_hits(pinned_hits_str, pinned_hits)`，失败直接返回 400 和错误消息。`hidden_hits` 字符串用 `StringUtils::split(hidden_hits_str, hidden_hits, ",")` 按逗号切成 id 列表。随后调 `curate_results(query, enable_overrides, pre_segmented_query, pinned_hits, hidden_hits, included_ids, excluded_ids, filter_overrides, filter_curated_hits)`。注意 `query` 以引用传入，override 的 `remove_matched_tokens` 可能改写它。

### 第二步：hidden_hits 与 override 的 drop/add

`curate_results` 开头遍历 `hidden_hits`：每个 id 调 `doc_id_to_seq_id(hit)`，成功就同时 `excluded_ids.push_back` 与 `excluded_set.insert`；找不到的 id 静默跳过。接着若 `enable_overrides && !overrides.empty()`，把 query 转小写遍历每条 override：带 `filter_by` 的进 `filter_overrides`（交给过滤层处理）；否则按 `MATCH_EXACT`（query 相等）或 `MATCH_CONTAINS`（`contains_word`）匹配规则词。命中后先处理 `drop_hits` 加入排除集合，再处理 `add_hits`——若该 seq_id 已在 `excluded_set` 就跳过，否则 `included_ids.emplace_back(seq_id, hit.position)`。若 `remove_matched_tokens` 为真，把规则词从 query 中替换掉，query 变空时置为 `"*"`。`filter_curated_hits` 记录 override 是否要求对被编排的命中再做过滤。

### 第三步：pinned_hits 在 override 之后加入

override 处理完后遍历 `pinned_hits`：`for (const auto& pos_ids : pinned_hits)` 取位置 `pos = pos_ids.first`，对每个 id 转 seq_id，同样检查 `excluded_set`（被 hidden/drop 的不能置顶），通过后 `included_ids.emplace_back(seq_id, pos)`。这里顺序很重要：pinned 在 override 之后处理，所以 override 的 drop 对 pinned 同样生效；而 `hidden_hits` 在最开头处理，优先级最高。

### 第四步：索引层把 included 放进 curated_topster

`Index::run_search` 调 `process_curated_ids(included_ids, excluded_ids, ...)`：把 included 的 seq_id 填进 `included_ids_vec`、按位置建 `included_ids_map`，并登记 `curated_ids` 集合；`collate_included_ids` 把对应文档直接从存储取出、构造 KV 塞进 `curated_topster`，把位置写进 `distinct_key`。常规检索结果写进 `topster`；`excluded_ids` 作为过滤条件在打分前就把这些文档排除，所以被 drop 的文档不会出现在 `topster` 里。

### 第五步：两张 Topster 排序后交错合并

`Collection::search` 在 `index->run_search` 后 `topster.sort()` 与 `curated_topster.sort()`，分别 `populate_result_kvs` 成 `raw_result_kvs` 与 `override_result_kvs`。`override_result_kvs` 先按 `distinct_key`（位置）排序。合并循环用两个下标 `raw_results_index` 与 `override_kv_index`：每次看 `result_position = result_group_kvs.size() + 1` 是否等于当前 override 的位置，相等就把该 override 条目写进结果列表并把 `match_score_index` 设为 `CURATED_RECORD_IDENTIFIER`，否则推进下一条常规结果；常规结果用完后把剩余 override 条目依次追加。结果列表因此是「位置对齐的交错序列」，置顶项占指定槽位，常规结果填充其余槽位。

### 第六步：高亮字段选择

输出当前页前，若 `query != "*"` 调 `process_highlight_fields(search_fields, include_fields, exclude_fields, highlight_fields, highlight_full_fields, infixes, q_tokens, qtoken_set, highlight_items)`：根据 `highlight_fields` 显式列出的字段或默认规则（在 `search_fields` 内且未被 include/exclude 排除）决定要处理哪些字段，并标记每个字段是否 `fully_highlighted`、是否 `infix`。`highlight_fields` 可为 `["*"]` 或具体字段名列表；未指定时按 `search_fields` 推导。

### 第七步：highlight_result 的两条分支

对每条命中、每个字符串字段调 `highlight_result`。若 `q_tokens` 是单个 `"*"` 直接返回；若 `qtoken_leaves` 为空且不是 infix 查询直接返回（该字段没有任何查询词命中）。**普通分支**：把 `qtoken_leaves` 里的 posting list 交给 `posting_t::get_array_token_positions`，拿到每个数组元素里命中 token 的位置，再按 token 切文本算 `token_offsets`；若命中的是前缀 token（`is_prefix && root_len < raw_token.size()`），只高亮前缀部分而不是整个 token。**infix 分支**：遍历字段值（数组逐项），转小写后若 `text.size() < 100 && text.find(raw_query_tokens.front()) != npos`，记一条匹配；后面逐 token 扫描时遇到 `raw_token.find(raw_query_tokens.front()) != npos` 也把该 token 加入 `token_offsets`。

### 第八步：snippet 裁剪与 highlight_text 包标签

扫描 token 时维护 `snippet_start_offset` / `snippet_end_offset` 与 `highlight_affix_num_tokens`：命中 token 前留若干上下文 token，超过阈值且不在高亮范围内就提前 break（除非 `highlight_fully`）。若命中的 token 数不超过 `snippet_threshold`，整段字段都作为 snippet（起止设成 0 与 `text.size()-1`）。`highlight_text` 遍历 `token_offsets`，遇到起点输出 `highlight_start_tag`，把结束偏移处的尾随标点回退（`!isalnum && is_ascii_char && index_symbols[...] != 1`），截出 `text_token` 记进 `matched_tokens`，输出结束标签；不在高亮区间的字符原样输出。`highlight_fully` 时再对整字段跑一次 `highlight_text` 得到 `values`。

### 第九步：输出 JSON 组装

对每个字段的 `highlight_t`：数组字段（有 `indices`）输出 `field`、`matched_tokens`、`indices`、`snippets`、可选 `values`；单值字段输出 `field`、`matched_tokens[0]`、`snippet`、可选 `value`。结果按 `highlights` 排序后写进 `wrapper_doc["highlights"]`。随后 `prune_document` 按 `include_fields` / `exclude_fields` 裁剪文档本体，若条目的 `match_score_index == CURATED_RECORD_IDENTIFIER` 写 `"curated": true`，否则写 `"text_match"` 分数；地理排序字段额外写 `geo_distance_meters`。

<figure class="wiki-viz" data-viz="typesense-highlight-branch-flow" data-kind="flow-chart" data-title="highlight_text 对 infix 与全字段的分叉"></figure>

## 一次操作里数据怎么变

设集合有 5 篇文档 d1–d5，查询 `"耳机"` 正常命中顺序为 `d1, d2, d3, d4, d5`。请求带 `pinned_hits="d4:1"`、`hidden_hits="d2"`、`limit=4`。

| 步 | 动作 | included_ids | excluded_ids | 结果列表（位置 1..4） |
|---|---|---|---|---|
| 1 | hidden_hits 处理 | — | `[seq(d2)]` | 未开始 |
| 2 | override 遍历（无匹配） | — | `[seq(d2)]` | — |
| 3 | pinned_hits 处理 | `[(seq(d4),1)]` | `[seq(d2)]` | — |
| 4 | 索引层打分（排除 d2） | 同上 | 同上 | 常规结果 `d1,d3,d4,d5` |
| 5 | 合并循环：位置 1 == override 位置 1 | — | — | 第 1 位放 d4（curated） |
| 6 | 常规结果依次填充 | — | — | `d4, d1, d3, d5` |
| 7 | 输出页（limit=4） | — | — | 取前 4 条，d4 带 `curated:true` |

注意 d4 原本也在常规结果里（排第 3），合并后它出现在第 1 位，其余常规结果顺延填满后面的槽位；d2 因 hidden 被排除，从常规结果里消失。若把 `hidden_hits="d2"` 改成 `pinned_hits="d2:1"`，d2 仍会因 `excluded_set` 检查被拒——但如果没有 hidden，则 d2 会作为 curated 条目出现在第 1 位。

再看 override 的 `drop_hits`：某条 override 规则命中查询后把 `d3` 放进 `drop_hits`。`curate_results` 把 `seq(d3)` 加入 `excluded_ids` 与 `excluded_set`；若同一 override 的 `add_hits` 里有 `d3`，因为 `excluded_set.count(seq_id)` 非零，`add_hits` 被跳过——drop 优先于 add。若另一条 override 的 `add_hits` 里也有 `d3`，因为 drop 先处理并已进集合，同样被拦下。

高亮侧：当前页 4 条命中里，字段 `title` 是字符串，`q_tokens=["耳机"]`。对 `title="蓝牙耳机 Pro"`：普通查询分支里 `get_array_token_positions` 给出「耳机」的偏移，`token_offsets` 记 `{start,end}`，`highlight_text` 输出 `"蓝牙<em>耳机</em> Pro"`，`matched_tokens=["耳机"]`。若查询是 infix 模式 `"蓝牙耳"`，普通 token 没命中，infix 分支把 `title` 转小写后 `find("蓝牙耳")` 成功，同样把该子串包上标签；`text.size() >= 100` 的长字段则直接跳过高亮。

把位置合并与高亮放到同一次请求里看：合并循环先用 `override_result_kvs` 的 `distinct_key` 与 `result_group_kvs.size()+1` 比较，相等就放置顶条目、把 `match_score_index` 设为 `CURATED_RECORD_IDENTIFIER`；不相等就放常规结果并推进 `raw_results_index`。因此第 1 位是 curated 的 d4，常规结果 d1、d3、d5 依次占第 2、3、4 位（d2 已被 hidden 排除，不在常规列表里）。输出阶段对当前页每条 `result_group_kvs` 取文档、调 `highlight_result` 生成 `highlights`、再按 `match_score_index` 决定写 `curated: true` 还是 `text_match` 分数——置顶项与常规项在这里走同一套文档读取与高亮代码，区别只在输出字段名。

最后注意 `total_found` 与分页的联动：`total_found = all_result_ids_len`，而 `all_result_ids_len` 在 `Index::run_search` 末尾加上了 `curated_topster->size`，被 `excluded_ids` 排除的 d2、d3 从未计入。因此置顶会让总数加一、drop 会让总数减一，而分页的 `start_result_index` / `end_result_index` 是在合并后的 `result_group_kvs` 上切片，置顶文档只出现在它占位的那个位置，不会在后续页重复出现。

<figure class="wiki-viz" data-viz="typesense-drop-hits-diff" data-kind="state-diff" data-title="drop_hits 生效前后的最终列表"></figure>

## 关键取舍

### 取舍一：pinned 占槽而非重排，换「置顶不影响后续排序」

合并时置顶项按位置插进结果列表、常规结果按原顺序填充剩余槽位，代价是置顶文档与常规文档的相对次序被打断，且输出里必须用 `curated: true` 区分（否则调用方会疑惑为什么第 1 名没有 `text_match`）。若改成「给置顶文档加最高分再统一排序」，实现更统一，但会污染评分模型、且无法做到「同位置钉多篇」「位置 3 才钉」这种精确槽位控制。

### 取舍二：hidden/drop 用 excluded_ids 而非过滤条件，换作用阶段可控

把被屏蔽的 id 放进 `excluded_ids`，在索引层作为过滤排除，不进入打分；代价是这些 id 要先经 `doc_id_to_seq_id` 查一次映射（不存在的 id 静默忽略）。若把它们改写成 `id:!=[...]` 之类的 filter，语义接近但会与用户自己的 filter 混在一起、难以区分来源；显式 `excluded_ids` 还能与 `included_ids` 做集合优先级判断。

### 取舍三：高亮在输出页内做，换计算量与一致性的平衡

`highlight_result` 只对当前页命中的字符串字段执行，不预先为所有候选算高亮；代价是翻页时每页都要重算，但节省了大量未被展示文档的高亮计算。若在打分阶段就生成高亮，结果可缓存复用，却把高亮成本压进热路径且需要为不同 `highlight_fields` 参数重算。

### 取舍四：infix 用子串 find 而非词位置，换子串命中的可用性

infix 查询没有完整 token 边界，`highlight_result` 用 `text.find(raw_query_tokens.front())` 找子串，且限制 `text.size() < 100`；好处是「蓝牙耳」这种半词也能高亮，代价是长字段不高亮、且子串匹配的偏移可能与实际匹配的词位置不完全对应（一个 token 里包含查询前缀时整段 token 被标出，前缀裁剪逻辑另处理）。

## 边界与常见误解

**误解一：以为 pinned 的文档一定出现在结果里。** 若同一文档同时出现在 `hidden_hits` 或 override 的 `drop_hits` 里，它进了 `excluded_set`，pinned 处理时会跳过它；hidden/drop 优先于 included/pinned。

**误解二：以为位置 1 只能钉一篇文档。** `parse_pinned_hits` 用 `pinned_hits[position].emplace_back(pinned_id)` 追加，同一位置可以钉多篇，它们按加入顺序连续占位。

**误解三：以为 pinned_hits 的位置可以为 0 或负数。** 解析时要求 `is_positive_integer(pinned_pos)` 且 `position != 0`，否则返回 400；格式错误（找不到冒号、冒号在最前）同样 400。

**误解四：以为 pinned 文档参与 `text_match` 排序。** 合并时置顶条目 `match_score_index` 被设为 `CURATED_RECORD_IDENTIFIER`（100），输出写 `curated: true` 而不写 `text_match`；它不参与评分比较。

**误解五：以为 drop_hits 等于 filter。** `drop_hits` 在 `curate_results` 里转成 `excluded_ids`，是检索后的结果排除；filter 是在打分前缩小候选集。两者都让文档不出现，但作用阶段与对 facet / total_found 的影响不同（`total_found = all_result_ids_len`，已含 `curated_topster->size`，已排除 excluded）。

**误解六：以为 `highlight_fields` 不传就不高亮。** 未显式指定时 `process_highlight_fields` 按 `search_fields` 推导默认要高亮的字段（并可被 `include_fields` / `exclude_fields` 裁剪）；显式传 `["*"]` 表示所有搜索字段。

**误解七：以为所有字段类型都能高亮。** 只有 `STRING` 与 `STRING_ARRAY` 字段进入 `highlight_result`；数值、布尔、地理点字段没有高亮输出。`query == "*"` 时连字符串字段也跳过。

**误解八：以为 infix 高亮能覆盖任意长度文本。** infix 分支要求 `text.size() < 100`，长字段不高亮；普通分支的 snippet 也受 `snippet_threshold` 与 `highlight_affix_num_tokens` 限制，超出只截取命中附近片段。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/collection.cpp` | `parse_pinned_hits` | 解析 `id:pos` 字符串为位置映射，校验格式与正整数 |
| `src/collection.cpp` | `curate_results` | hidden/drop/add/pinned 的优先级处理与 included/excluded 输出 |
| `src/collection.cpp` | `highlight_result` / `highlight_text` | infix 与普通分支的高亮、snippet 裁剪与标签包裹 |
| `src/collection.cpp` | `process_highlight_fields` | 决定高亮字段、是否全字段、是否 infix |
| `include/collection.h` | `CURATED_RECORD_IDENTIFIER` | 置顶条目在 `match_score_index` 的哨兵值 100 |
| `src/index.cpp` | `process_curated_ids` / `collate_included_ids` | 把 included 位置填进映射并塞进 curated_topster |
| `include/index.h` | `Topster` / `collate_included_ids` | 常规与 curated 两张收集器表 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/collection.cpp` 的 `curate_results` 与 `highlight_result` 实现。
- [Typesense 结果排序与置顶文档](https://typesense.org/docs/latest/api/search.html#pinned-hits)：`pinned_hits` / `hidden_hits` 参数的请求格式。
- [Typesense 高亮文档](https://typesense.org/docs/latest/api/search.html#highlighting)：`highlight_fields` / `highlight_full_fields` 与返回结构。
- [Typesense 覆盖规则（Curation）](https://typesense.org/docs/latest/api/curation.html)：override 的 `drop_hits` / `add_hits` / `position` 语义。

## 与主核 / AI 的关系

主核的查询结果编排同样需要区分「过滤」「置顶」「屏蔽」三种操作：过滤是计划期缩小候选，置顶/屏蔽是结果期的列表改写。Typesense 用 `excluded_ids` 与 `included_ids` 两张清单把结果期操作显式化，并在合并阶段按位置交错，好处是排序模型不被污染、优先级（hidden/drop > included/pinned）有明确判据。工程启示有三条：其一，**结果编排与评分分离**，不要用加分来模拟置顶；其二，**优先级要写成集合判断**，`excluded_set.count` 这一行就同时覆盖了 hidden 与 drop 对 pinned/add 的压制；其三，**高亮是展示层计算**，只对当前页做、并按查询模式分叉（分词位置 vs 子串查找），避免把展示成本塞进检索热路径。

对 AI 工程而言，这套机制对应「检索结果的业务规则层」：agent 或应用在拿到检索结果后常有「置顶商品 / 屏蔽违规内容 / 只显示某类目」的需求，把它们建成独立的 result-curation 步骤（带明确的优先级与可审计输出），比把规则揉进查询语句或打分函数更可控，也更容易解释「为什么这条结果排第一」。
