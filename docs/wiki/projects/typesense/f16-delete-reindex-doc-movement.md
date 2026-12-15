---
project: typesense
feature: delete-reindex-doc-movement
title: 删除与重建的文档搬移：remove 逐索引撤销、seq_id 映射清理与 alter 重建
page_type: feature
schema_version: 2
refs:
  - path: src/index.cpp
    symbols: [remove, remove_field, scrub_reindex_doc, get_doc_changes, validate_and_preprocess]
  - path: src/collection.cpp
    symbols: [remove, remove_document, remove_if_found, batch_alter_data, alter, get_doc_id_key, get_seq_id_key]
  - path: src/core_api_utils.cpp
    symbols: [stateful_remove_docs]
  - path: include/index.h
    symbols: [seq_ids, geo_array_index, index_record]
  - path: include/collection.h
    symbols: [SEQ_ID_PREFIX, DOC_ID_PREFIX]
---

# 删除与重建的文档搬移：remove 逐索引撤销、seq_id 映射清理与 alter 重建

## 先讲个场景

一位运维在控制台删掉一篇文档，随后搜索同一个关键词，却发现结果里还留着它的影子——标题搜不到了，但按价格范围过滤时它还在。这种「幽灵结果」正是删除没做干净的典型症状：Typesense 把一条文档分散写进了 ART、num_tree、geo、facet、sort 多份索引（见 f15），删除时必须逐份撤除，漏掉任何一处都会留下可被某类查询命中的残骸。真正可靠的删除路径是 `Index::remove`：它遍历文档的所有字段，对每个字段调 `remove_field`，按字段类型从对应子索引里删掉 seq_id 的条目，最后擦掉 `seq_ids` 里的有效 ID。

另一类场景是修改 schema：把某个字段删掉，或改它的类型。这时候引擎不能简单地原地改索引，而是扫描磁盘上的全部文档，对每篇做「先从旧索引里删、再按新 schema 重建」的搬移。`batch_alter_data` 负责这件事，先把待删字段的旧条目撤掉，再用新 schema 重新索引。这一页把「删文档」与「重建搬移」两条线放在一起讲，核心问题只有一个：一份文档写进了多处，删除与重建怎么保证处处干净、不留幽灵。

## 一句话职责

在删除文档或变更 schema 时，按 seq_id 把该文档在所有子索引里的痕迹逐个撤除，并同步清理 seq_id↔doc_id 映射，重建时再按新 schema 把文档重新写回各索引。

## 机制是什么

### 删除的两条入口

删除一条文档有两条入口，最终都汇到同一处。`Collection::remove(id)` 接收用户可见的字符串 id，先查 RocksDB 的 `get_doc_id_key(id)` 拿到 seq_id，再 `get_seq_id_key(seq_id)` 取出完整文档，交给 `remove_document`。后者调用 `index->remove(seq_id, document, {}, false)` 撤除内存索引，再删掉 store 里的两个键。`Collection::remove_if_found(seq_id)` 则是按整数 seq_id 删除的入口，批量删除路径 `stateful_remove_docs` 就是循环调它。两条入口的区别在于起点是字符串 id 还是整数 seq_id，但都走到 `remove_document` → `index->remove`。

### remove 的核心是逐字段撤销

`Index::remove(seq_id, document, del_fields, is_update)` 先拿互斥锁，然后决定删哪些字段：若 `del_fields` 非空，只删这些字段（用于 schema 变更后撤除特定字段）；否则遍历 `document` 的所有键，逐字段删。每个字段调 `remove_field(seq_id, document, field_name)`。遍历结束后，若不是 update（`!is_update`），再从 `seq_ids` 里 `erase(seq_id)`。这个「逐字段 + 最后清集合」的结构，是删除能覆盖所有子索引的关键——它复刻了写入时「一个字段散落多处」的对称性。

### remove_field 按字段类型撤除

`remove_field` 是撤销的实际执行者，它按 `search_field.type` 分派：字符串/字符串数组字段先重新分词得到 token，对每个 token 在 ART 里 `art_search` 找到叶子，`posting_t::erase(leaf->values, seq_id)` 删掉该文档的 posting 条目，若 posting 空了再 `art_delete` 删叶子并销毁列表；若字段有 `infix`，再从 `infix_index` 的对应分片里 erase token。整数、浮点、布尔字段在各自的 `num_tree` 里 `remove(value, seq_id)`。地理点字段对每个 S2 term 从 `geo_index` 的向量里移除 seq_id，若向量空了删 term；地理点数组还额外从 `geo_array_index` 里擦除 seq_id 对应的打包数组。最后撤除 facet 分片、数值 sort 与字符串 sort 里的条目。这套分派与 f15 的写入分派一一对应，是「写在哪就从哪删」的严格镜像。

### 删除必须覆盖所有子索引

理解幽灵结果的成因，就要理解「写入多处」与「删除多处」必须严格对称。一笔文档写入时可能同时出现在 `search_index`（词项）、`numerical_index`（数值）、`geopoint_index`（地理）、`geo_array_index`（打包坐标）、`facet_index_v3`（分面）、`sort_index`/`str_sort_index`（排序）、`infix_index`（中缀）、`seq_ids`（有效集合）八处。`remove_field` 要逐一把 seq_id 从这些结构里摘掉。任何一个结构漏删，对应的查询路径仍能命中这篇本该消失的文档——这正是本节开头幽灵结果的来源。源码里 `remove_field` 的分支顺序（字符串→整数→浮点→布尔→地理→facet→sort）几乎就是写入分支的倒序回放。

<figure class="wiki-viz" data-viz="typesense-remove-cascade-steps" data-kind="step-machine" data-title="remove 从 ART、num_tree、geo、facet、sort 到 store 的逐步撤销"></figure>

## 数据结构长什么样

### index_record 的四份文档形态

update 与重建场景里，`index_record` 同时持有四份文档状态：`doc`（本次请求带来的局部文档）、`old_doc`（磁盘上的完整旧文档）、`new_doc`（要写回磁盘的完整新文档）、`del_doc`（需要从索引里撤除的字段集合）。删除不是简单地「整条抹掉」——对 update 而言，是把 `del_doc` 里的旧字段从各索引撤除，再把 `new_doc` 的新字段写进去。四份文档的存在，让「先删旧值、再建新值」的搬移可以在一个记录里完成。`get_doc_changes` 负责构造 `new_doc` 与 `del_doc`，它把 old_doc 的字段与 update_doc 的字段做差集：出现在 old 但不在 update（UPSERT 场景）或值被改动的字段进 `del_doc`，其余进 `new_doc`。

### seq_id ↔ doc_id 的双向映射

RocksDB 里存着两条映射：`get_doc_id_key(doc_id)` → seq_id 字符串，以及 `get_seq_id_key(seq_id)` → 完整 JSON 文档。`Collection::remove` 先查前者拿到 seq_id，再通过后者取文档。删除时两条键都要删（`remove_from_store` 为真时）：`store->remove(get_doc_id_key(id))` 与 `store->remove(get_seq_id_key(seq_id))`。这个双向映射是「用户 id 字符串」与「内部整数 seq_id」之间的桥，也是删除必须清理的持久化状态——只清内存索引不清 store，重启后文档会从磁盘重放回来，等于没删。

### geo_array_index 的打包坐标数组

`geo_array_index` 是以字段名为键、以 `seq_id -> int64_t*` 为值的映射。写入 `GEOPOINT_ARRAY` 时，代码 `new int64_t[latlongs.size() + 1]`，第 0 个槽位存数组长度，后面每个槽位是用 `GeoPoint::pack_lat_lng` 压成的 int64。删除 geopoint 数组字段时，`remove_field` 要做两步：先从 `geo_index` 的每个 term 向量里移除 seq_id，再从 `geo_array_index` 里 `delete[]` 该 seq_id 的打包数组并 erase 映射项。这个「先搬 term 倒排、再搬数组本体」的两步清理，是数组类型地理点比其他类型复杂的地方。

### scrub_reindex_doc 的三份输入

`scrub_reindex_doc(search_schema, update_doc, del_doc, old_doc)` 处理 update 场景下的「剪枝」：它遍历 `del_doc`（包含 old_doc 与 update_doc 都有的字段），对每个字段比较 update_doc 与 old_doc 的值——若 update 里该字段是 null，就从 update_doc 抹掉；若值相等，就把这个字段名同时加进 `unchanged_keys`，循环结束后从 `del_doc` 与 `update_doc` 里都删掉。这一步的意义是：值没变的字段不需要「先删后建」，把它从待删与待建列表里剪掉，可以减少不必要的索引操作。源码注释写得很清楚——`del_doc` 里虽有新旧都有的字段，但「只删那些真正不同的」。

### ART 叶子与 posting 的撤销结构

理解字符串字段的撤销，需要看清 ART 叶子的结构。每个叶子（key 是一个 token）挂一份 `posting_t`，里面是若干文档的条目，每条带 seq_id、points 与 token 偏移数组。删除时不是删整片叶子，而是先 `art_search` 定位到 key 对应的叶子，再用 `posting_t::erase(leaf->values, seq_id)` 摘掉这一篇文档的条目；只有当该 posting 里的文档数降为 0，才 `art_delete` 掉整个 key 并 `posting_t::destroy_list` 释放内存。这种「先摘条目、空了才删叶子」的两级结构，让多篇文档共享同一 token 时互不影响——删一篇不会破坏其他篇的命中。

### del_fields 与全字段遍历的选择

`Index::remove` 面对两种删除范围：整篇删除时 `del_fields` 为空，遍历 `document` 的所有键逐字段撤；schema 变更撤字段时 `del_fields` 非空，只遍历待删字段。后一种情况还有一道保护——每个待删字段都要 `document.contains(the_field.name)` 为真才撤，因为 optional 字段可能在某些文档里缺席，直接访问会得到空值。这个选择让同一个 `remove` 原语既能服务「删整篇文档」，也能服务「只从所有文档里撤某个字段」，是 alter 重建能复用删除逻辑的基础。

<figure class="wiki-viz" data-viz="typesense-remove-if-found-mapping" data-kind="state-diff" data-title="remove_if_found 前后 seq_id↔doc_id 映射与有效集合的清理"></figure>

## 怎么实现的

### Collection::remove 的查键与取文档

`Collection::remove(id, remove_from_store)` 的第一步是查 `get_doc_id_key(id)`：若返回 NOT_FOUND 就报 404，若为 ERROR 报 500。拿到 seq_id 字符串后转成 `uint32_t`，再用 `get_seq_id_key(seq_id)` 取完整文档；若 seq_id 键存在但文档缺失，打一条 ERROR 日志并报 404。文档解析成功后交给 `remove_document(document, seq_id, remove_from_store)`。这段逻辑体现了一个不变式：删除必须先能从 store 还原出完整文档，因为 `index->remove` 需要文档的每个字段值才能从各子索引里精确撤除——光有 seq_id 不足以知道要从 num_tree 删哪个数值。

### remove_document 的索引与 store 双清

`remove_document` 先拿互斥锁，调 `index->remove(seq_id, document, {}, false)` 撤除全部索引字段，并 `num_documents -= 1`；锁外再根据 `remove_from_store` 决定是否删 store 的两个键。这里 `{}, false` 表示「删所有字段、非 update」——update 场景不会走这条路径，而是走 `validate_and_preprocess` 里的 `index->remove(seq_id, del_doc, {}, is_update)`。注意索引清理在锁内、store 清理在锁外，这种分层让内存索引的可见性变化与磁盘持久化解耦。

### remove_if_found 的批量删除路径

`Collection::remove_if_found(seq_id, remove_from_store)` 按整数 seq_id 查 `get_seq_id_key`，找不到就返回 false（不是错误），找到就解析文档并调 `remove_document`。批量删除（`stateful_remove_docs`）循环遍历 `deletion_state->index_ids` 里的每个 seq_id，逐个调 `remove_if_found(id, true)`，成功删除就 `num_removed++`。这个函数返回 bool 而非 Option 错误，让批量循环能区分「这条本来就不存在」（false，正常）与「存储出错」（Option 不 ok，中止）。这是删除路径对「幂等性」的支持：重复删同一个 seq_id 不会报错。

### remove 的字段遍历与 seq_ids 清理

`Index::remove` 拿锁后，若 `del_fields` 非空就只遍历这些字段（每个字段还要 `document.contains(the_field.name)` 才删，避免 optional 字段缺席时访问空值）；否则遍历 `document` 的所有键。逐字段调 `remove_field` 后，若 `!is_update` 就 `seq_ids->erase(seq_id)`。这个 `is_update` 判断很关键：update 复用同一个 seq_id，不能把它从有效集合里擦掉，否则这篇文档会从所有查询里消失——即使新值已经写进索引。删除文档才擦 seq_id，update 只撤旧字段、保留 ID。

### remove_field 的字符串路径

字符串字段的撤销先 `tokenize_string_field` 重新分词得到 token 列表——注意这里用的是 document 里的当前值，也就是写入时的同一份值，这样分词结果才能对上当初写进 ART 的 key。对每个 token，`art_search(search_index.at(field_name), key, key_len)` 找叶子，找到就 `posting_t::erase(leaf->values, seq_id)`；若 posting 空了就 `art_delete` 并 `posting_t::destroy_list`。`infix` 字段还要 `infix_index.at(name)[hash%4]->erase(token)`。这条路径精确镜像了 f15 里 ART 写入时「攒 token 批量插入」的逆过程——删除无法批量，只能逐 token 定位。

### remove_field 的数值与地理路径

整数、int64、浮点、布尔字段各有分支：把 document 里的值取出来（数组字段取全部元素），转成与写入时相同的编码（浮点走 `float_to_in64_t`、布尔转 0/1），再 `num_tree->remove(encoded, seq_id)`。编码必须一致，否则删不掉——这再次体现「写入与删除对称」。地理点字段对每个点算 S2 term，从 `geo_index[term]` 向量里 `std::remove` + `erase` 掉 seq_id，向量空了就删 term。地理点数组字段额外处理 `geo_array_index`：`delete[] geo_array_it->second` 释放打包数组，再从映射里 erase。这条路径的复杂度集中在「数组要逐元素删 term、再单独释放数组本体」。

### facet 与 sort 的撤除

`remove_field` 末尾撤除 facet 与 sort：facet 用 `seq_id % ARRAY_FACET_DIM` 定位分片，从 `facet_index_v3[field][shard]` 里 erase seq_id；数值 sort 用 `sort_index[field]->erase(seq_id)`；字符串 sort 用 `str_sort_index[field]->remove(seq_id)`。这三步保证「facet 统计、数值排序、字符串排序」三条查询路径都不会再看到这篇文档。漏掉 facet 撤除会导致 facet 计数偏大，漏掉 sort 撤除会让已删文档在排序结果里占位。

### batch_alter_data 的重建搬移

schema 变更（alter）走 `Collection::batch_alter_data`：它用 `store->scan(seq_id_prefix)` 扫描磁盘上该集合的所有文档，每 1000 篇一批构造 `index_record`（操作类型 CREATE、dirty_values REJECT）。每批先处理删除：若 `del_fields` 非空，逐条 `index->remove(seq_id, rec.doc, del_fields, true)` 撤除待删字段的旧索引（传 `is_update=true` 保留 seq_id）；再 `Index::batch_memory_index` 用新 schema 重新索引整批。注意源码注释「put delete first because a field could be deleted and added in the same change set」——先删后建的顺序保证同一变更集里「删字段 A、加字段 B」不会互相干扰。扫描完再 `refresh_schemas({}, del_fields)` 从 schema 里移除字段定义，持久化元数据。

### scrub_reindex_doc 在 validate 阶段的剪枝

`validate_and_preprocess` 对 update 记录先调 `get_doc_changes` 构造 new_doc/del_doc，再调 `scrub_reindex_doc` 剪掉值未变的字段。剪枝后，`batch_memory_index` 在写索引前对 update 记录调 `index->remove(seq_id, index_rec.del_doc, {}, is_update)`——只撤 del_doc 里真正被改动或删除的字段，然后才写新值。这条「先按 del_doc 撤、再按 doc 建」的顺序，让 update 的索引内容与新文档保持一致。它和整篇删除共用同一个 `Index::remove`，只是传的 `is_update=true` 且 del_doc 只包含受影响字段。

### 从请求到删除的完整调用链

把链串起来：客户端 `DELETE /collections/x/documents/<id>` 到 `core_api.cpp`，调 `Collection::remove(id)`；按字符串 id 查 seq_id、取文档；`remove_document` 调 `Index::remove`；后者逐字段 `remove_field` 撤除所有子索引，最后擦 `seq_ids`；回到 `remove_document` 再删 store 两个键。批量删除则走 `stateful_remove_docs` 循环调 `remove_if_found`。schema 变更走 `alter` → `batch_alter_data` → 逐批 `remove`(撤旧字段) + `batch_memory_index`(重建)。三条路径共享 `Index::remove` 作为撤销原语。

<figure class="wiki-viz" data-viz="typesense-alter-reindex-branch" data-kind="flow-chart" data-title="scrub_reindex_doc 与 batch_alter_data 的 alter 重建分支"></figure>

## 一次操作里数据怎么变

把视角从「撤销代码怎么分派」切到「一次删除请求实际改了哪些状态」，能更直观地看清索引与 store 的双清过程。下面用一条文档逐步展开。

### 场景设定

文档 `{"id": "42", "title": "wireless headphones", "price": 19.9, "location": [37.77, -122.42], "tags": ["sale","new"]}` 以 seq_id=7 入库，现在执行 `DELETE ...?id=42`。此刻它的痕迹散落在 seq_ids、search_index（title 与 tags 的 ART 树）、numerical_index（price）、geopoint_index（location）、facet_index_v3（tags）、sort_index（price）六处，外加 store 的两条映射键。

### 第一步：按字符串 id 查回 seq_id 与文档

`Collection::remove("42")` 查 RocksDB 的 `get_doc_id_key("42")` 得到 seq_id=7，再用 `get_seq_id_key(7)` 取回完整 JSON 文档。取文档这一步不可省——后面 `remove_field` 需要知道每个字段的具体值才能定位索引条目：没有 `19.9` 这个值，就无法算出 num_tree 里该删哪个编码。

### 第二步：逐字段撤除内存索引

`remove_document` 拿锁调 `Index::remove(7, doc, {}, false)`。`remove_field` 逐字段撤销：`title` 重新分词得到 `wireless`、`headphones`，从 `search_index["title"]` 的 ART 叶子里各删掉 seq_id=7 的 posting 条目，posting 空的叶子连 key 一起删除；`price` 用 `float_to_in64_t(19.9)` 编成同样的 int64，从 `numerical_index["price"]` 的 num_tree 里 `remove(encoded, 7)`；`location` 对每个 S2 term 从 `geo_index` 向量里移除 7；`tags` 既撤 ART 词项又撤 `facet_index_v3` 分面哈希。价格若声明了 sort，还从 `sort_index["price"]` 里 erase 7。每一步都复刻写入时的编码，保证「写在哪就从哪删」。

### 第三步：擦除有效集合中的 seq_id

遍历完字段后，`!is_update` 成立，`seq_ids->erase(7)` 把 7 从有效集合里移除。这一步保证通配符搜索不再把这篇文档算进候选——即使某处索引条目意外残留，通配符扫描也取不到这个 seq_id。对 update 而言这一步会被跳过，因为 update 复用同一个 seq_id。

### 第四步：清理 store 的双向映射

回到 `remove_document`，`remove_from_store` 为真：`store->remove(get_doc_id_key("42"))` 删除字符串 id 到 seq_id 的映射，`store->remove(get_seq_id_key(7))` 删除文档本体。`num_documents -= 1`。此刻这篇文档在内存索引与磁盘 store 里都不复存在，任何查询路径都不会再命中它。

### 若 store 未清：在途删除的正常中间态

若第四步漏做（比如 `remove_from_store=false` 的副本重建场景），重启后文档会从磁盘重放——这是在途删除的正常中间态，不是 bug。副本上先撤内存索引、稍后再按 raft 日志清 store，最终一致。这也说明为什么「清 store」必须与「撤索引」成对出现：只做其一都会留下可被某类查询看到的不一致。

## 关键取舍

**逐字段撤销换来了精确，代价是不能批量删 posting。** 写入能攒 `token_to_doc_offsets` 批量 `art_inserts`，删除却只能逐 token `art_search` + `posting_t::erase`。这是精确删除的必然代价：要定位「这篇文档的这条 posting」，只能按 key 逐个找。

**四份文档形态换来了 update 的原子性，代价是构造 del_doc/new_doc 的额外拷贝。** `get_doc_changes` 把 old_doc 与 update_doc 做差集生成两份新 JSON，`scrub_reindex_doc` 再剪枝。这让 update 能「只撤改动字段」，但每次 update 都要在内存里复制并比较整篇文档。

**先删后建的重建顺序换来了 schema 变更的正确性，代价是全量扫描磁盘。** `batch_alter_data` 扫描所有文档、每 1000 篇一批先撤旧字段再重建，保证了「删加同集」不互相干扰，但一次 alter 要读完整集合并重新索引所有文档，大集合的 alter 是重操作。

**seq_ids 的 erase 换来了统一的有效性判断，代价是 update 必须小心保留。** update 复用 seq_id，若误调 erase 会让文档从所有查询消失。源码用 `is_update` 参数显式区分，把这个风险收窄到一个布尔量上。

## 边界与常见误解

1. **误解：「删除只要把文档从 store 里删掉就行。」** 内存索引是独立的，删 store 不影响 ART/num_tree 等结构，搜索照样命中。必须先 `Index::remove` 逐字段撤除所有子索引，再删 store。

2. **误解：「update 会把 seq_id 从有效集合里删掉再重建。」** `Index::remove` 只在 `!is_update` 时 `seq_ids->erase`。update 传 `is_update=true`，seq_id 保留，否则文档会从所有查询里消失。

3. **误解：「值没变的字段也会被先删后建。」** `scrub_reindex_doc` 会把 update 与 old 值相等的字段同时从 del_doc 与 update_doc 里剪掉，避免不必要的索引操作。

4. **误解：「只删字符串字段的 ART 词项就够，facet 会自动跟着消失。」** facet 在独立的 `facet_index_v3` 里，`remove_field` 必须按 `seq_id % ARRAY_FACET_DIM` 定位分片并 erase，否则 facet 计数会偏大。

5. **误解：「geopoint[] 字段删掉 term 倒排就干净了。」** 还有 `geo_array_index` 里以 seq_id 为键的打包坐标数组，必须 `delete[]` 并 erase 映射，否则内存泄漏且残留可被按值还原。

6. **误解：「批量删不存在的文档会报错中止。」** `remove_if_found` 找不到就返回 false（正常），`stateful_remove_docs` 只在存储真出错时才中止，支持对同一 seq_id 重复删除。

7. **误解：「schema alter 是原地改字段定义。」** 删除或改字段类型会触发 `batch_alter_data` 全量扫描磁盘、逐批先撤旧索引再按新 schema 重建，最后才 `refresh_schemas` 移除字段定义——是重操作，不是改一行元数据。

8. **误解：「撤字符串 token 时整片 ART 叶子被删。」** 只有 posting 里该文档是最后一个条目时（`posting_t::num_ids == 0`）才 `art_delete` 删 key；多篇文档共享 token 时只摘掉对应条目，其他文档不受影响。

## 源码落点

删除入口在 `src/collection.cpp` 的 `Collection::remove`、`remove_document`、`remove_if_found`（查键、取文档、双清 store）与 `src/core_api_utils.cpp` 的 `stateful_remove_docs`（批量循环）。撤销原语在 `src/index.cpp` 的 `Index::remove`（字段遍历与 seq_ids 清理）与 `remove_field`（按类型的字符串/数值/地理/facet/sort 撤除）。update 剪枝在同文件的 `get_doc_changes` 与 `scrub_reindex_doc`。重建搬移在 `src/collection.cpp` 的 `batch_alter_data`（扫描 + 先删后建 + refresh_schemas）与 `alter`。键布局在 `include/collection.h`（`SEQ_ID_PREFIX`、`DOC_ID_PREFIX`），容器声明在 `include/index.h`（`seq_ids`、`geo_array_index`、`index_record`）。

## 参考

- [Typesense 官方文档：删除文档](https://typesense.org/docs/api/collections/documents.html#delete-a-document)
- [Typesense 官方文档：修改 schema 与字段重建](https://typesense.org/docs/api/collections.html#alter-a-schema)
- [Typesense GitHub 源码：remove 与 remove_field](https://github.com/typesense/typesense/blob/master/src/index.cpp)

## 与主核 / AI 的关系

删除与重建是「一份文档写进多处」这一设计的另一半：写入把值散落到各子索引，删除必须按 seq_id 逐处回收。对 AI 检索场景，这意味着删掉一篇知识库文档时，它的正文词项、数值向量维度、地理标记与 facet 标签会被一次性撤除，不会在某一类查询里残留幽灵结果。理解 alter 的全量搬移，也能解释为什么给大集合加一个字段需要重建整个索引——这直接影响知识库 schema 演进的成本与节奏。
