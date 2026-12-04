---
project: typesense
feature: filter-facet-index
title: 数值、分面与排序的辅助索引
page_type: feature
schema_version: 1
refs:
  - path: include/num_tree.h
    symbols: [num_tree_t, int64map, insert, search, range_inclusive_search]
  - path: src/num_tree.cpp
    symbols: [insert, search, range_inclusive_search]
  - path: include/adi_tree.h
    symbols: [adi_tree_t, index, rank, NOT_FOUND]
  - path: include/field.h
    symbols: [filter, facet, facet_count_t, facet_info_t, sort_by, parse_filter_query, extract_num_comparator, GeoPoint]
  - path: src/index.cpp
    symbols: [do_filtering, do_facets, compute_facet_infos, facet_token_hash, compute_facet_stats]
---
## 一句话职责

为主倒排之外的三类查询各自维持一份旁路索引：数值/布尔的取值到文档号映射、facet 值的哈希计数表、字符串字段的字典序名次表，让过滤、分面与排序都不必回扫主倒排。

## 机制是什么

Typesense 的检索是「主倒排管命中、旁路索引管约束」的两层结构。`Index` 的私有字段把这份分工写得很清楚：`search_index`（字段名 → `art_tree*`）是主倒排；`numerical_index`（字段 → `num_tree_t*`）、`facet_index_v3`（字段 → 四片分面表）、`sort_index`（字段 → 文档号到 int64 值的哈希）、`str_sort_index`（字段 → `adi_tree_t*`）、`geopoint_index`（字段 → S2 词项到文档号）、`geo_array_index`（字段 → 文档号到打包经纬度数组）是六份旁路。它们全部在写入时由 `index_field_in_memory` 按字段类型分别填充。

**数值索引用 `std::map<int64_t, void*>`。** `num_tree_t` 只有一个成员 `int64map`，键是数值本身、值是该值命中的文档号集合（`void*`，可能是紧凑 ID 列表也可能是标准块链）。所有类型都被折叠成 int64：`int32`/`int64` 直接转，`bool` 转 0/1，`float` 走 `Index::float_to_in64_t` —— 那个函数先 `memcpy` 成 int32，负数时异或 `INT32_MAX`，目的是让「float 的 int64 表示」保持 IEEE 754 的全序，这样范围查询可以直接按整数区间扫。geo 点也用 `GeoPoint::pack_lat_lng` 把 `lat*1000000` 与 `lng*1000000` 塞进一个 int64 存进 `sort_index`。

**范围查询靠有序 map 的顺序遍历。** `num_tree_t::range_inclusive_search(start, end, ...)` 从 `int64map.lower_bound(start)` 开始，边遍历边把每个值的文档号全部 uncompress 出来拼进 `consolidated_ids`，到超过 `end` 为止。`search(comparator, value, ...)` 按比较符走五条分支：`EQUALS` 直接 `find`；`GREATER_THAN`/`GTE` 从 `lower_bound` 一路扫到末尾；`LESS_THAN`/`LTE` 从 `begin()` 扫到 `lower_bound`。拼完之后一律 `gfx::timsort` 排序、`unique` 去重，再与调用方已有的结果做 `ArrayUtils::or_scalar`。

**分面索引是「哈希值 → 计数」的稀疏表，按文档号取模分四片。** `facet_index_v3` 的类型是 `字段 → std::array<facet_map_t*, ARRAY_FACET_DIM>`，`ARRAY_FACET_DIM = 4`；写入时 `facet_index_v3[afield.name][seq_id % ARRAY_FACET_DIM]->emplace(seq_id, std::move(fhashvalues))`。分片的目的是把并发写分散到四个独立哈希表上。存的值是 `facet_hash_values_t`：一个长度加上一串 `uint64_t` facet 哈希。哈希由 `Index::facet_token_hash` 算出 —— 数值字段直接存原生值（float 用 `reinterpret_cast<float&>(hash) = f`），字符串走 `StringUtils::hash_wy`；多词的分面值用 `StringUtils::hash_combine` 把每个词的哈希连起来，**整个值成为一个哈希**，所以「South Africa」与「Africa South」是不同 facet。

**字符串排序用另一棵树算名次。** `adi_tree_t` 是一棵按字节分叉的 trie，每个节点记 `scions`（子树内的键数），`index(id, key)` 插入时沿路径给每个节点 `scions++`，`rank(id)` 从 `id_keys` 反查键、再沿路径累加「排在我前面的键数」。注意 `rank` 是**按 seq_id 现算**，不是预存的名次；而且 `index_field_in_memory` 在插入前做了 `StringUtils::tolowercase(raw_str)` —— 字符串排序是不区分大小写的。

**geo 走 S2 的区间词项编码。** 单点字段用 `S2RegionTermIndexer` 的 `GetIndexTerms(point, "")` 生成一组覆盖该点的 S2 cell 词项，把 `字段 → (词项 → 文档号列表)` 存进 `geopoint_index`；地理数组字段额外把「文档号 → `[count, packed_lat_lng...]`」存进 `geo_array_index`，用于过滤阶段的精确复核。查询时先用 `S2Cap`（半径）或 `S2Loop`（多边形）生成查询词项，取并集得到候选，再用 `query_region->Contains` 逐点精确判定 —— **粗筛用索引、精筛用原始坐标**。

**过滤的解析也是数据。** `field.h` 里的 `filter` 结构是 `field_name` + `values` + `comparators` 三件；`filter::parse_filter_query` 把 `price:>100` 这种句子拆开，`filter::extract_num_comparator` 负责识别运算符 —— 注释明确说「必须先比较两字符运算符」（`<=`、`>=` 先于 `<`、`>`），否则 `<=` 会被误读成 `<`；范围用 `RANGE_OPERATOR()` 返回的 `..`。

## 怎么实现的

**过滤是逐条过滤子句做集合运算。** `Index::do_filtering` 对每条 `filter` 分支处理，产出该子句的 `result_ids` 与 `result_ids_len`，然后：第一条子句直接接管 `filter_ids`，后续每条都与已有结果做 `ArrayUtils::and_scalar`。`id` 字段被单独处理（把字符串转成 `std::stoul` 后排序）；没有对应索引的字段被直接 `continue` 跳过；最后若结果为空则释放并置空指针。

**每条子句各走各的索引。** 整数与 float 走 `num_tree_t::search` / `range_inclusive_search`（float 先 `float_to_in64_t`）；布尔走 `num_tree_t`，但 `NOT_EQUALS` 需要「全集减去该值命中的集合」—— 源码为此拉起 `seq_ids->uncompress()` 全量文档号再 `exclude_scalar`；geo 先按 S2 词项取候选再精筛；字符串走主倒排树 —— 把过滤值 `Tokenizer` 切成多个 token（国名带空格的情形），在 `search_index` 里各取叶子，全部命中才 `posting_t::intersect`，并要求「命中 token 数 == 查询 token 数」，然后 `EQUALS`/`NOT_EQUALS` 再做一次 `get_exact_matches` 求整值相等（`CONTAINS` 不做），`NOT_EQUALS` 最后用 `exclude_scalar` 从全集（或已有 `filter_ids`）里减掉。

**分面先算「用不用 facet_query」。** `compute_facet_infos` 对每个分面字段填 `facet_info_t`：`should_compute_stats` 在字段不是 string/bool（含数组）时为真；若该字段同时被 `facet_query` 指定且查询非空，就置 `use_facet_query = true` —— 此时它把 facet_query 文本也走一遍 `Tokenizer` 得到 qtokens，再调 `search_field`（`token_order = MAX_SCORE`、`prefix = true`、`max_typos` 取 `facet_query_num_typos`）在分面字段自己的树上搜一遍，得到「哪些 facet 哈希匹配」和「哈希到原始 token 的映射」。布尔字段的 `facet_query` 会先把 `true`/`false` 归一成 `1`/`0`。

**分面计数是遍历结果集。** `do_facets` 对每个分面字段、每个 `result_ids` 里的文档：按 `doc_seq_id % ARRAY_FACET_DIM` 选片、在该片找这个文档的 `facet_hash_values_t`；每个哈希若需要统计就 `compute_facet_stats` 累加 `fvmin/fvmax/fvsum/fvcount`；若没有 facet_query 或该哈希被 facet_query 命中，就 `result_map[fhash]` 累加计数并记下 `doc_id` 与 `array_pos`（数组字段的第几个元素）。`group_limit` 非零时改走 `hash_groups`：把 `distinct_id` 塞进集合，计数推迟到读取 `size()` —— **分组分面不能流式累加，只能先聚组再计数**。

**stats 是按类型强转的。** `compute_facet_stats` 拿 `uint64_t raw_value` 后按字段类型各自 `reinterpret_cast`：int32/int64 直接截断，float 用 `reinterpret_cast<float&>(raw_value)` 把哈希位重新解释回浮点。这是「哈希里存的就是原生位模式」这条设计的直接后果。

**排序映射把三种字段归一成同一个数组。** `populate_sort_mapping` 产出 `sort_order[3]`（`ASC` 记 `-1`、`DESC` 记 `1`，以便最后统一取负比较）、`geopoint_indices` 与 `field_values[3]`（每格是「一个稀疏哈希表指针」或一个哨兵）。`_text_match` 用 `text_match_sentinel_value`、`_seq_id` 用 `seq_id_sentinel_value`、字符串用 `str_sentinel_value`（真正取值时再查 `str_sort_index`）、`GEOPOINT_ARRAY` 置 `nullptr` 并记进 `geopoint_indices`、其余数值直接用 `sort_index.at(name)`。

## 关键取舍

**源码事实：** `num_tree_t::range_inclusive_search` 会在结果为空时也执行 `&consolidated_ids[0]` 取址 —— `std::vector` 为空时这是未定义行为，源码中没有针对空区间的前置判断。**源码事实：** 所有数值类型（含 float、bool、geo 坐标）都被压进同一个 `int64` 键空间，`float` 的转换用「负数异或 `INT32_MAX`」而非标准位翻转（后者通常是异或 `0x80000000`），是这套代码自己的约定。**源码事实：** `facet_index_v3` 的键是 `seq_id`（内部自增号），不是用户可见的文档 ID，因此 facet 表与文档 ID 解耦。**源码事实：** `adi_tree_t::index` 在 `id_keys` 里已存在该 `id` 时直接返回，即同文档重复索引被静默忽略；`rank` 每次都从 `id_keys` 反查字符串再重走一遍路径，没有缓存名次。**源码事实：** `str_sort_index` 写入前对字符串做了 `tolowercase`，所以字符串字段的排序是大小写不敏感的，而分面哈希 `hash_wy` 用的是原始 token。

**架构推论：** 把「约束」拆成六份旁路索引，是为了让过滤、分面、排序三者都变成「查一份小表 + 集合运算」，而不用回主倒排再逐文档判定。代价是**写入放大**：同一篇文档要更新主倒排、数值树、分面片、排序表（可能两套）、geo 索引 —— 这也解释了为什么 Typesense 把索引设计成「读多写少」并让写入走批处理。

**架构推论：** 全部折叠成 `int64` 是一个极强的简化：范围过滤、排序比较、geo 距离都能用同一套整数比较。代价是**精度与语义被压平** —— float 转 int64 后的序是单调的但没有精度保证，`geo` 坐标被乘一百万取整，`facet_token_hash` 里直接存 float 位模式，这些都需要调用点自己知道「我拿到的是哈希还是值」。`compute_facet_stats` 里的 `reinterpret_cast<float&>` 就是这条约定最脆的落点。

**架构推论：** 按 `seq_id % 4` 分片只是把写并发摊到四张表上，读的时候仍然要按文档号算片号。这让「为某个文档更新分面」变成 O(1) 定位，但「遍历某个字段的所有 facet 值」变成四次遍历合并 —— 源码里没有这样的全局遍历入口，因为分面永远是「在结果集上」计算的。

**而有一处主核明显更强：索引的一致性与可事务化。** 主核 `engine/db/` 的所有索引（heap、btree、各模态）都挂在同一套 catalog 与 WAL 下，索引的创建、填充、回滚是一体的；这里的六份旁路索引是各自独立的堆结构，`refresh_schemas` 与 `remove_field` 分别清理，没有任何跨索引的原子性 —— 一次失败的批写入可能让主倒排与分面表处于不一致状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/num_tree.h` | `num_tree_t` | 数值索引唯一成员 `int64map`：值 → 文档号集合 |
| `include/num_tree.h` | `int64map` | `std::map<int64_t, void*>`，靠有序性做范围扫描 |
| `include/num_tree.h` | `range_inclusive_search` | 闭区间扫描，边扫边拼 ID 再排序去重 |
| `src/num_tree.cpp` | `search` | 按 `NUM_COMPARATOR` 五条分支取集合再或运算 |
| `src/num_tree.cpp` | `insert` | 同值合并，已存在则跳过 |
| `include/adi_tree.h` | `adi_tree_t` | 字符串排序的名次树，节点记子树键数 `scions` |
| `include/adi_tree.h` | `rank` | 按 `seq_id` 反查键并累加前驱键数 |
| `include/adi_tree.h` | `NOT_FOUND` | `INT64_MAX`，缺失字符串的排序占位 |
| `include/field.h` | `filter` | 一条过滤子句：字段名 + 值数组 + 比较符数组 |
| `include/field.h` | `parse_filter_query` | 把 `field:值` 句子解析成 `filter` 列表 |
| `include/field.h` | `extract_num_comparator` | 先比两字符运算符再比一字符，`..` 表示闭区间 |
| `include/field.h` | `facet` / `facet_count_t` / `facet_info_t` | 分面结果表、计数项、查询期元信息 |
| `include/field.h` | `sort_by` | 排序键：名称、方向、text_match 分桶、geo 半径与精度 |
| `include/field.h` | `GeoPoint` | 经纬度打包/解包与距离换算（英里转米） |
| `src/index.cpp` | `do_filtering` | 逐子句取集合，第一条接管、后续 `and_scalar` |
| `src/index.cpp` | `do_facets` | 遍历结果集按 `seq_id % 4` 选片累加计数 |
| `src/index.cpp` | `compute_facet_infos` | 决定是否走 facet_query、是否算 stats |
| `src/index.cpp` | `facet_token_hash` | 数值存原生位模式，字符串走 `hash_wy` |
| `src/index.cpp` | `compute_facet_stats` | 按字段类型重新解释哈希得到 min/max/sum |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [S2 Geometry 库](https://github.com/google/s2geometry)
- [Typesense 过滤语法文档](https://typesense.org/docs/latest/api/search.html)
- [Typesense 分面检索文档](https://typesense.org/docs/latest/api/search.html)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的过滤与排序最终都落到 B-tree 扫描或堆扫描上，索引入口统一在 `spi/table_opener.c`；Typesense 为每类约束单独造一份旁路索引。这是「一种通用索引」与「多种专用索引」的路线差异。

**其一，折叠类型空间的收益与代价。** 把 int32/int64/float/bool/geo 全部折成 int64，换来过滤与排序只写一套比较逻辑。对 agent 的启示：**把「可排序/可比」的语义统一到一个有序域，能大幅减少分支**；但必须在边界处显式记录「这个 int64 是什么」，否则就会出现 `reinterpret_cast<float&>` 这种只有作者懂的代码。

**其二，过滤是集合运算而不是逐行判定。** 每条子句产出 ID 集合再求交，这比「扫所有文档逐个判条件」快得多。对 agent 的启示：**凡是能在索引层直接产出候选集的约束，都不要留到评分阶段做布尔判定** —— 前者是集合运算、后者是逐条解释。

**其三，分面必须基于结果集。** `do_facets` 只遍历 `result_ids`，从不遍历全库。对 agent 的启示：**统计类需求的输入必须是「已经筛好的集合」**，否则每次统计都是全表扫；而 `hash_groups` 那条「分组分面只能先聚组再计数」更是提醒：**一旦引入分组，流式累加就不成立了**。

**其四，精确筛与粗筛分离。** geo 查询先用 S2 词项取候选、再用原始坐标精确判定。对 agent 的启示：**近似索引负责召回率、精确判定负责准确率，两段之间必须有一处显式的「复核」步骤**，否则误差会直接进结果集。

**其五，旁路索引的原子性是最大风险。** 六份索引各自更新、各自清理，没有统一事务。对 agent 的启示：**多索引写入必须能回答「写到一半失败怎么办」**；若答案只能是「重建索引」，就要把重建路径做成常规能力而不是应急预案。
