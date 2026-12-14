---
project: meilisearch
feature: document-extract-writeback
title: 文档索引的提取与写回：一次批量导入如何拆成词项、分面、地理与向量多路增量
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/update/new/indexer/extract.rs
    symbols: [extract_all, WordDocidsExtractors, FacetedDocidsExtractor, GeoExtractor, EmbeddingExtractor, IndexingStep]
  - path: crates/milli/src/update/new/extract/cache.rs
    symbols: [BalancedCaches, insert_del_u32, insert_add_u32, transpose_and_freeze_caches, merge_caches_sorted, DelAddRoaringBitmap, start_spilling]
  - path: crates/milli/src/update/new/extract/documents.rs
    symbols: [DocumentsExtractor, DocumentExtractorData, field_distribution_delta, write_to_obkv]
  - path: crates/milli/src/update/new/extract/faceted/extract_facets.rs
    symbols: [FacetedDocidsExtractor, run_extraction, DelAddFacetValue, FacetKind]
  - path: crates/milli/src/update/new/merger.rs
    symbols: [merge_and_send_docids, merge_scan_and_send_docids, merge_cbo_bitmaps, Operation]
  - path: crates/milli/src/update/new/extract/geo/mod.rs
    symbols: [GeoExtractor, extract_finite_float_from_value, GeoError, ExtractedGeoPoint]
---

# 文档索引的提取与写回：一次批量导入如何拆成词项、分面、地理与向量多路增量

## 先讲个场景

你往一个刚建好的索引里一次导入十万篇文档，每篇有标题、正文、价格、上架时间、地理坐标，还配了一个自动生成的向量。你按下导入，接下来发生的事情和「把每行写进一张表」完全不是一回事。

如果每来一篇文档就打开 `word_docids`、读出这个词的位图、加一个 docid、再写回去，LMDB 会立刻被海量的随机读改写淹没：写放大、事务膨胀、B 树页缓存抖动一起找上门。meilisearch 的答案不是「写得更快」，而是**抽取阶段根本不写倒排库**——先把每篇文档拆成词项、分面值、地理点、向量这些「增量」，攒在内存缓存或溢出到临时文件里；等这批文档全部抽完，再按 key 有序归并，把同一批增量与数据库里的旧值合成新值，一次性写回。

这里的复杂点是「拆成几路」。同一篇文档要同时喂给六七个互不相干的抽取器：文档本体一路、facet 一路、词项一路、邻近一路、向量一路、地理一路、GeoJSON 一路。每路产出的数据形状不同——文档本体是 OBKV 字节，词项是 del/add 位图，地理点是 rtree 里的坐标，向量是浮点数组——但归档路径必须一致，否则一批导入里某一路失败就会让索引处于半更新状态。

更微妙的是类型不匹配。文档里一个声明为 facet 的字段突然写进数组或对象，或一个地理字段的经纬度是字符串，抽取器不能在归并阶段才发现——那时增量已经写进缓存、别的路已经推进。因此类型校验必须发生在抽取阶段，且各路策略不同：facet 字段类型不符就跳过这个值，地理字段类型不符则直接报 `GeoError`。这一页讲的就是这套「先拆、后并、再写」的流水线，以及每一路抽取器在校验、缓存和写回上各自做了什么取舍。

<figure class="wiki-viz" data-viz="meilisearch-document-extract-writeback-layers" data-kind="arch-layers" data-title="一次导入从 DocumentChanges 到多路 Extractor 再到 Grenad 临时文件的分层"></figure>

## 一句话职责

`extract_all`（`crates/milli/src/update/new/indexer/extract.rs`）把一批 `DocumentChange` 交给若干实现 `Extractor` traits 的抽取器并行处理：每路抽取器把增量攒进 `BalancedCaches` 或 `ThreadLocal`，经过 `transpose_and_freeze_caches` 转置成按 key 有序的冻结缓存，再由 `merge_caches_sorted` 与库中旧值经 `merge_cbo_bitmaps` 合成，最后通过 `ExtractorBbqueueSender` 的各类 channel 统一写回 LMDB；文档本体、facet、词项、邻近、向量、地理与 GeoJSON 各走一条独立路径，但共享「抽取不写库、归并才落盘」的同一节奏。

## 机制是什么

### 抽取器是一个两阶段 trait

每个抽取器都实现 `Extractor`：`init_data` 为当前线程造一份私有数据，负责这个线程所有 `DocumentChange` 的累计；`process` 拿到一个变更迭代器，逐条把文档内容翻译成增量。框架层 `extract()` 按 `rayon::current_num_threads()` 创建 `ThreadLocal` 数据槽，把变更流分给各线程，因此抽取天然并行且无锁——每个线程只写自己的那份数据。

这套抽象直接决定了流水线的形状：`process` 里绝不能直接写数据库，因为它可能同时在十几个线程里跑；能写库的只有后续的串行归并阶段。文档本体那条路看似例外——`DocumentsExtractor` 在 `process` 里就调用 `self.document_sender.uncompressed(...)` 把 OBKV 发出去——但它发的是 channel，不是 LMDB 事务；真正的写库在 channel 消费端。

### 七路抽取器各管一种数据

`extract_all` 里按顺序跑七段（条件满足才跑）：

- `DocumentsExtractor`：把文档内容写成 OBKV，累计 `field_distribution_delta` 与 `docids_delta`，直接发 `DocumentsSender`。
- `FacetedDocidsExtractor`：把 facet 字段值拆成字符串、数字、地理等 `FacetKind`，写进 facet 缓存。
- `WordDocidsExtractors`：按分词器把可搜索字段切成词，写进五张词项缓存。
- `WordPairProximityDocidsExtractor`：仅当 `ProximityPrecision::ByWord` 时跑，产出词对邻近缓存。
- `EmbeddingExtractor`：仅当 `index_embeddings` 非空时跑，调嵌入器算向量。
- `GeoExtractor`：仅当索引存在 `_geo` 字段配置时跑，产出地理点与 rtree。
- `GeoJsonExtractor`：仅当启用 `_geojson` 时跑，产出 cellulite 覆盖区。

每段都套着 `tracing::trace_span!`，并用 `IndexingStep` 更新进度（`ExtractingDocuments`、`ExtractingFacets`、`ExtractingWords`、`ExtractingWordProximity`、`ExtractingEmbeddings`、`WritingGeoPoints`、`WritingGeoJson`）。这些枚举不只是给人看的进度条：前端轮询任务状态时拿到的步骤名就来自这里，取消任务时 `must_stop_processing` 也在归并阶段反复检查。

### 缓存的两态：Normal 与 Spilling

词项与 facet 的增量都进 `BalancedCaches`。它内部是 `InnerCaches` 枚举：`Normal` 态是 `Vec<HashMap>`，按 key 哈希分桶；一旦 `insert_add_u32` / `insert_del_u32` 发现 bump 分配器已用内存达到 `max_memory`，就调 `start_spilling` 把每个桶的 HashMap 转成 `SpillingCaches`，此后新条目直接写进溢出用的 grenad sorter（磁盘临时文件）。

这一步解决了批量导入最要命的问题：增量缓存不会随文档总数无限增长。缓存的大小由内存预算而非数据规模决定，超出部分落到有序临时文件，归并时再按 key 读回来。注意溢出决策发生在插入前——一旦进入 Spilling 态就不回头，即使后面文档数变少也不会切回 Normal。

### 增量统一成 DelAdd 语义

所有位图类缓存的 value 都是 `DelAddRoaringBitmap`：同一个 key 下同时存「要删哪些 docid」与「要加哪些 docid」。文档插入只写 add 侧，删除只写 del 侧；更新一篇文档时，旧内容贡献 del、新内容贡献 add。于是一个词在更新前后都存在时，同一个 docid 会同时出现在两侧，归并时先删后加，净效果是保留。

`DocumentsExtractor` 的 `field_distribution_delta` 用的是同一种思路，只是容器换成有符号计数：删除给每个字段 `-= 1`，插入 `+= 1`，更新则先后各走一遍。归并时 `saturating_add_signed` 把各线程的 delta 加进全局 `BTreeMap`，`retain(|_, v| *v != 0)` 清掉归零字段。

### 类型校验在抽取阶段，且各路策略不同

这是这一页最容易被忽略的一条。facet 抽取器在 `process` 里拿字段值做模式匹配：数字走 `as_f64` 并写 `FacetKind::Number`，字符串走 `as_str` 写 `FacetKind::String`，其余类型既不写缓存也不报错——**静默跳过**。因为 facet 索引本来就允许一个字段里混着不同类型的值，只有可识别的标量才值得建 facet 键。

地理抽取器严格得多：`extract_finite_float_from_value` 只接受 JSON 数字且必须 `is_finite`，否则返回原 `Value`；经纬度分别校验后组装成 `GeoError::BadLatitude` / `BadLongitude` / `BadLatitudeAndLongitude`。这些错误在抽取阶段就返回，`extract_all` 立刻失败，不会带着半个地理索引继续跑。

### 归并阶段才落盘

`merge_and_send_docids` 与 `merge_scan_and_send_docids` 是写回的统一入口。它们先 `transpose_and_freeze_caches`——把「每线程一个缓存数组」转置成「每个桶一组冻结缓存」——再用 `into_par_iter()` 按桶并行归并。每个桶内 `merge_caches_sorted` 用小顶堆把各来源的有序流按 key 合并，同一个 key 的多个 `DelAddRoaringBitmap` 通过 `merge` 合成一个，再把溢出文件里的值与内存 HashMap 里的值 union 起来。

合成后的增量交给闭包：先从 LMDB 读该 key 的旧值 `current`，调 `merge_cbo_bitmaps(current, del, add)` 算出新位图，返回 `Operation::{Write, Delete, Ignore}` 三态；`Write` 走 `docids_sender.write`，`Delete` 走 `delete`，`Ignore` 什么都不做。这就是「一次导入多个文档命中同一个词只写一次库」的落点：归并完成了按 key 的汇总，写库只是执行结果。

<figure class="wiki-viz" data-viz="meilisearch-document-extract-writeback-sequence" data-kind="sequence-diagram" data-title="批量文档从解析、抽取、转置冻结到归并写回的调用时序"></figure>

## 数据结构长什么样

### `WordDocidsCaches` 的五张表

`WordDocidsExtractors::run_extraction` 返回的是一个结构解构出来的五张缓存：`word_docids`、`word_fid_docids`、`exact_word_docids`、`word_position_docids`、`fid_word_count_docids`。每张缓存都是 `Vec<BalancedCaches>`——每个线程一份。

| 缓存 | key 形状 | 存什么 | 服务什么查询 |
|---|---|---|---|
| `word_docids` | 词字节 | 词 → 文档位图 | 普通全文匹配 |
| `word_fid_docids` | 词 + 0 + 字段号 | 词在哪个字段出现 | 属性排名 |
| `exact_word_docids` | 词字节 | 精确字段的词 → 文档 | exactness 排名规则 |
| `word_position_docids` | 词 + 0 + 位置桶 | 词在哪个位置出现 | 短语、邻近 |
| `fid_word_count_docids` | 字段号 + 词数 | 字段词数 → 文档 | 文档长度因子 |

五张表的 value 全是 `DelAddRoaringBitmap`，因此抽取器一次插入可以顺着写多张表，归并阶段却可以各自独立并行。key 里那个 `0` 分隔符是安全的：词经过分词不含 0 字节，所以复合 key 可以无歧义地拆开。

### `BalancedCaches` 的两级分桶

第一级是 bump 分配器里的 `Vec<HashMap>`，数量等于线程数；第二级是每个 HashMap 内部的哈希桶。写入时先按 key 哈希选桶，因此同一 key 永远落进同一桶——这是后续 `transpose_and_freeze_caches` 能把「每线程每桶」转置成「每桶跨线程」的前提。转置之后每个桶里聚齐了所有线程对同一 key 的贡献，天然可以并行归并，桶之间无需通信。

### `DelAddRoaringBitmap` 的两条路

它同时持有 roaring 位图与 bump 里的 `DelAddBbbul`（位打包无符号整数列表）两种形态。`insert_del_u32` / `insert_add_u32` 写 bump 侧，溢出与冻结后转成 roaring，`union_and_clear_bbbul` 把 bump 侧并进 roaring 并清空。这种双形态是为了在插入期避免 roaring 的扩容成本，在归并期又能享受位图的快速集合运算。

### `FrozenCache` 与 `FacetDatabases`

`FrozenCache` 记录 `source_id`（线程号）、`bucket_id`、冻结的 HashMap 与溢出的 grenad reader 列表。`merge_caches_sorted` 用这些字段做两件事：按 `source_id` 排除「已溢出的 key 又出现在内存 HashMap」的重复，按 `bucket_id` 断言所有输入桶一致。`FacetDatabases` 则把 facet 键前缀 `FacetKind` 抽出来，从对应的 LMDB 库取值——字符串与数字类型还要跳过 value 的第一个字节（level group size）。

### `IndexingStep` 的进度枚举

`steps.rs` 用 `make_enum_progress!` 生成 `IndexingStep`，从 `PreparingPayloads` 到 `Finalizing` 共二十多档。抽取相关步骤与归并相关步骤交错出现：`ExtractingWords` 之后紧跟 `MergingWordCaches`，而 `MergingFacetCaches` 在 facet 抽取后立即更新。这个顺序与 `extract_all` 的代码顺序一致，因此进度条能真实反映「现在在拆哪一路、并哪一路」。

### 文档本体的 `DocumentExtractorData`

它只有两个字段：`field_distribution_delta: HashMap<FieldName, isize>` 与 `docids_delta: DelAddRoaringBitmap`。前者按字段名累计出现次数的符号变化，后者记录哪些 docid 被删除、哪些被新增。两者都实现 `FullySend`，可以塞进 `ThreadLocal` 在各线程间搬移。注意 `field_distribution` 的 key 是字符串字段名而非 `FieldId`——`extract_all` 归并时才把它收进以 `String` 为键的 `BTreeMap`，这是因为字段名映射本身在这一批里也可能变化（Schema 更新场景），用字符串可以避免与新旧字段号混淆。

### `GeoExtractorData` 与 `ExtractedGeoPoint`

地理路不用位图缓存，而是 `removed` 与 `inserted` 两个 `Vec<ExtractedGeoPoint>`。`ExtractedGeoPoint` 带 `docid`、`external_docid` 与打包后的坐标值。`freeze` 返回 `FrozenGeoExtractorData`，`iter_and_clear_removed` / `iter_and_clear_inserted` 两个迭代器在归并时消费它：先对旧 rtree 逐个 `remove`，再对新点逐个 `insert`，最后重新序列化整棵树。这是一种「全量替换式」的增量——不像位图那样按 key 合并，而是把坐标点当成几何对象增删。

<figure class="wiki-viz" data-viz="meilisearch-document-extract-writeback-flow" data-kind="flow-chart" data-title="字段类型不匹配时的丢弃分支：facet 静默跳过，地理字段报 GeoError"></figure>

## 怎么实现的

### 第一步：文档本体先走，`field_distribution` 按符号计数

`extract_all` 第一段创建 `DocumentsExtractor`，把 `document_sender` 与 `embedders` 交给它，然后调 `extract(...)` 跑 `IndexingStep::ExtractingDocuments`。在 `process` 里，每个 `DocumentChange` 按 `Deletion` / `Update` / `Insertion` 三分支处理：删除对旧内容每个顶层字段 `-= 1` 并 `insert_del_u32`；更新先对旧内容 `-= 1`、再对合并后内容 `+= 1`，最后把合并后的内容经 `write_to_obkv` 写成 OBKV 发出；插入对内容 `+= 1` 并 `insert_add_u32`。

地理与 GeoJSON 的保留字段也参与计数：代码把 `geo_field()` 与 `geojson_field()` 的结果 `chain` 到顶层字段迭代器后面，所以它们同样影响字段分布统计。这是「字段分布」与「facet 值」的区别之一：前者只数字段出现次数，不关心值是什么。

### 第二步：各线程数据归并为全局统计

`extract` 返回后，`extract_all` 遍历 `datastore`：对每个 `(field, delta)` 调 `field_distribution.entry(field).or_default()` 再 `saturating_add_signed(delta)`，然后 `retain(|_, v| *v != 0)`。`docids_delta.apply_to(document_ids, modified_docids)` 把文档存在位图与本次修改位图一起更新。这一步没有并发——各线程的 delta 在遍历时串行合并，无需锁。

### 第三步：facet 抽取按类型分流

`FacetedDocidsExtractor::run_extraction` 把 facet 字段的值放进 `DelAddFacetValue`，`process` 里逐值判断：能 `as_f64` 的写数字 facet，能 `as_str` 的写字符串 facet，其余类型跳过。这里没有报错路径，因为 facet 索引本来就是「尽力提取」——一个字段里混着数字与字符串是允许的，只有可索引的标量才产生键。

### 第四步：词项抽取一次写五张缓存

`WordDocidsExtractors::run_extraction` 为每个线程造一份 `WordDocidsBalancedCaches`，里面是五张 `BalancedCaches`。分词器把文档切成 `(fname, fid, pos, word)` 流后，每个词同时写 `word_docids`、按字段写 `word_fid_docids`、按位置桶写 `word_position_docids`，exact 字段的词写 `exact_word_docids`，换文档时 `flush_fid_word_count` 结算 `fid_word_count_docids`。所有写入都走 `insert_add_u32` / `insert_del_u32`，因此触发溢出的判断对五张表分别进行。

### 第五步：内存阈值触发溢出

`insert_add_u32` 开头检查 `self.max_memory.is_some_and(|mm| self.alloc.allocated_bytes() >= mm)`，成立就 `start_spilling()`。`start_spilling` 用 `mem::replace` 把 `InnerCaches::Normal` 换成 `Spilling`，后者由每个桶的 grenad sorter 承接后续写入。此后 `freeze` 会把 sorter 转成 `into_reader_cursors()`，包进 `BufReader<File>` 存进 `FrozenCache.spilled`。

### 第六步：转置、并行归并、合成写回

`merge_scan_and_send_docids` 先调 `transpose_and_freeze_caches(&mut caches)`，得到 `Vec<Vec<FrozenCache>>`（外层是桶，内层是各线程的冻结缓存），再 `into_par_iter().map(...)` 每桶开一个 rayon 任务。桶内 `merge_caches_sorted` 用小顶堆按 key 合并所有溢出流，并把内存 HashMap 里同 key 的值 union 进来。闭包里读 LMDB 旧值、调 `merge_cbo_bitmaps`，产出 `Operation` 三态交给 channel。各桶结果用 `try_reduce` 合并成 `WordDelta`，供后续词项后处理使用。

### 第七步：地理与向量各自收尾

地理抽取器把坐标攒进 `GeoExtractorData`，`merge_and_send_rtree` 从库里读出现有 rtree，先删 `iter_and_clear_removed` 的点、再插 `iter_and_clear_inserted` 的点，`bincode::serialize_into` 写进临时文件后 `Mmap::map`，通过 `geo_sender` 发出。向量路径则在 `EmbeddingExtractor` 里按配置名分组，`delta.apply_to(&mut infos.embedding_status)` 更新嵌入状态。两条路都不走 `BalancedCaches`，因为它们的值不是位图增量。

### 第八步：统一等待写库完成

所有归并结束后，`extract_all` 调 `update_progress(IndexingStep::WaitingForDatabaseWrites)`，再 `finished_extraction.store(true, Ordering::Relaxed)`。这个原子布尔告诉 channel 消费端「不会再有增量发过来了」，消费端据此结束循环、提交写事务。至此，一次批量导入从文档流到各索引写回才算闭合。

## 一次操作里数据怎么变

拿一批三篇文档的导入走一遍，只观察五个量：`field_distribution`、文档存在位图、词项缓存、`geo_rtree`、写回的 LMDB 键。

| 步 | 动作 | `field_distribution` | `docids_delta` | 词项缓存 | 写回的库 |
|---|---|---|---|---|---|
| 0 | 构造各抽取器 | 空 | 空 | 五张空缓存 | 不变 |
| 1 | 插入 doc0：`title=apple,price=3` | title=1, price=1 | add{0} | apple→add{0} | 不变 |
| 2 | 删除 doc1（原 `title=pear`） | title=0, pear 字段归零 | del{1} | pear→del{1} | 不变 |
| 3 | 更新 doc0：`price=5` | price 先 -1 再 +1 | 无净变化 | 3→del{0}, 5→add{0} | 不变 |
| 4 | facet 值 `price=5` 为数字 | 不变 | 不变 | facet 缓存写 Number(5) | 不变 |
| 5 | geo 坐标非有限数 | 不变 | 不变 | 不变 | 抽取失败，整批中止 |
| 6 | 转置冻结后按桶归并 | 各线程 delta 相加 | apply_to 落定 | 同 key 增量合并 | 不变 |
| 7 | `merge_cbo_bitmaps` 合成 | 不变 | 不变 | 清空 | `word_docids` 等一次写入 |

第 5 步是关键分叉：如果那篇文档的 `_geo.lat` 是字符串，`extract_finite_float_from_value` 返回 `Err`，`GeoExtractor::process` 组装成 `GeoError::BadLatitude` 后由 `extract_all` 直接返回错误。此时前面几步的缓存已经攒了增量，但归并阶段根本没启动，LMDB 里没有任何脏数据——这正是「抽取不写库」这条纪律的价值：失败可以以整批回滚为代价，换取非常简单的恢复语义。

第 3 步的更新值得单独看。旧内容 `price=3` 贡献 del、新内容 `price=5` 贡献 add，但 `DocumentsExtractor` 对字段分布计数是先 `-= 1` 再 `+= 1`，净变化为零。词项缓存则不同：`3` 与 `5` 是两个不同的 key，各自写一条增量。所以「字段数不变」与「词项变了两条」并不矛盾——前者数字段出现，后者数词出现。

### 三个写回出口的对照

| 出口 | 数据形态 | 归并函数 | channel |
|---|---|---|---|
| 词项与 facet | `DelAddRoaringBitmap` | `merge_and_send_docids` | `docids::<WordDocids>()` / `facet_docids()` |
| 文档本体 | OBKV 字节 | 无（抽取时直发） | `document_sender.uncompressed/delete` |
| 地理 | rtree 点集 | `merge_and_send_rtree` | `geo_sender.set_rtree` / `set_geo_faceted` |

三条出口的唯一共同点是都通过 `ExtractorBbqueueSender` 传递，写库端按 channel 类型分派。词项路径负责「集合增量合成」，地理路径负责「空间结构增删」，文档路径负责「行存储替换」——三种语义没法塞进同一个 `merge_cbo_bitmaps`，所以框架只统一调度节奏，不统一数据形态。

### 从七路抽取到写库，状态可以这样读

把整条链路看成一条「信息递减」的管道更好理解。抽取阶段的信息量最大：每篇文档的每个字段、每个词、每个位置都在；缓存阶段按 key 聚合，位置信息被压进 `word_position_docids` 的复合键、词数被压进 `fid_word_count_docids`；归并阶段只剩「某个 key 最终该有什么位图」；写库阶段只剩一个个 LMDB put/delete。每一步丢弃的信息都是查询时不再需要的，因此管道可以单向流动、不回头。

这也解释了为什么抽取器之间几乎不共享状态：一旦共享，就要在并行抽取期同步，而这条管道的价值恰恰在于「各路把自己那部分信息压缩完就交给归并」。代价是同一篇文档会被多个抽取器各扫一遍——`DocumentChange` 的内容可以被 `current()`、`merged()`、`inserted()` 多次读取，这是用重复遍历换并行与解耦。

### 一个失败案例的时序

假设第 4 篇文档的 `_geo.lat` 是字符串 `"48.85"`。`GeoExtractor::process` 到这篇时，`extract_finite_float_from_value` 拿到 `Value::String` 直接返回 `Err(value)`，经纬度配对后组装成 `GeoError::BadLatitude { document_id, value }`。`extract` 收集到这个 `Err` 后返回，`extract_all` 立即把错误向上传播。此时 `DocumentsExtractor` 可能已经发出几篇 OBKV、`WordDocidsExtractors` 的缓存里已经攒了增量，但由于 `merge_*` 根本没被调用、`finished_extraction` 也没置位，channel 消费端不会提交任何写事务。整批导入在逻辑上「什么都没发生」——这正是把写库推迟到归并之后换来的简单失败语义。

## 关键取舍

### 抽取不写库，换整批原子性

如果每个抽取器在 `process` 里直接写 LMDB，十几个并行线程就要共享写事务或各自开事务，冲突与提交顺序都会变成问题。现在的做法是增量只进内存/临时文件，失败就直接返回错误、没有任何库被改。代价是内存与临时磁盘空间要能容纳一批的增量，且增量必须编码成可归并的形态——`DelAddRoaringBitmap` 正是为了这件事存在的。

### 内存阈值溢出，换可控内存占用

`BalancedCaches` 用 `max_memory` 决定何时从 Normal 切到 Spilling，而不是按文档数或 key 数判断。好处是内存占用有硬上限，批量导入十万篇和一百万篇的峰值内存相同；代价是溢出后写入走 grenad sorter，归并时要多一轮磁盘顺序读，且一旦切态就不回头。

### 按线程分桶无锁，换调度简单

每个线程一份缓存、按 key 哈希分桶，抽取期完全无锁；归并期转置成按桶并行，桶之间仍然无共享。这比「全局哈希表加锁」在十几个 rayon 线程下快得多，也省掉了锁竞争的分析。代价是桶数绑死线程数，同一批文档在不同核心数的机器上缓存分布不同——但归并按 key 排序，最终结果一致。

### 各路独立校验，换局部错误语义

facet 静默跳过、地理硬报错、文档本体不校验字段值，是因为这三类索引的「正确性」标准不同：facet 允许值类型混杂，地理坐标必须严格有效，文档本体只需要按 schema 存字节。统一成「全部报错」会让导入过于脆弱，统一成「全部跳过」会让坏坐标污染 rtree。现在每路自己决定，代价是读者必须逐路读代码才能知道某个坏值会发生什么。

## 边界与常见误解

**误解一：以为 `extract_all` 会直接写 LMDB。** 它只发 channel；真正的写库在 `ExtractorBbqueueSender` 的消费端，且要等 `finished_extraction` 置位才收尾。抽取阶段失败时库里没有任何脏数据。

**误解二：以为七路抽取器串行跑。** `extract()` 把每路的 `DocumentChange` 流分给 `rayon::current_num_threads()` 个线程，每线程一份 `ThreadLocal` 数据；串行的是「哪一路先跑」，并行的是「同一路内哪些文档同时处理」。

**误解三：以为进入 Spilling 态后还能切回 Normal。** `start_spilling` 用 `mem::replace` 一次性替换 `InnerCaches`，之后所有新条目都进 grenad sorter，没有回退路径。

**误解四：以为 facet 字段类型不匹配会导致整批失败。** 只有地理字段会这样；facet 抽取器对既非数字又非字符串的值静默跳过，不写缓存也不报错。

**误解五：以为 `merge_cbo_bitmaps` 只是「写入新位图」。** 它先读库里旧值，再按 del/add 合成，返回 `Write` / `Delete` / `Ignore` 三态；`Ignore` 意味着这次改动对最终位图没有影响，连写库都省了。

**误解六：以为向量与地理也走 `BalancedCaches`。** 它们的值分别是浮点数组与空间点集，不是位图增量，因此各自用 `ThreadLocal` + `merge_and_send_rtree` 或状态更新路径。

**误解七：以为字段分布统计的单位是内部 `FieldId`。** `DocumentExtractorData.field_distribution_delta` 的 key 是字段名字符串，全局 `field_distribution` 也是 `BTreeMap<String, u64>`。这让它能跨越 Schema 变更（字段名对应的 u16 字段号可能改变）仍然正确累计，代价是每条 delta 都要携带字符串键。

**误解八：以为一次抽取会重复读文档。** 会。更新场景里 `update.current()` 被读一次算旧内容的 `-= 1`，`update.merged()` 又被读两次——一次算新内容的 `+= 1`，一次交给 `write_to_obkv` 写 OBKV。这是为了让每个抽取器独立拿到自己需要的视图，代价是内容解析的重复开销。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/update/new/indexer/extract.rs` | `extract_all` | 七路抽取的总调度，按 `IndexingStep` 推进度 |
| `crates/milli/src/update/new/extract/documents.rs` | `DocumentsExtractor` | 文档本体 OBKV、`field_distribution_delta` 与 `docids_delta` |
| `crates/milli/src/update/new/extract/faceted/extract_facets.rs` | `FacetedDocidsExtractor` | facet 值按类型分流，非标量跳过 |
| `crates/milli/src/update/new/extract/searchable/extract_word_docids.rs` | `WordDocidsExtractors` | 五张词项缓存一次抽取同时产出 |
| `crates/milli/src/update/new/extract/cache.rs` | `BalancedCaches` | 内存分桶与溢出两态，`transpose_and_freeze_caches` 转置 |
| `crates/milli/src/update/new/merger.rs` | `merge_cbo_bitmaps` | 旧位图与 del/add 增量合成三态结果 |
| `crates/milli/src/update/new/extract/geo/mod.rs` | `extract_finite_float_from_value` | 地理坐标的有限数校验，失败组装 `GeoError` |
| `crates/milli/src/update/new/steps.rs` | `IndexingStep` | 抽取与归并各阶段的进度枚举 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli` 的批量索引实现，本页所有符号的出处。
- [Meilisearch 文档：索引与任务](https://www.meilisearch.com/docs/learn/core_concepts/indexes)：从用户视角看一次文档导入如何变成异步任务。
- [RoaringBitmap 官方文档](https://roaringbitmap.org/)：理解位图增量为何能以低内存开销表示海量 docid 集合。
- [grenad 仓库](https://github.com/meilisearch/grenad)：Meilisearch 用于外部排序与归并的临时文件库。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态走的是「段 + 倒排区」路线：一次写入先落 WAL，再在内存里构造不可变段，合并时才物理丢掉被删除的 posting。对照这一页，五条工程启示如下：

1. **失败边界要由「何时落盘」定义。** meilisearch 把写库推迟到归并之后，于是抽取失败天然是整批无副作用；主核把提交点定义在 WAL 记录上，于是失败要回滚。给 agent 设计批处理流程时，先选失败边界，再选数据结构。

2. **派生索引越多，越需要统一的增量表示。** 这里七路数据用 `DelAdd` 语义统一了位图类增量，但向量与地理仍是特例。若派生索引数量继续增长，应当考虑把「增量」做成统一的可合并接口，而不是每路各写一个 `merge_*`。

3. **内存上限要落在数据结构里，不要落在调用约定里。** `max_memory` 写进 `BalancedCaches` 的构造参数，插入时自动触发溢出；如果只靠调用方「记得分批」，迟早会有一批把内存打爆。

4. **类型校验的位置决定错误的影响面。** facet 静默跳过与地理硬报错都是有意选择，但必须在文档里写清楚。给 agent 生成抽取器时，应要求它把「不匹配时怎么办」写成显式策略枚举，而不是散落在 `if let` 里。

5. **进度枚举是异步系统的可观测性契约。** `IndexingStep` 让「现在在拆哪一路」对前端可见；没有它，一次跑十分钟的任务在用户眼里就是黑盒。任何长任务都应当把阶段做成可查询的数据，而不是日志里的一行字。
