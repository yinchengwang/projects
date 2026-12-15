---
project: typesense
feature: index-field-dispatch
title: 索引写入的字段分派：一份文档如何按字段类型散落到 ART、num_tree 与 geo 索引
page_type: feature
schema_version: 2
refs:
  - path: src/index.cpp
    symbols: [batch_memory_index, index_field_in_memory, art_inserts, float_to_in64_t, _get_search_index]
  - path: include/index.h
    symbols: [iterate_and_index_numerical_field, index_record, seq_ids, search_index, numerical_index, geopoint_index, geo_array_index, sort_index, str_sort_index, facet_index_v3, infix_index]
  - path: include/field.h
    symbols: [field, faceted_name, is_num_sortable, is_str_sortable, is_array]
  - path: include/num_tree.h
    symbols: [num_tree_t, insert]
  - path: include/adi_tree.h
    symbols: [adi_tree_t, index]
---

# 索引写入的字段分派：一份文档如何按字段类型散落到 ART、num_tree 与 geo 索引

## 先讲个场景

一条文档 `{"id": "42", "title": "wireless headphones", "price": 19.9, "location": [37.77, -122.42], "tags": ["sale","new"]}` 提交进来，用户随后可能发起四类查询：全文搜 `wireless`、价格过滤 `price:>10`、地理圈选 `location:(37.77,-122.42, 5 km)`、facet 统计 `tags`。这四类查询各走一份不同的数据结构——词项进自适应基数树 ART，数字进有序数值树 num_tree，地理点进 S2 编码的 geo 索引，facet 进分片哈希表。它们互不替代：ART 擅长前缀与模糊匹配但做不了数值范围，num_tree 擅长范围比较但存不下词项偏移。Typesense 的写入层做的关键动作，就是把这一条 JSON 文档按字段类型拆开，把每个字段的值写进它该去的那份索引。这一页讲的正是这个「拆分与散落」的过程。

更值得注意的是：同一个字段可能同时写进多份索引。`price` 是浮点字段，它进 `numerical_index` 供过滤，若声明了 `sort` 又进 `sort_index` 供排序；一个非字符串的 facet 字段还会额外写进 ART 的 `_fstr_` 变体供 fstring 过滤。理解「一份文档写多处」是理解后续删除必须级联撤除所有索引的前提。

## 一句话职责

把批次里每条文档按字段名分发给对应的 `index_field_in_memory`，再依据字段类型把值写进 ART、num_tree、geo、facet、sort 等各自的子索引，全部以 `seq_id` 作为串联键。

## 机制是什么

### 两次并行：先按记录、再按字段

`batch_memory_index` 的写入分两轮并行。第一轮是 `validate_and_preprocess`：把批次切成分片，每个分片线程串行跑校验与预处理（强转、算 token 偏移与 facet hash、准备 del_doc），完成后在主线程汇合。第二轮才是指数分派：主线程收集本批出现过的所有字段名 `found_fields`，对每个字段 `enqueue` 一个任务到线程池，任务内容是 `index->index_field_in_memory(f, iter_batch)`。也就是说，写入的并行粒度是「字段」而非「记录」——标题字段一个线程、价格字段一个线程，各自扫完整批文档。等所有字段任务完成，条件变量 `cv_process` 通知主线程继续。这个设计让「一条文档写多处」变成「每个字段独立横扫批次」，不同字段的子索引写入互不争用。

### 按字段类型分派到子索引

`index_field_in_memory` 内部是第二条分派链。它先看字段是不是 `id`：是的话只往 `seq_ids` 里 upsert 一次 seq_id 就返回，不建任何词项。接着看 `afield.index`，非索引字段直接返回。然后按类型分叉：字符串或「非地理点的 facet 字段」走 ART 路径，把 token 写进 `search_index`；非字符串字段按 `INT32`、`INT64`、`FLOAT`、`BOOL`、`GEOPOINT`、`GEOPOINT_ARRAY`、其余数组类型分别调用 `iterate_and_index_numerical_field`，在回调里把值写进 `numerical_index`、`geopoint_index` 或 `geo_array_index`。最后若字段可排序，再写 `sort_index` 或 `str_sort_index`。理解这条链，就理解了「为什么一个字段能同时出现在多个子索引里」——因为分派不是排他的 if/else，字符串路径和排序路径可以叠加执行。

### 回调式遍历把「遍历」与「写入」解耦

所有数值类字段共用一个遍历器 `iterate_and_index_numerical_field`：它接收一个 `iter_batch`、一个字段定义 `afield` 和一个可调用对象 `func`，依次遍历每条记录，跳过 `indexed` 失败、缺字段或 `afield.index == false` 的记录，再调 `func(record, seq_id)`。真正决定「写进哪」的是调用方传进来的 lambda——`INT32` 传的是 `num_tree->insert(value, seq_id)`，`GEOPOINT` 传的是把 S2 term 写进 `geo_index[term]`。这种模板 + lambda 的写法让遍历逻辑只写一遍，各类型的差异收敛到几行回调里。读源码时把遍历器当成「公共骨架」，把 lambda 当成「各类型的写入策略」，就不会被重复的循环结构迷惑。

## 数据结构长什么样

### 子索引的全家桶

`Index` 类里有一组以字段名为键的映射，每个字段按类型占用其中若干个：`search_index`（`art_tree*` 词项树，字符串字段与 facet 变体）、`numerical_index`（`num_tree_t*` 数值树，整数/浮点/布尔/数值数组）、`geopoint_index`（`term -> vector<seq_id>` 的地理点倒排）、`geo_array_index`（`seq_id -> int64_t*` 打包经纬度数组）、`facet_index_v3`（分片 facet 哈希映射）、`sort_index`（`seq_id -> int64_t` 数值排序值）、`str_sort_index`（`adi_tree_t*` 字符串排序树）、`infix_index`（中缀 token 集合）。这些映射都在 `include/index.h` 里声明，彼此独立，靠字段名和 `seq_id` 关联。理解这份清单，才能明白为什么删除一个文档要逐个子索引去撤。

### seq_id：贯穿所有子索引的共同键

每个子索引都用 `seq_id` 作为定位文档的键：ART 叶子里的 `art_document` 带 `seq_id`、`num_tree` 的 posting 里存 `seq_id`、`geo_index` 的 term 列表里存 `seq_id`、`sort_index` 用 `seq_id` 查排序值、`geo_array_index` 用 `seq_id` 查打包数组。唯一把这些散落索引重新串起来的，是 `seq_ids` 这个 `id_list_t*`——它维护当前所有有效 seq_id 的集合。`index_field_in_memory` 在处理 `id` 字段时往 `seq_ids` 里 upsert，删除时再 erase。这个设计让「一个文档的所有索引条目」可以用同一个整数 ID 定位，而用户可见的 `id` 字符串（如 `"42"`）只通过 RocksDB 的 `get_doc_id_key` 映射到这个整数。理解 seq_id 的核心地位，才能理解后续删除为何是「按 seq_id 级联删除每个字段的索引条目」。

### ART 路径的写入结构

字符串字段的写入不是直接一条条插入，而是先攒一个 `token_to_doc_offsets` 映射：键是 token，值是若干 `art_document`，每个带 `seq_id`、记录得分 `points` 和该 token 在文档里的偏移数组。攒齐整批后，对每个 token 调一次 `art_inserts` 批量插入，同时传入该 token 在整批里的 `max_score`。为什么要攒批？因为同一个 token 在多篇文档里出现，ART 的一个叶子挂一份 posting list，逐条插入会造成反复拆分与合并；攒批后一次调用可以让底层一次性 append。facet 字段还有额外分支：把 `field_index` 里预处理好的 `facet_hashes` 写进 `facet_index_v3[field_name][seq_id % ARRAY_FACET_DIM]`——用 seq_id 取模分片，把 facet 哈希分散到 4 个桶以降低锁争用。

### 数值路径的写入结构

数值字段的写入是逐类型编码的：`INT32` 把值 `get<int32_t>()` 后直接 `num_tree->insert(value, seq_id)`；`INT64` 用 `get<int64_t>()`；`FLOAT` 先 `get<float>()` 再用 `float_to_in64_t` 编成可比较的 int64；`BOOL` 转成 0/1 写进 num_tree；数值数组则把每个元素分别 insert 进同一棵 num_tree，于是「字段值有多个」与「多个文档」在 num_tree 里用同一个 `(value, seq_id)` 二元组表达。地理点走 S2 的 `S2RegionTermIndexer`：把经纬度变成 `S2Point`，用 `GetIndexTerms` 得到若干 term 字符串，每个 term 的倒排列表里 push 一个 seq_id；`GEOPOINT_ARRAY` 还额外把每个点用 `GeoPoint::pack_lat_lng` 压成 int64 存进 `geo_array_index`。

### sort 路径的写入结构

数值字段若 `is_num_sortable()` 为真，还会写进 `sort_index.at(afield.name)`：按整数、浮点、布尔、地理点分别编码成 int64，`doc_to_score->emplace(seq_id, value)`。字符串字段若 `is_str_sortable()` 为真，则把值转小写后 `str_tree->index(seq_id, raw_str)`——`adi_tree_t` 是一棵自适应植入树，用字典序维护 seq_id 的 rank。注意这两条路径与前面的 ART/num_tree 路径是叠加的：一个 `sort` 为 true 的数值字段既进 num_tree（供过滤）也进 sort_index（供排序）。这个「一处写入、多处可见」的结构，正是 f16 要讲的删除必须逐处撤销的原因。

<figure class="wiki-viz" data-viz="typesense-field-dispatch-layers" data-kind="arch-layers" data-title="index_field_in_memory 到各子索引的调用分层：字段谓词决定目标索引"></figure>

## 怎么实现的

### id 字段的特例处理

`index_field_in_memory` 的第一段专门处理 `afield.name == "id"`：遍历批次里每条记录，跳过 `indexed` 失败者，对非 update 记录调 `seq_ids->upsert(record.seq_id)` 后直接 return。这里不建任何词项——`id` 字段从不参与全文检索，它只负责把 seq_id 注册进有效集合。注释点明「for updates, the seq_id will already exist」：update 操作复用原有 seq_id，不需要再 upsert。这个特例说明 seq_id 的注册与字段写入是两件事，前者在 id 字段里完成，后者在其他字段里完成。

### 非索引字段与 facet 变体判定

处理完 id 后，先看 `if(!afield.index) return;`——声明为 `index: false` 的字段到此为止，不写任何子索引（它们只存在磁盘文档里）。接着算一个关键布尔量：`non_string_facet_field = (afield.facet && !afield.is_geopoint())`。它表示「非地理点的 facet 字段也要当字符串索引」——因为 facet 过滤需要一个字符串形态的倒排来定位候选，而 geopoint 例外，它有专门的 geo 索引。这个变量直接影响下一步：`if(afield.is_string() || non_string_facet_field)` 决定走不走 ART 路径。理解这个判定，才能解释为什么一个 int32 的 facet 字段会同时出现在 `search_index` 和 `numerical_index` 两份索引里。

### ART 路径的 token 攒批

进入字符串分支后，代码建一个 `token_to_doc_offsets` 映射和一个 `max_score` 变量。遍历每条记录，从 `record.field_index` 里取出该字段预处理好的 token 偏移与 facet hash：facet hash 写进 `facet_index_v3`，token 偏移组成 `art_document(seq_id, points, offsets)` 塞进 `token_to_doc_offsets[token]`；若字段有 `infix`，再对每个 token 算 `StringUtils::hash_wy` 并写进 `infix_index[field][hash%4]`。循环结束后从 `search_index` 取该字段（或 facet 变体的 `faceted_name()`）对应的 `art_tree*`，对每个 token 调一次 `art_inserts(t, key, key_len, max_score, documents)` 批量插入。这段是整条写入链里最「重」的部分——分词已在预处理阶段完成，这里只做聚合与树插入。

### 数值路径的公共遍历骨架

`if(!afield.is_string())` 分支里是六条并列的 lambda。每条都调用 `iterate_and_index_numerical_field`，后者定义在 `include/index.h` 的模板函数里：遍历 `iter_batch`，跳过无效记录、缺字段记录与 `!afield.index` 记录，用 try/catch 包住 `func(record, seq_id)`——一旦某个值的写入抛异常（比如类型不符），就调 `record.index_failure(400, e.what())` 把这条记录标记为失败。这里有个重要细节：异常只影响当前记录，不会中断整个批次。骨架把「遍历与容错」统一处理，lambda 只管「怎么写入」，这是理解数值写入的关键抽象。

### 浮点与地理点的编码细节

`FLOAT` 字段的 lambda 用 `float_to_in64_t(fvalue)` 把浮点编成 int64——这是 Typesense 让浮点也能用有序 num_tree 做范围查询的办法：编码保持序关系，于是 `>`、`<` 比较可以直接跑在整数树上。`GEOPOINT` 的 lambda 则构造 `S2RegionTermIndexer`（`set_index_contains_points_only(true)`），把 `S2LatLng::FromDegrees(lat, lng).ToPoint()` 得到的点用 `GetIndexTerms(point, "")` 展开成若干 term，每个 term 对应的 `vector<uint32_t>` 里 push 一个 seq_id。`GEOPOINT_ARRAY` 更复杂：先对每个点算 term 集写进 geo_index，再用 `GeoPoint::pack_lat_lng` 把每个点压成 int64，连同数组长度一起存进 `geo_array_index[field][seq_id]`。这些编码细节解释了为什么范围过滤、地理圈选能走索引而不是全表扫描。

### 排序字段的叠加写入

数值分支末尾有一段 `if(afield.is_num_sortable() && afield.type != GEOPOINT_ARRAY)`：遍历记录，按整数/浮点/布尔/地理点分别编码成 int64，`sort_index.at(afield.name)->emplace(seq_id, value)`。字符串字段的排序则在 `else if(afield.is_str_sortable())` 分支：把值转小写后 `str_tree->index(seq_id, raw_str)`，其中 `str_tree` 是 `str_sort_index.at(afield.name)`。注意 `GEOPOINT_ARRAY` 被显式排除在数值排序之外——数组地理点没有单一排序值。这两条路径与前面的主索引写入是叠加关系：一个字段可以同时写进 num_tree 与 sort_index。这种叠加让写入成本上升，但换来了过滤与排序都能走索引。

### 批处理任务的汇合

每个字段的任务执行完，都会 `num_processed++` 并 `cv_process.notify_one()`。主线程在 enqueue 完所有字段后，`cv_process.wait(lock, []{return num_processed == num_queued;})` 等齐所有字段任务。这里的 `num_queued` 只统计本批出现过的字段——没出现的字段根本不会 enqueue，省掉空转。任务内部若抛异常，会捕获并把整批记录标记为 500 失败，避免一个字段的异常让线程池死锁（因为 notify 在 catch 之后仍会执行）。这段汇合逻辑保证了「所有字段都写完」才进入下一步，是批处理写入的同步屏障。

### 从写入结果反查索引

写完后的索引可以通过 `_get_search_index()`、`_get_numerical_index()`、`_get_infix_index()` 等访问器查看——测试里大量用 `_get_search_index().at("title")->size` 来断言词项数。这些访问器返回的是 `const&`，不提供写能力，主要用于验证与调试。理解这点有助于把「写入路径」与「验证手段」分开：写发生在 `index_field_in_memory`，读验证通过 `_get_*` 访问器。源码里的 `test/collection_all_fields_test.cpp`、`test/collection_schema_change_test.cpp` 都是这样断言 schema 变更前后索引内容的。

<figure class="wiki-viz" data-viz="typesense-seq-id-shared-key" data-kind="graph-relate" data-title="seq_id 作为 ART 叶子、num_tree、geo 与 store 的共同键"></figure>

## 一次操作里数据怎么变

把视角从「代码怎么分派」切到「一条文档沿管线走完留下什么」，能更直观地看清散落与串联的完整过程。下面用一条文档逐步展开。

### 场景设定

文档是 `{"id": "42", "title": "wireless headphones", "price": 19.9, "location": [37.77, -122.42], "tags": ["sale","new"]}`。它先经过校验与预处理（见 f14），`record.doc` 里的值已全部合规，`field_index` 里算好了 token 偏移与 facet hash，接着才进入 `index_field_in_memory` 的分派。假设 `seq_id` 分配为 7，`title` 与 `tags` 可检索，`price` 声明了 `sort`，`tags` 声明了 `facet`。

### id：注册有效集合

`id` 字段最先处理：`seq_ids->upsert(seq_id)` 把新分配的整数 seq_id（7）注册进有效集合。这一步不产生任何词项或数值条目——`id` 从不参与全文检索。若是 update 操作，这里会直接跳过，因为 seq_id 已经存在。

### title：字符串进 ART

`title` 是字符串字段，`is_string()` 为真，走 ART 路径。预处理阶段已经把 `"wireless headphones"` 切成 token `wireless`（偏移 1）与 `headphones`（偏移 2），攒成 `token_to_doc_offsets`。写入阶段从 `search_index.at("title")` 取到 ART 树，调 `art_inserts` 把两个 key 各插入一条 `art_document(seq_id=7, points, offsets)`。此后搜 `wireless` 就能从 ART 叶子取回 seq_id=7。

### price：浮点进 num_tree 与 sort_index

`price` 是浮点字段，走数值路径。`iterate_and_index_numerical_field` 遍历到这条记录，调 lambda：`float_to_in64_t(19.9)` 编成保序 int64，`num_tree->insert(encoded, 7)`。因为 `price` 声明了 `sort` 且 `is_num_sortable()` 为真，同一条记录还会在树写入后被 `sort_index.at("price")->emplace(7, encoded)` 再写一份。于是价格既能被范围过滤，也能参与排序。

### location：地理点进 S2 term 倒排

`location` 是 geopoint 字段，走 geo 路径：`S2RegionTermIndexer` 把 `(37.77, -122.42)` 展开成若干 term，每个 term 的倒排列表里 push 7。若是 `geopoint[]` 数组，还会用 `GeoPoint::pack_lat_lng` 把每个点压成 int64，连同数组长度写进 `geo_array_index[field][7]`——这份打包数组供后续按值还原坐标用。

### tags：字符串数组 + facet 的多路写入

`tags` 是字符串数组字段且声明了 facet：ART 路径写词项 `sale`、`new`，同时预处理阶段算出的 facet 哈希写进 `facet_index_v3["tags"][7 % 4]`。这就是「一处写入、多处可见」的典型：全文搜 `sale`、facet 统计标签分布，都从这条文档派生的数据结构里读。

### 一张文档留下五份痕迹

回看全程：seq_id=7 出现在 `seq_ids`、`search_index`（title 与 tags 的 ART 树）、`numerical_index`（price）、`geopoint_index`（location）、`facet_index_v3`（tags）、`sort_index`（price）六处。它们全部以 seq_id=7 关联。这既说明了查询为何能覆盖多种形态，也预告了后续删除必须逐处撤除——任何一处漏删都会留下幽灵结果。

<figure class="wiki-viz" data-viz="typesense-numerical-index-steps" data-kind="step-machine" data-title="iterate_and_index_numerical_field 的数值索引过程：int 与 float 分别编码进 num_tree"></figure>

## 关键取舍

**字段级并行换来了吞吐，代价是每字段都要横扫整批。** 按字段分派让不同字段的子索引写入互不争用，但每个字段任务都要遍历完整的 `iter_batch`，批越大、字段越多，重复扫描的成本越高。这是用 CPU 换锁_free 的典型取舍。

**一处写入多处可见换来了查询灵活，代价是删除必须级联。** 一个 facet 数值字段同时进 ART、num_tree、facet_index_v3、sort_index，任何查询路径都能高效命中；但删除文档时必须逐个子索引撤除，漏掉一处就留下幽灵结果。这个代价直接催生了 f16 要讲的 `remove_field` 逐索引清理逻辑。

**攒批插入 ART 换来了树结构稳定，代价是额外的聚合内存。** `token_to_doc_offsets` 先把整批文档的 token 聚合起来再一次性 `art_inserts`，避免逐条插入造成 posting list 反复分裂；但代价是写入期要为每个 token 维护一个 `art_document` 向量，批越大内存占用越高。

**seq_id 作为统一键换来了级联删除的可能，代价是用户 ID 必须间接映射。** 用户看到的 `id` 是字符串，所有内部索引用整数 seq_id；查询时要先通过 RocksDB 的 `get_doc_id_key` 把字符串映射成 seq_id。多一层映射，但换来了所有子索引用同一个整数定位文档的一致性。

## 边界与常见误解

1. **误解：「字符串字段只进 ART。」** 若字段同时声明了 `sort` 且是字符串排序字段，还会进 `str_sort_index`（adi_tree）；若声明了 `facet`，还会进 `facet_index_v3`。一个字段可以叠加多份索引。

2. **误解：「数值 facet 字段不写 ART。」** `non_string_facet_field = (afield.facet && !afield.is_geopoint())` 为真时，数值 facet 字段也走字符串路径写进 `search_index` 的 `_fstr_` 变体，供 facet 过滤定位候选。地理点是唯一例外。

3. **误解：「index: false 的字段完全不存在。」** 它只是不进任何内存子索引，文档本身仍完整存在 RocksDB 里，`get` 时能取回该字段，但不能搜索、过滤或排序它。

4. **误解：「update 会重新分配 seq_id。」** update 复用原有 seq_id，`id` 字段处理时明确跳过 update 记录的 `seq_ids->upsert`——注释写着「for updates, the seq_id will already exist」。

5. **误解：「浮点直接存进 num_tree 的浮点比较树。」** `num_tree` 是有序整数树，浮点先用 `float_to_in64_t` 编成保序的 int64 再插入，范围查询才能走同一套整数比较逻辑。

6. **误解：「一条文档只写一份索引。」** 同一字段可叠加多份：`price` 同时进 `numerical_index` 与 `sort_index`，字符串 facet 字段同时进 `search_index`、`facet_index_v3`、甚至 `_fstr_` 变体。删除必须逐份撤除。

7. **误解：「字段任务抛异常会让整批写入停摆。」** `iterate_and_index_numerical_field` 用 try/catch 包住每条记录的回调，单条失败只调 `record.index_failure(400, ...)` 标记该记录，不中断批次；字段任务自身的异常也会捕获后把整批标记 500 并照常 notify，避免线程池死锁。

## 源码落点

写入入口在 `src/index.cpp` 的 `batch_memory_index`（两轮并行与汇合）和 `Index::index_field_in_memory`（字段类型分派，字符串/facet/数值/geo/sort 各路径）。数值遍历骨架 `iterate_and_index_numerical_field` 是 `include/index.h` 里的模板函数，各类型的 lambda 在 `index_field_in_memory` 里传入。子索引容器声明在 `include/index.h`（`search_index`、`numerical_index`、`geopoint_index`、`geo_array_index`、`sort_index`、`str_sort_index`、`facet_index_v3`、`infix_index`、`seq_ids`），验证访问器 `_get_search_index` 等在 `src/index.cpp`。相关断言见 `test/collection_all_fields_test.cpp`、`test/collection_schema_change_test.cpp`。

## 参考

- [Typesense 官方文档：索引字段与 facet/sort 配置](https://typesense.org/docs/guide/schema-design.html)
- [Typesense GitHub 源码：index.cpp 字段分派实现](https://github.com/typesense/typesense/blob/master/src/index.cpp)
- [Typesense 官方文档：地理点过滤](https://typesense.org/docs/guide/geo-search.html)

## 与主核 / AI 的关系

字段分派是「一份文档、多种索引」这一设计的核心：全文检索、数值过滤、地理圈选、facet 统计共用同一份写入管线，靠字段类型把值导向不同子索引。对 AI 检索场景，这意味着一个集合里可以同时存文本正文（进 ART 供关键词召回）与数值型向量维度（进 num_tree 供范围过滤），二者用同一个 seq_id 关联、在同一次写入里完成。理解字段分派，才能解释为什么 schema 中一个字段的类型声明会同时决定它的查询能力与存储成本。
