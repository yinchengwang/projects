---
project: typesense
feature: collection-schema
title: 集合模式与动态字段
page_type: feature
schema_version: 1
refs:
  - path: include/field.h
    symbols: [field, fields_to_json_fields, json_fields_to_fields, is_dynamic, faceted_name, has_valid_type, json_field_to_field]
  - path: include/collection.h
    symbols: [Collection, COLLECTION_SEARCH_FIELDS_KEY, COLLECTION_SYMBOLS_TO_INDEX, COLLECTION_SEPARATORS, COLLECTION_META_PREFIX, SEQ_ID_PREFIX, DOC_ID_PREFIX, init_index, parse_dirty_values_option]
  - path: src/collection.cpp
    symbols: [init_index, persist_collection_meta, get_seq_id_key, get_doc_id_key, to_doc, get_meta_key, get_override_key]
  - path: include/collection_manager.h
    symbols: [CollectionManager, init_collection, get_collection, DEFAULT_NUM_MEMORY_SHARDS]
---
## 一句话职责

定义「一个集合能有哪些字段、每个字段能不能检索/分面/排序」这份模式，并把模式本身、文档与 id 映射三样东西一起持久化到 KV 里，让进程重启后能原样重建内存索引。

## 机制是什么

Typesense 的数据模型是「集合（collection）→ 文档（document，JSON 对象）」，集合的模式是一组 `field`。`field` 结构只有八个字段，但它们把「怎么索引」拆得很细：`name`、`type`（13 种之一：`auto`、`string`、`int32`、`int64`、`float`、`bool`、`geopoint` 及各自的数组形态）、`facet`、`optional`、`index`、`locale`、`sort`、`infix`。构造函数里有个巧妙的默认：`sort` 传 `-1` 时按 `is_num_sort_field()` 决定 —— 也就是**数值、布尔、地理点默认可排序，字符串与 auto 默认不可**，这与 `field.cpp` 里补默认值的逻辑一致。

**静态字段与动态字段是两类。** `search_schema` 是 `std::unordered_map<std::string, field>`，只放具名静态字段；`dynamic_fields` 放两类特殊字段：名字是 `.*` 的「兜底字段」，以及 `field::is_dynamic` 判定为真的字段（类型是 `string*`，或者名字里含 `.*` 的正则式）。`Collection::init_index` 在装配 `Index` 时按这条规则分流：`is_dynamic()` 的进 `dynamic_fields`、名字为 `.*` 的跳过、其余进 `search_schema`。所以「动态」不是一种类型，而是**一张二级匹配表**：文档里出现一个不在 `search_schema` 里的键，就去 `dynamic_fields` 里找名字能匹配上的定义。

**模式校验集中在 `fields_to_json_fields`。** 它遍历字段列表，跳过 `id`（保留字段），逐个序列化成 JSON 并做七类一致性检查：类型合法（`has_valid_type`）、默认排序字段必须可排序且不能是 `optional`、动态字段必须是 `optional`、非索引字段必须是 `optional`、`.*` 不可标记为非索引、非索引字段不可当 facet、非排序类型不可标 `sort`。检查完再查重名：同名静态字段最多一个、同名动态字段最多一个。

**反向序列化是 `json_fields_to_fields`。** 它把 API 传来的字段数组逐项交给 `json_field_to_field`，后者先拒绝名为 `id` 的字段（注释写明「不能再报错了，会破坏向后兼容，只警告并忽略」），再给缺失属性补默认值，最后统计 `auto` 类型字段数并设 `fallback_field_type` —— 全文只允许一个 `.*` 兜底字段。

**模式里还有两个「分类之外」的旋钮。** 一是 `symbols_to_index` 与 `token_separators`：它们是集合级的字符表，控制分词器把哪些符号当「词的一部分」、哪些当分隔符（见 e01 页）。二是 `fallback_field_type`：当文档里出现模式外字段时的兜底类型。这三者都持久化在集合元数据里，不是索引期的临时参数。

**文档 ID 有两套编号。** 用户看到的是字符串 `id`；内部用的是自增的 `seq_id`（`std::atomic<uint32_t> next_seq_id`）。`doc_id_to_seq_id` 靠 `get_doc_id_key(doc_id)` 去 KV 里查；`get_seq_id_key(seq_id)` 用 `StringUtils::serialize_uint32_t` 而不是 `std::to_string`，注释写明「要保住字节序」，这样按前缀扫描就能按 seq_id 升序迭代。两套编号的分工是：`seq_id` 是一切内部索引的键（倒排、分面、排序都存 seq_id），`id` 只在进出 API 时出现。

## 怎么实现的

**建集合的落点很小。** 元数据是一份 JSON，存在 `Collection::get_meta_key(name)`（`"$CM_" + 名字`）下；自增 ID 存在 `CollectionManager` 的 `NEXT_COLLECTION_ID_KEY`；每个集合的 `seq_id` 计数器存在 `get_next_seq_id_key(name)`（`"$CS_" + 名字`）。重启时 `CollectionManager::load` 按 `$CM_` 前缀扫描所有集合元数据，逐个 `init_collection`：把 JSON 里的 `fields` 数组还原成 `field` 对象（缺 `optional`/`index`/`locale`/`infix`/`sort` 的老记录就地补默认值），读出 `default_sorting_field`、`created_at`、`num_memory_shards`、`fallback_field_type`、`symbols_to_index`、`token_separators`，再构造 `Collection`。

**`Collection` 的构造函数把模式折成一个 `Index`。** `init_index` 先分流静态/动态字段，再 `new SynonymIndex(store)`，最后 `new Index(name + std::to_string(0), collection_id, store, synonym_index, thread_pool, search_schema, symbols_to_index, token_separators)`。**注意集合名后面拼了个 `"0"`** —— 这暗示多内存分片的命名约定：分片号会拼在集合名后面。但当前源码里 `DEFAULT_NUM_MEMORY_SHARDS = 4` 只是从元数据读出来写进日志，`Collection` 只建了一个 `Index`。

**文档进来先过 `to_doc`。** `Collection::to_doc` 把 JSON 字符串解析成对象，处理 id 的五种情形：body 与 URL 里的 id 不一致（400）、body 缺 id 但 URL 有（用 URL 的）、id 为空串（400）、完全没 id 且操作是 UPDATE（400）、完全没 id 的其他操作（分配新 seq_id 并把 id 设成它的十进制串）。有 id 时去 `get_doc_id_key` 查：命中且操作是 CREATE 就 409；命中且是 UPSERT/EMPLATE/UPDATE 就用旧 seq_id 并标记 `is_new = false`；未命中且是 UPDATE 就 404；未命中且是其他操作就分配新 seq_id 并标记 `is_new = true`。

**字段级的「脏数据」策略是可配的。** `parse_dirty_values_option` 把字符串解析成 `DIRTY_VALUES` 枚举（`REJECT` / `COERCE_OR_REJECT` / `DROP` / `COERCE_OR_DROP`），非法值或未提供时的默认很讲究：**若有 `fallback_field_type` 或 `dynamic_fields` 非空，默认 `COERCE_OR_REJECT`，否则默认 `REJECT`**。理由是「模式里允许兜底的集合，说明用户接受类型被转换；纯静态模式的集合，宁可直接拒绝」。

**模式变更是批量的。** `persist_collection_meta` 从 store 读回现有元数据、把新的 `fields` 数组、`default_sorting_field`、`fallback_field_type` 覆盖进去再写回 —— 它不新建键，是读-改-写。`batch_alter_data` 处理「加字段 / 加动态字段 / 删字段」：新增的进 `search_schema` 与 `fields`，动态的进 `dynamic_fields`，然后调 `index->refresh_schemas(new_fields, {})` 让 `Index` 为新字段分配空的倒排树与旁路索引，最后把已有文档重新索引一遍以填充新索引。删除走 `remove_field`，会同时清理 `search_index`、`numerical_index`、`facet_index_v3`、`sort_index`、`str_sort_index`、`geo_array_index` 六处。

**覆盖规则（overrides）也挂在同一份存储上。** `override_t` 有 `rule`（查询串 + 匹配模式 `MATCH_EXACT`/`MATCH_CONTAINS`）、`add_hits`（带位置）、`drop_hits`、`filter_by`、`remove_matched_tokens`、`filter_curated_hits`。它存在 `get_override_key(name, override_id)`（`"$CO_" + 集合名 + "_" + id`）下，`parse` 里逐字段校验并检测「动态查询」（rule 里含 `{...}` 占位符时置 `dynamic_query = true` 并 `trim_curly_spaces`）。这说明「运营干预」在 Typesense 里是模式的一部分而不是查询参数。

## 关键取舍

**源码事实：** `field` 的 `sort` 默认值靠构造函数参数 `-1` 哨兵决定，而 `json_field_to_field` 里另有一份「按类型补默认」的逻辑（int32/int64/float/bool/geopoint/geopoint[]) —— 两处规则必须保持一致，源码里没有任何注释把它们绑在一起。**源码事实：** `json_field_to_field` 对名为 `id` 的字段只 `LOG(WARNING)` 并忽略，注释明确写「不能再报错，会破坏向后兼容」。**源码事实：** 动态字段必须是 `optional`、非索引字段必须是 `optional`、`.*` 必须是 `optional` 且不可 facet —— 三条约束都在 `fields_to_json_fields` 里硬编码为错误。**源码事实：** `doc_id_to_seq_id` 只把 `NOT_FOUND` 映射成 404、把其他错误映射成 500，而 `to_doc` 又把「查 doc_id 键出错」映射成 500，两层错误码是手写对齐的。**源码事实：** `to_doc` 在「文档没 id 且操作是 UPDATE」时返回 400，但在「文档有 id 且查不到」时也返回 404 —— 同一个「id 不存在」在两条路径上给出不同状态码。

**架构推论：** 「静态字段表 + 动态字段表」这套二分让模式既能严格（具名字段有类型约束）又能宽松（正则/兜底字段接住任意键）。代价是**每个文档的每个键都要先查静态表、再查动态表**，而动态表是按名字逐条匹配的（`is_dynamic` 只判类型与名字形态，真正匹配发生在调用 `detect_new_fields` 时）—— 动态字段越多，写入越慢。

**架构推论：** 模式存在 KV 里、索引在内存里，两者的连接点是「重启时重放」。这意味着**模式变更不需要迁移索引文件**，但也意味着**没有「模式版本」这个概念**：老记录的字段缺项靠「读的时候补默认」处理（`init_collection` 里那四段 `count(...) == 0` 就是这个），而不是靠版本号分支。

**架构推论：** 把 `seq_id` 与 `id` 分开，让「用户改 id」变成「换一条 id 映射」而不是「搬整个索引」。这是很值的解耦：所有内存索引用 seq_id 做键，改文档 ID 只需删旧键插新键，不必碰任何倒排。代价是**两套编号必须在同一时刻保持一致**，而 `batch_index` 里「先更新内存索引、再写盘」的顺序意味着写盘失败时要回滚内存（源码里正是 `remove_document` + 重新 `index_in_memory`）。

**而有一处主核明显更强：catalog 的类型系统与 DDL 事务性。** 主核 `engine/db/` 的 `catalog/` 把表、列、类型、索引登记成可事务化的元数据，DDL 与数据变更在同一套 WAL 里，且类型有明确的编码与比较语义；这里的「模式」只是一份 JSON 加一张字段表，变更靠「读-改-写元数据 + 逐文档重建索引」，没有原子性也没有回滚点。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/field.h` | `field` | 八字段模式定义；`sort` 默认值按类型推断 |
| `include/field.h` | `has_valid_type` | 13 种类型白名单校验 |
| `include/field.h` | `is_dynamic` | 判定 `string*` / `auto` / 含 `.*` 的正则式字段 |
| `include/field.h` | `faceted_name` | 非字符串 facet 字段加 `_fstr_` 前缀另建一份倒排 |
| `include/field.h` | `fields_to_json_fields` | 序列化 + 七类一致性检查 + 重名检查 |
| `include/field.h` | `json_fields_to_fields` | 反序列化入口，限制只能有一个 `.*` |
| `include/field.h` | `json_field_to_field` | 单字段解析：拒 `id`、补默认、设 `fallback_field_type` |
| `include/collection.h` | `Collection` | 集合主体：模式、覆盖规则、默认排序字段、Index 指针 |
| `include/collection.h` | `COLLECTION_META_PREFIX` / `SEQ_ID_PREFIX` / `DOC_ID_PREFIX` | 三类 KV 键前缀 `$CM` / `$SI` / `$DI` |
| `include/collection.h` | `COLLECTION_SEARCH_FIELDS_KEY` | 元数据 JSON 里存字段数组的键名 `fields` |
| `include/collection.h` | `COLLECTION_SYMBOLS_TO_INDEX` / `COLLECTION_SEPARATORS` | 集级分词字符表 |
| `include/collection.h` | `init_index` | 静态/动态字段分流并构造 `Index` |
| `include/collection.h` | `parse_dirty_values_option` | 脏数据策略解析，默认值取决于是否有兜底类型 |
| `src/collection.cpp` | `init_index` | 建 `SynonymIndex` 与唯一一个 `Index`（名字后缀 `0`） |
| `src/collection.cpp` | `persist_collection_meta` | 读-改-写元数据，覆盖字段数组与兜底类型 |
| `src/collection.cpp` | `to_doc` | id 五种情形的判定与 seq_id 分配 |
| `src/collection.cpp` | `get_seq_id_key` / `get_doc_id_key` | 内部编号键（保字节序）/ 用户 id 映射键 |
| `src/collection.cpp` | `get_meta_key` / `get_override_key` | 集合元数据键 / 覆盖规则键 |
| `include/collection_manager.h` | `CollectionManager` | 集合单例管理者，持有 store 与线程池 |
| `include/collection_manager.h` | `init_collection` | 从元数据 JSON 重建 `Collection` |
| `include/collection_manager.h` | `DEFAULT_NUM_MEMORY_SHARDS` | 默认内存分片数 4 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)
- [Typesense 集合模式文档](https://typesense.org/docs/latest/api/collections.html)
- [Typesense 文档写入与脏数据策略](https://typesense.org/docs/latest/api/documents.html)
- [nlohmann/json](https://github.com/nlohmann/json)
- [Typesense 设计说明](https://github.com/typesense/typesense/blob/master/DESIGN.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的 schema 活在 catalog 里、是数据库对象的一部分；Typesense 的 schema 是一份 JSON 加一张内存字段表。前者强在事务与类型系统，后者强在「模式变更无需迁移」。

**其一，两套编号的价值。** `seq_id` 内部、`id` 外部，改 ID 只改一条映射。对 agent 的启示：**记忆条目的「稳定内部号」与「可改外部名」必须分开**，否则任何一次改名都要重写索引。

**其二，兜底字段是一种必需。** `.*` 与 `fallback_field_type` 让「模式外的键」有明确归宿。对 agent 的启示：**schema 必须为「预期外的字段」预留一档**（丢弃 / 保留原文 / 按兜底类型索引），三选一必须显式配置，不能留给默认行为。

**其三，默认值分散在两处就是缺陷来源。** `field` 构造函数与 `json_field_to_field` 各有一份 `sort` 默认规则。对 agent 的启示：**默认值的判定逻辑必须有单一出处**，多份拷贝在演进时必然分叉，而分叉的表现是「同一条数据经不同入口进入后行为不同」。

**其四，读时补默认 vs 版本号演进。** `init_collection` 用 `count(...) == 0` 判断老记录缺哪个字段并补默认。对 agent 的启示：**这条路径在字段语义变化时会静默出错**（补的默认值可能已不是当年的语义），若数据要长期存活，显式版本号比读时补默认可维护。

**其五，模式变更要能回答「已有数据怎么办」。** `batch_alter_data` 加完字段后必须把已有文档重新索引一遍，这在大集合上是分钟级操作。对 agent 的启示：**任何 schema 变更都要先算「回填成本」**，并把「新增可选字段为空」与「新增字段需回填」区分开来。
