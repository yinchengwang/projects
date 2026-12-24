---
project: typesense
feature: document-memory-index-lifetime
title: "文档、内存索引与集合装载：多路字段投影，写盘后的回滚，以及从原文重建"
page_type: feature
schema_version: 2
refs:
  - path: include/collection.h
    symbols: [Collection, init_index, search_schema, num_documents, batch_index, add_many, remove_document]
  - path: src/collection.cpp
    symbols: [Collection::batch_index, Collection::batch_index_in_memory, Collection::index_in_memory, Collection::get, Collection::remove_document, Collection::alter, Collection::batch_alter_data, Collection::persist_collection_meta]
  - path: include/index.h
    symbols: [Index, search_index, numerical_index, geopoint_index, geo_array_index, facet_index_v3, infix_index, str_sort_index, index_record, search_args, validate_index_in_memory]
  - path: src/index.cpp
    symbols: [index_field_in_memory, batch_memory_index, Index::refresh_schemas, Index::remove, remove_field, Index::Index, Index::~Index]
  - path: src/collection_manager.cpp
    symbols: [load_collection, CollectionManager::load, batch_index_in_memory, add_to_collections]
---

# 文档、内存索引与集合装载

## 先讲个场景

一个电商集合的每条商品记录有标题、价格、分类、可选标签和门店位置。查“夏季薄款”时，标题的词项给出候选，价格与分类、门店再筛选。搜索依赖的索引与按商品 ID 展示全字段的正文是不同表示。录入一条商品还有第三件事：保存它。索引、计数和存储成功发生在不同位置，不能由任意一项推定另外两项。

商品录入还可能出现类型不合、可选字段缺失，或内存写成功而后来写盘报错。重启后进程里那些树和映射不在了，若保存的正文还在，集合必须重新建立索引。本文从 `Collection`、`Index` 和 `CollectionManager::load_collection` 的实际调用看对象如何持有、操作如何移动数据，以及什么条件真正让用户读到“搜索成功”。它不把 `index_doc` 成功、正文的持久存储和全部字段可用混为一谈。

## 一句话职责

`Collection` 管理一份集合的配置、文档和内存搜索索引；`Index` 负责按字段编码建立各种数据结构、查找与清理。`batch_index` 先把合格记录写入内存索引，再尝试保存正文，并处理部分持久化失败。装载过程通过持久元数据、原始文档和其他集合材料重建可检索对象。

## 机制是什么

### 集合、全文索引与文档库分别持有什么

<figure class="wiki-viz" data-viz="typesense-f26-object-layers" data-kind="arch-layers" data-title="集合正文的读取、搜索索引查询与对象的所有权关系"></figure>

`Collection` 持有集合名、`collection_id`、创建时间、`next_seq_id`、正文 `Store*`、字段列表、`search_schema`、覆盖/动态字段、内存 `Index*` 和同义词索引；`num_documents` 是原子计数。内部 `seq_id` 与访客看到的 `id` 是两种标识。`to_doc` 用业务 ID 在存储中查 `$DI` 映射，不存在时可依操作新建 `next_seq_id` 并返回这一内部号，是否立即持久写入则要看调用方。不能把已经分配的内部号当作正文已可读的证据。

建立 `Collection` 时 `init_index()` 准备 `search_schema`、构造 `SynonymIndex` 和 `Index` 实例。普通字段从字段表进入 schema；动态匹配、通配等留在供之后扩充的范围。`Index` 接收 `ThreadPool*` 和 `Store*` 等指针，但本文关心的图表和表是内存搜索结构，不直接把这些指针指向的文档内容当倒排键集合。字段未声明索引、某些 optional 空值、支持动态值等不同条件，让同一份原文在不同字段有不同表现。收藏、文档 ID 和搜索候选也有另规。

直接按 ID 读取时 `Collection::get` 从 `$DI` 拿 seq，再查 `$SI` 正文 JSON 并反序列化，不先对索引树做 wildcard 搜索。搜索先在 `Index` 取候选、排序、分组及可用分面，保留内部 ID，再找回原始文档字段。故检索到一个 ID 不等于能从存储加载整个原文档，旧内容、删除与清空等要分别读存储和内存更新。反过来，`Index::remove` 仅清索引，其存储行删除由集合另调用 `remove_document(..., true)`；这个层间区别说明 `num_indexed`、被记住的原文和可以返回的业务 `id` 也不是同一个字段。

### 同一次文档写入可以展开为多份索引

<figure class="wiki-viz" data-viz="typesense-f26-index-field-matrix" data-kind="matrix-grid" data-title="文本、数值与地理由字段类型决定的多路索引"></figure>

`Index::index_field_in_memory` 先看 `field.index`；`id` 名走单独分支，仅在允许的非更新记录上把内部 ID 放进序列集合 `seq_ids`。全字段不在同一树里：`search_index` 为字段保存词项的 `art_tree*`，非字符串的分面也可能生成可查词项；`numerical_index` 为有效数值建 `num_tree_t*`，布尔、整数、浮点按编码插值。`sort` 标记则创建 `sort_index` 或字符串的 `str_sort_index`，它们算作另外用途的存储。`facet_index_v3` 用分面 bucket 存每文档若干值的哈希数组，前缀不是每个桶的完整词项文本；地理有 S2 词项到 ID 元素数组的映射和自定义数组表。

某些字段同时使用几份索引：一个标题可进入文本检索树，也可因 facet 得到多值哈希桶；数字排序值能在数值树找到，同时还得为排序保存自己的整数或字符串结构。观察 `index_field_in_memory` 时，字符串和非字符串分支先分批处理，最后按局部 `m_process` 合并批量写入或插入共享结构；不是因为每一个文档都有独立的一棵持久树。`iter_batch` 上只有 `indexed` 已成功的记录被继续索引，避免把上游拒绝的文档加入结果集合。

`geopoint` 与 `geopoint_array` 的差异尤其明显：从纬经度生成 S2 词项以表达区域，同时把每文档降为打包经纬度存 `geo_array_index`，供精确过滤或距离计算检查。字符串 IN 等比较或许能借树搜索，数值范围也不仅靠按字符串看大小。实现有 `num_tree_t` 按整数编码存前缀结构、ART 的前缀扫描、分面 array 上的 hash 集等等，它们对存储旧值、清理是否完整的方法并不完全一样。这种分开布局便于按查询选择结构；增加一字段的多个角色要维护多份彼此依赖的结构，而不是 `HashMap<String, json>`。

### 先内存、再存储，写盘失败走对应补偿

<figure class="wiki-viz" data-viz="typesense-f26-store-rollback" data-kind="flow-chart" data-title="从集合批写到内存索引写盘分支：成功位不是同一时刻产生"></figure>

`Collection::batch_index` 先调用 `batch_index_in_memory(index_records)`。此函数持集合锁，调用 `Index::batch_memory_index`，按字段执行索引，并将返回的已索引条目数赋给 `num_indexed`。之后逐条 `index_record`，只有内存成功者才进入持久化分支。`is_update` 分支写现存的 `$SI` 正文，关联键不因更新而重建；新文档收集 `$DI` 映射和 `$SI` 正文到一个 `rocksdb::WriteBatch` 后调 `store->batch_write`。两者返回值不同：索引成功直到磁盘调用确认后才置 `index_success`，成功数与每条结果都在此时分别推进。

若新文档取整批保存中失败，代码调用 `remove_document(doc, seq_id, false)` 清索引并递减 `num_documents`，不会调用删除正文表的 `true` 参数，再在该 `index_record` 上设置失败。若更新正文写失败，会在内存中移去刚建的字段贡献，再尽力把 `old_doc` 索引回去；不一定能成功回建，原代码也没有把这作为和所有已知索引原子回滚的保证。非更新分支要同时对应好两个表，不能把新值的索引成功当作写入全局成功。导出的每条响应含 `success`、错误码/错误和失败的原始文档，之后是否某一条成功、重试情况怎样要逐条记录。本函数不是编译式全局批事务；重试前还须核对此时读取和已应用操作。

### 装载是重新构造索引，而不是重新导入一批新文档

<figure class="wiki-viz" data-viz="typesense-f26-reload-flow" data-kind="sequence-diagram" data-title="从元信息重建集合，再由原文重投影到新索引"></figure>

`CollectionManager::load` 的注释要求多次调用幂等。它初始化鉴权、读下一个集合 ID、枚举持久集合元数据，放入有集合并发上限的线程池。每条 `load_collection` 先检查名称和 `next_seq_id` 等，若同名旧对象已经存在于内存，先 `drop_collection(name, false)` 移除旧实例，再用 `init_collection` 建新对象。它读取并建覆写规则和同义词索引，再 `scan` 以 `$SI` 序列前缀找正文。对可解析记录用 `DIRTY_VALUES::DROP` 预处理并按 `document_batch_size` 调用 `batch_index_in_memory`，不是每一条都调用存储写入。装载池结束后还读别名、预设和可选的捕集器状态，然后才返回。

看到 `num_indexed` 少于这批输入时，它查第一条失败解析；读回文档可 `Option` 失败并在加载路径返回错误。经一批批处理后，将新对象加入 CollectionManager。这个发布步骤之前已经构建了对象但不代表全部集合可以访问。整体重启也有启动入口的协调，不能把某一个集合 `add_to_collections` 当作全节点都 ready。`CollectionManager::load` 等加载池完成时用条件变量计数；某个加载任务不 okay 时关闭 Store 并退出进程，其他工作线程和普通超时仍需要了解这个错误处理方式。把返回 `Option` 当成全部索引稳定存在会导致“库中文件都在，启动仍不能完成”的误判。

### 改字段的投影也要处理已有正文

`Collection::alter` 拿独占集合锁，先 `validate_alter_payload`，然后由 `batch_alter_data` 处理添加与删除，第二次才按需处理已有字段的修改并要求验证。新增字段时可先 `refresh_schemas` 生成相应树，然后扫描集合正文，按每千条分批索引或从内存移除。字段删除在索引更新后、最终 `refresh_schemas({}, del_fields)` 清掉字段的全部表和 schema。多处变更经过这两轮，不是在旧 `Index` 上给一个指向新类型对象的指针就结束。持久元信息 `persist_collection_meta` 最后重读并写回 meta；在它成功前，运行时可能已看到内存新增字段，磁盘仍是旧 meta。不要以为一次 PATCH 失败便没有改到任何内存结构，或一次持久化返回就表示另一节点也已更新。

`validate_index_in_memory` 是另一道门槛：某默认排序字段必须出现，required schema 字段一般不能缺失，optional 可为 null，数字、字符串等按 `dirty_values` 做兼容转换或拒绝。显式 Schema 拒绝导致该 `index_record` 的 `indexed` 非 OK，后续没有此次新增索引，也没有此次写盘；若原来的文档还存在，这不意味着它被一整批删除。有些记录可因校验不通过而错误，与 store IO 失败造成的内存回滚是不同原因。配置查询允许字段被忽略、存储顺序里存在不同文本、不等于同一值能自动被搜索/过滤到。

## 数据结构长什么样

### 多种表面视图适配不同查询

`Index` 的成员组可见 `search_index` 是字段名到 `art_tree*`，`numerical_index` 是字段名到 `num_tree_t*`，`geopoint_index` 是词项到以 `seq_id` 为元素的数组；`geo_array_index` 又以字段、内部 ID 两级访问打包坐标。`facet_index_v3` 落在外层有序字段表和内层桶表，值哈希放在每文档的结构中。`sort_index` 为数值排序字段存 ID 到 `int64`，字符串 `str_sort_index` 是若干 `adi_tree_t*`，`infix_index` 在每字段组织四个 `htrie_set`。`seq_ids` 是 `id_list_t*`，为通配等需所有当前内部 ID 的路径保存全体。它们有的按词项、有的按 ID、有的按分面桶为入口，采用这一步结构的目的正是避免搜索每一种条件都扫描所有全文。

其中 `search_index` 中键可以有字段的普通词项以及引用加后缀等派生键，`faceted_name()` 明确反映出用途。另有用作评分/构造的 `search_schema` 和固定字符串的 `string_utils`；`Index` 持有 `ThreadPool*` 与 `SynonymIndex*` 但不自行管理所有线程。字段的 token offsets 会在索引前放入 `index_record::field_index`，每条的 `doc`、`old_doc`、`new_doc` 与 `del_doc` 区分请求值、旧完整正文、新完整正文及要移除部分，不把它们视为同一对象，以免更新时把里外来字段混淆。

`search_args` 是查询的一排上下文，装有分词后的字段查询、字段列表、过滤器、分面请求、排除 ID、排序、typos 阈值、分组、Topster 等。其 `topster` 和 `curated_topster` 由构造按 `max_hits` 的目标容量初始化，析构删除它们，所以一次查询产生的 Topster 不是一份长期保存到 `Index` 内的文档列表。`search` 或 `run_search` 在这些到达的请求参数和真实索引表之间请求数据；输出结果 ID 后，Collection 负责将其与正文拼接和裁剪。若要看一个查询为什么可以限制范围、截断或跳过，需要读此处每层参数，而不是仅知道搜索索引是一个树。

`art_leaf*` 中存对应文档的集合和评分等。`Index::get_token_leaf` 在共享锁内查词后返回指针，调用方使用时须保持树不再被修改等条件；返回指针不能直接证明其生命周期可跨过整个并发过程。`num_tree_t`、`adi_tree_t` 等各自提供添加与删除，并非一个统一的通用 HashMap。字段表的键可以是词项、编码值或前缀，不能把文本或数字直接按字面相等就觉得已可搜索。

### 持久正文和别名也各有边界

正文存在 Store 的标识、序列与映射表，RocksDB 的外部键形态与 `Index` 中实际前缀树键并不一致。例如 `Collection::get` 按 `$DI` 找内部数后再按 `$SI` 找到 JSON，`Scan` 可以是存储读取，不保证直接给出一个可查询的 `art_leaf*`。`SynonymIndex` 从 Store 建，记录接口内容和构型、而同义词怎样参与查询结果另有求值层；标题或标签的投影多了，同义词相关检索产生的词项重写仍是搜索层自己的动作。

`Index` 的析构里对 `search_index` 调 `art_tree_destroy`、对数值树 delete、对地理点数组逐个 delete 并释放映射、清 `facet_index_v3` 与 `infix_index`、最后 delete `seq_ids`。这些真实析构路径说明值确实带有分配在堆上的所有权，不是只保存 query 缓存。Collection 析构删两个使用的索引指针；仅把一个对象的引用或 JSON 元信息留下，不能保留整个索引树的资源。`remove_document` 先清搜索索引和计数，再可选删两个存储键；函数本身用不同接口与锁处理这两个层。

## 怎么实现的

### 词汇和类型到索引的路径

`Index::Index` 循环声明的字段，按 `index`、`is_string`、是否为点、是否 sort/facet/infix 等条件生成各自容器。未声明 index 的字段不会仅因出现在文档里就自动进入该内存检索树；某些非字符串 facet 仍可生成文本树供范围、数或词项查询。`Index::index_field_in_memory` 中字符串和非字符串分面路径以一次批收集共享 `token_to_doc_offsets`、`max_score`，处理对应的 facet_hash_values 与指纹数组，再写 ART leaves。不是每次新增文档都重建全部字段。

`numerical` 路径遍历值，把 `i64` 和编码后的浮点送入对应的树；无界输入在验证/格式化后被拒绝。geo 分支把坐标转 S2 词项，单一坐标直接加入词项到 id 列表；数组在同一文档内对 terms 用 `std::set` 去重，再写每 ID 的多点原坐标。geo 数组筛选与距离按该存储形式保障与语义相合。`max_score` 等浮点值通过可逆整数编码以便字典比较；按整数读不是浮点误差在作用，而是数据结构选择。

`Index::remove_field` 按字段的类型和值形态逐项撤销索引贡献，并继续清可能存在的分面、地理和排序状态。`Index::remove` 持独占锁，局部字段删除可只处理 `del_fields`，全体删除时遍历文档已有的键。一般永久删除还会一并清 `seq_ids`；只更新时保留序列 ID。检查旧的与新的 JSON 内容一致并不排除必须清理关联旧字段，当下标数和业务字段可搜索性分别读。批写对更新旧值的还原走 `remove_document(..., false)` 及 `index_in_memory(old_doc)`，如果后者失败，原代码没有在返回文本中建立一个不会让读者误判的全量事务成功标记。

### 装载重复的对象与发布时机

加载池持分离线程，加载 `collection_meta` 到新的 `Collection`。同名的旧对象会被 drop，因此调用这个恢复过程会重新分配内存结构，不是追加另一份搜索索引。解析并恢复别名和同义词后，它只读 `$SI` 前缀下记录，将它们分批调用内存索引而不再次 `batch_index` 写库。处理完一个集合才 `add_to_collections`；构造空的 `next_seq_id` 或局部索引完成，比集合注册时刻更早。有些选择字段未进行索引、准确处理，可能计入解析文档但没得到可搜索投影，这一阶段就要检查索引失败的结果。

加载函数明确处理解析失败与索引失败；一个集合能取得大量保存的正文并不意味着管理进程在任意约束下都能顺序构建完这些索引。它的检查层不等同 `Index::remove` 的底层锁；如果正在执行的调用仍持旧对象，替换或撤出对另一线程是否安全要结合具体访问与生命周期，不在本页承诺全局无窗口切换。一般用重启或受控的加载/发布流程，而不是热替换在线存储目录来试探。

### 集合写入中的并发与恢复的实际范围

`Collection::batch_index_in_memory` 用 `std::unique_lock`，在索引更新及文档数变化时建立集合级顺序。`Index::batch_memory_index` 再处理字段，字段中局部可并发，并读写已有索引。Index 的 `mutex` 用于删除、刷新 schema、查找等入口，各入口是否持锁要看真实实现。`Collection::get` 的正文路径与 `Index` 的检索候选也有不同的持有对象。不能用某一层有锁就认定所有客户端线程不会并发读写任何内部容器。

集合改动在内存与持久层的边界明显。添加字段可以先生成索引结构，再用已有正文建立词项，最后写更新后的 meta；若后段失败，旧状态不一定原样恢复。一个常规文档的新增走内存成功、再 Store 的 batch 写正文，写失败按操作类型可移除内存或恢复到旧值；没有定义跨所有查询、所有字段、所有外部副本的 ACID。能查看的具体的数据与操作失败返回，比把未知异常都归为批量可重试更利于防丢写和防重复。

### 选择、可检性与存储成本

把词项、数值值和地理前缀等分到不同的结构，使一个复杂查询按需换取节点，而非始终把全量 JSON 做比较。例句中的价格过滤和标题词项匹配、排序 collects 可由不同索引回答，后续取回正文再展示。这种投影允许每个字段按其访问模式调整，但也产生跨对象更新和一致性的代价：新增索引、修改字段和删除文档要改多个表，副本复制只保证它们按同一请求被处理，不代表本地各种结构天然原子提交。

同样，重启不必保存一棵陈旧的搜索树就能从正文重建，避免把可变指针和内部编码作为恢复主格式，同时用更多的 CPU/内存打索引。代码中 Store 的 WAL / RocksDB 等机制保正文按它们语义恢复，不能因此声称那是“每个已插索引树立即有事务日志”。查询体感快慢、加载耗时、输出包含多少个字段和最后一条保存是否成功，是不同层可观测的指标。用这些边界推理只能说对应入口怎么行为，不能给一台特定机器的稳定吞吐。

## 一次操作里数据怎么变

**新增一篇产品记录。** 应用给一份 JSON 和业务 ID，集合先解析和识别；若无已有对应，会给新内部号。预处理把可字段编到一批 `index_record`。批写函数按字段在内存索引生成读代价小的贡献，C++ 先确认多少条成功入索引；之后逐条为成功者写正文或记录到 Store。若文本写失败，新加入的索引贡献会被 `remove_document(..., false)` 撤去，不会由于这个内存回滚调用而穿插删掉原磁盘内容。写入成功则 `num_indexed` 计数按结果递进，每条响应的成功位改变。用户拿到成功判定后由查询读正文、用定位的候选搜索，数种结果都可分别查证。

**更新一条已经有字段值的数据。** 操作会被识别为 update/upsert 等，真实旧文本可从磁盘装载到 `old_doc`，新值会写入 `new_doc`。内存层的更新会改必要结构，文本保存若给错误值，先删去这次更新的内存投影，并尝试重新索引 `old_doc`。索引 re-add 的结果需核对，不能保证恢复得完全同原状态。与不发更新而是整个清集合不同，旧映射关系是否还应存在、哪条字段被删除由 schema 和请求操作决定。很多数据库术语不调用同一种批事务，因此不要把已修改的文件和先前查询一律按“回滚”讲成成功。

**调整字段设置。** `Collection::alter` 判过适用范围后先加入或删除结构，扫 `$SI` 的各文档。它以局部批将原有词、值、分面或其他结构更新为新的投影；删除字段还要清索引，字段修改可 rerun 已有值的抽取。新 meta 在最终写进存储，中间可能有内存已变更而持久 meta 还有旧表，重启时按什么旧配置或新正文恢复仍应核对。若中途某批失败，不能假定没有先建向内存的树或缺的字段恢复保障。对外的检索还可能同时经历版本、请求次数和生效时点影响。

**重启并装载。** 进程撞毁或正常停止后，旧树、数组和动态映射不在了。启动读取原来持久 meta 和字段，给 `Collection` 构造初始各索引表，加载同义词和覆盖，随后 `$SI` 从原文件取正文。每批的数值等值坐标写回新结构，收集足够之后，管理器才把它放进可返回的集合索引；最后校验实际查询、字段、统计和文档读取。如果一个原来可用但不在所述恢复投影的字段被查，返回空白不等于原文档不存在。重复同名集合会先替换内存对象，不是保持两个实例并存从而各自搜不同项。

## 关键取舍

- **用多种按读数需求设计的索引，换取特定查询需要的数据更少。** 一个文本字段可同时有词树、分面及排序记录，数字和地理有独立结构。代价是新旧值在多种表中有多个增量；新增字段与加载要重建投影，任何一条写入的局部失败都可能需要删除、回滚或补偿，而这不能替代完整事务保证。
- **把正文保存与内存索引分开。** 正文可按原 JSON 读和持久重建，索引可更紧凑地帮助相关性、数值与范围。代价是一个可搜候选不能自动变成完整正文，需按 ID 再读；公开计数、索引成功与存储成功分别变动，恢复过程要重新进行 CPU 计算，单个计数或字段权限未覆盖也仍要核对。
- **分批构建、集合级发布，适应较大的集合。** 不给每个请求独自新建一份长期驻留的索引；可以复用工作线程、一批批计算字段表并在加载收尾才公开集合。代价是内存中何时能看部分结果、批失败发生在哪一步很重要。减少每次复制的字节数并不保证中途所有外部索引或有依赖的查询可视，也不给出加线程必然更快或占用固定内存的承诺。

## 边界与常见误解

- **“有搜索树就能从树里直接取出原 JSON，删除文档等于所有内容立即删除。”** 原文常通过公开 ID→seq→正文映射查回；字段索引存词项、值、候选 ID 和不止一种编码。删除需要实际清理各字段的贡献与记录；只清一个容器、删一行或减少文档数量都是局部操作。若记录有不索引字段，搜索可能不返回它，但数据库正文仍存在。
- **“验证失败后会自动新建字段；所有 field 标记都一样，改字段只是改参数表。”** 显式 Schema 与动态/备用类型各自处理输入；某些字段拒绝、丢弃或转换，空值和 `index=false` 也不相同。改设置会构建和装载相应字段的已有值、然后回写元数据，不只是改一个菜单项；部分批的状况可能改变临时可见的数据。
- **“`indexed` 成功就是完整写盘，失败已经全回滚；重启只是读回一个保存的索引二进制。”** 内存与存储的检查依次发生。新记录的批量写失败后它移除了内存投影，更新失败先恢复索引旧文档且标为 best-effort。加载则由持久正文重建并比对若干约束；各步如失败可能由不同层抛出，不能视为同一事务。
- **“写盘成功就代表其他节点、派生向量索引或后续查询都有了同一状态。”** 持久与投影各有复制和刷新范围，外层运输及派生消费者也各自更新。普通查询观察到的集合与后台写、持久写并非同一时刻；重启和修改之后的全文、过滤、排序和返回正文应分别核实。此页不提供统一的 ACID 或远端索引同步承诺。

## 源码落点

- `include/index.h`：`Index` 的各类字段索引、`search_index`、`numerical_index`、`geopoint_index`、`facet_index_v3`、`sort_index`、`str_sort_index`、`infix_index`、`seq_ids` 与查询数据。
- `src/index.cpp`：`index_field_in_memory`、`batch_memory_index`、`Index::remove_field`、`Index::refresh_schemas`、构造函数和析构函数，用于追踪字段怎么成为索引以及如何清理。
- `include/collection.h` 和 `src/collection.cpp`：`Collection::batch_index`、`batch_index_in_memory`、`Collection::get`、`remove_document`、`alter`、`batch_alter_data`，举出写入、持久化和重建的拆分。
- `src/collection_manager.cpp` 的 `load_collection` 和 `CollectionManager::load`：持久元数据、原文扫描、重建、失败处理与集合注册。

## 参考

- [Typesense Collection 的文档与索引结构](https://github.com/typesense/typesense/blob/main/include/collection.h)：集合持有的对象、字段表、计数和公开操作。
- [Typesense Index 定义](https://github.com/typesense/typesense/blob/main/include/index.h)：按词项、字段值、分面和排序组织的内存表。
- [Typesense Index 写入、删除与字段刷新](https://github.com/typesense/typesense/blob/main/src/index.cpp)：数据投影与修改路径。
- [Typesense CollectionManager 的加载过程](https://github.com/typesense/typesense/blob/main/src/collection_manager.cpp)：`load_collection` 如何从正文重建并注册。

## 与主核 / AI 的关系

把向量检索、全文检索或知识图谱接到同一篇业务文档上，最容易混淆的是它们工作的材料：一个是原文，一个是可搜索的候选或排序信息，另一个是生成的向量。Typesense 将多份索引与存储拆开后，更新时就不能用“搜到了”或“存到了”单独解释一致性。AI/RAG 平台新增字段、重建嵌入或更换排序模型时，也应单独记录原始版本、投影是否完成以及服务入口的可见性。可以借鉴重建和写入的边界设计恢复和回滚步骤，但不能把某一容器操作成功当作所有模型的回答必然能重现，尤其是旧索引、部分字段或外部模型服务落后时。
