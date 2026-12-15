---
project: chroma
feature: segment-types
title: 三类 Segment 的分工：Record、Metadata、Vector 各存各的
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/segment.rs
    symbols: [SegmentType, Segment, SegmentScope, get_shards, prefetch_supported, filepaths_to_prefetch, USER_ID_TO_OFFSET_ID, MAX_OFFSET_ID]
  - path: rust/types/src/segment_scope.rs
    symbols: [SegmentScope, VECTOR, METADATA, RECORD]
  - path: rust/segment/src/types.rs
    symbols: [ChromaSegmentWriter, ChromaSegmentFlusher, flush_key, VectorSegmentWriter, VectorSegmentWriterShard]
  - path: rust/segment/src/blockfile_record.rs
    symbols: [RecordSegmentWriter, RecordSegmentWriterShard, RecordSegmentFlusher]
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [MetadataSegmentWriter, MetadataSegmentWriterShard, MetadataSegmentReaderShard, MetadataSegmentFlusher]
---

# 三类 Segment 的分工：Record、Metadata、Vector 各存各的

## 先讲个场景

你给一个集合写了一条记录：用户 id 是 `doc-42`，文档正文是一段 Markdown，元数据是 `{"lang": "zh", "year": 2024}`，再附一个 768 维向量。四个字段一起提交，看起来是一条不可分割的记录。但真正落盘之后，这四样东西并不待在同一个文件里。

用户 id 与 offset id 的双向映射、以及 hydrated 后的 `DataRecord`，进了 record segment 的几个 blockfile；`lang` 与 `year` 被拆成字符串索引与 u32 索引，进了 metadata segment 的两族 blockfile；那个 768 维向量则进了 HNSW 或 SPANN 的向量 segment。同一个 `doc-42`，被切成了三份，分别由三个互不相同的写入器持有。

这个切分不是实现细节，而是查询行为的决定因素。当你执行「只按 `lang == "zh"` 过滤，取 10 条记录的文档正文」时，查询引擎理论上只需要 metadata segment 的字符串倒排 + record segment 的 id 到数据映射，完全不必把向量 segment 的 HNSW 图或 SPANN posting list 读进内存。如果你以为「一条记录就是一个文件」，就会得出「任何查询都要读全部数据」的错误结论，进而无法理解 Chroma 为什么敢把索引默认容量压得很小、为什么分段预取能省下大量对象存储 GET。

这一页要讲清楚：三类段是怎么由 `SegmentType` 与 `SegmentScope` 划出来的、每类段在内存里对应哪个写入器、以及为什么「读哪部分只碰哪个段」是源码层面可验证的事实而不是架构口号。

<figure class="wiki-viz" data-viz="chroma-st-tree" data-kind="tree-ops" data-title="沿 SegmentType 枚举逐层展开三类段：一条记录的四个字段各自落到哪一棵子树"></figure>

## 一句话职责

`SegmentType` 用九个枚举值把段分成元数据、记录、向量三大族（外加 SQLite），`SegmentScope` 用四个值（VECTOR/METADATA/RECORD/SQLITE）给每个段标注用途；`ChromaSegmentWriter` 与 `ChromaSegmentFlusher` 各用三个变体把三类写入器收进同一个枚举，使 worker 可以用一套统一调用完成「按段分派写入、按段分别刷盘」。

## 机制是什么

### 八个枚举值，三个用途族

`rust/types/src/segment.rs` 里 `SegmentType` 有八个变体：`BlockfileMetadata`、`BlockfileRecord`、`HnswDistributed`、`HnswLocalMemory`、`HnswLocalPersisted`、`Sqlite`、`Spann`、`QuantizedSpann`。数一下正好八个——但设计上清晰地落在三族：元数据族（`BlockfileMetadata`、`Sqlite`）、记录族（`BlockfileRecord`）、向量族（`HnswDistributed`、`HnswLocalMemory`、`HnswLocalPersisted`、`Spann`、`QuantizedSpann`）。

每个变体都能转成一条 `urn:chroma:segment/...` 字符串：`BlockfileMetadata` 对应 `urn:chroma:segment/metadata/blockfile`，`BlockfileRecord` 对应 `urn:chroma:segment/record/blockfile`，五个向量变体分别对应 `urn:chroma:segment/vector/hnsw-distributed`、`.../hnsw-local-memory`、`.../hnsw-local-persisted`、`.../spann`、`.../quantized-spann`。`TryFrom<&str>` 是反向入口，任何不认识的字符串都返回 `SegmentConversionError::InvalidSegmentType`。这套 URN 是段类型跨越 gRPC 边界时的稳定标识——sysdb 存的是字符串，worker 拿到后还原成枚举。

`SegmentScope` 是另一套正交的标记，只有四个值：`VECTOR`、`METADATA`、`RECORD`、`SQLITE`。`test_segment` 这个测试辅助函数展示了二者的对应关系：`SegmentScope::METADATA` 造出 `SegmentType::BlockfileMetadata`，`RECORD` 造出 `BlockfileRecord`，`VECTOR` 造出 `HnswDistributed`。注意 `VECTOR` scope 只对应 HNSW 默认值——SPANN 集合的 scope 仍是 VECTOR，只是 `r#type` 换成 `Spann` 或 `QuantizedSpann`。**scope 讲的是「这个段在查询里扮演什么角色」，type 讲的是「它底层是什么实现」。**

### 三类段各有自己的文件族

`Segment` 结构体的 `file_path: HashMap<String, Vec<String>>` 是段的持久化清单。键是逻辑文件族，值是该族下各个 shard 的对象存储路径。record 族有五个键，定义在 `segment.rs` 顶部：`USER_ID_TO_OFFSET_ID`（`user_id_to_offset_id`）、`OFFSET_ID_TO_USER_ID`、`OFFSET_ID_TO_DATA`、`MAX_OFFSET_ID`、`USER_ID_BLOOM_FILTER`。元数据族有 `STRING_METADATA`、`BOOL_METADATA`、`F32_METADATA`、`U32_METADATA`、`FULL_TEXT_PLS`，加上稀疏索引的 `SPARSE_MAX`、`SPARSE_OFFSET_VALUE`、`SPARSE_POSTING`。向量族则按实现不同使用 HNSW 的索引文件或 SPANN 的 posting list 路径。

这些键不是随便起的注释，而是 `filepaths_to_prefetch` 的筛选依据。这个方法按 `r#type` 分派：`QuantizedSpann` 只预取三个键（`QUANTIZED_SPANN_CLUSTER`、`QUANTIZED_SPANN_EMBEDDING_METADATA`、`QUANTIZED_SPANN_SCALAR_METADATA`）；`Spann` 只预取 `POSTING_LIST_PATH`；`BlockfileMetadata` 与 `BlockfileRecord` 遍历整个 `file_path` map，但跳过 bloom filter 键。`prefetch_supported` 只对四类返回真：`BlockfileMetadata`、`BlockfileRecord`、`QuantizedSpann`、`Spann`——`HnswDistributed` 明确不在其中。所以「预取」这件事在向量族里是分实现的，不是所有向量段都吃这一套。

文件族键还决定了段版本的语义。`Segment::historical_segment_for_version` 从 `CollectionVersionInfo` 里取 `segment_compaction_info`，把其中 `file_paths` 的每条 `Vec<String>` 覆盖回 `file_path`，于是同一个段 uuid 可以回退到不同版本的磁盘文件集合。`file_path` 的值类型是 `Vec<String>` 而不是单个字符串，正是因为一个逻辑键下可能有多个 shard 的对象路径——分片并行写入之后，每个 shard 的 flusher 都会贡献一条路径。理解这一点，才能明白为什么 record 段在 shard 扩容后仍然能靠同一组逻辑键找到所有文件。

### 一个统一枚举包住三类写入器

`rust/segment/src/types.rs` 里 `ChromaSegmentWriter<'bf>` 是三变体枚举：`RecordSegment(RecordSegmentWriter)`、`MetadataSegment(MetadataSegmentWriter<'bf>)`、`VectorSegment(VectorSegmentWriter)`。它提供 `get_id`、`get_name`、`apply_materialized_log_chunk`、`finish`、`commit` 五个统一入口，每个入口都是 `match` 三分派。比如 `get_name` 分别返回字符串 `RecordSegmentWriter`、`MetadataSegmentWriter` 与 `writer.get_name()`；`commit` 分别把三类 writer 消费成 `ChromaSegmentFlusher` 的三个对应变体。

`ChromaSegmentFlusher` 同样是三变体，提供 `get_id`、`get_name`、`flush`。`flush_key(prefix_path, id)` 是路径拼装工具：前缀为空（历史集合）时直接返回 UUID 字符串，否则返回 `{prefix}/{id}`。record 段的 `RecordSegmentFlusherShard::flush` 就用它把四个 blockfile id 拼成 `user_id_to_offset_id`、`offset_id_to_user_id`、`offset_id_to_data`、`max_offset_id` 四个逻辑键下的路径。

向量族内部还有一层分发。`VectorSegmentWriterShard` 有 `Hnsw`、`QuantizedSpann`、`Spann` 三个变体，`VectorSegmentWriter::new` 按 `vector_segment.r#type` 选择：只有 `HnswDistributed`、`QuantizedSpann`、`Spann` 被接受，其他类型返回 `VectorSegmentWriterError::UnsupportedSegmentType`。`commit` 则按变体把每个分片交给各自的 `commit`，最后收进 `VectorSegmentFlusher { shards }`。

### 为什么「只读元数据」成立

关键在 `apply_materialized_log_chunk` 的签名。三个写入器各自实现这个方法，接收的参数完全不同：record 侧只要 `Option<RecordSegmentReaderShard>` 与 `PartitionedMaterializeLogsResult`；metadata 侧多一个 `Option<Schema>`；vector 侧还要 `record_segment_reader` 来做 offset id 到向量的对齐。也就是说，元数据写入路径上**根本没有向量段的入参**——它不可能顺手读向量数据，因为拿不到向量段的句柄。

读侧同理。`MetadataSegmentReaderShard` 的字段是 `fts_index_reader`、四个 `MetadataIndexReader`（string/bool/f32/u32）、`sparse_index_readers` 与 `legacy_sparse_index_reader`，没有任何 HNSW 或 SPANN 的 reader。`RecordSegmentReaderShard` 的字段是四个 `BlockfileReader` 加 bloom filter，同样没有向量 reader。worker 侧的 `filter`、`idf`、`sparse_index_knn` 算子都从 `chroma_segment::blockfile_metadata` 导入 `MetadataSegmentReaderShard`——元数据过滤走的是这一条独立通道。

### shard 是三类段共同的横向切分

三类段的写入器都有一个 `shards: Vec<...>` 字段。`Segment::get_shards()` 先 `num_shards()`，再从 0 到 n 依次 `SegmentShard::try_from((self, index))`，注释明写 `INVARIANT: THIS ALWAYS RETURNS AT LEAST ONE SHARD`。`from_segment` 都对每个 shard 构造一个 future，再用 `futures::future::try_join_all` 并发等待。所以「段」是纵向按用途分（record/metadata/vector），「shard」是横向按数据范围分，两者正交。`create_new_shard` 在元数据与记录写入器里都有，用来在集合增长时扩容。

<figure class="wiki-viz" data-viz="chroma-st-state" data-kind="state-diff" data-title="一次元数据过滤查询的操作前后：三段被触碰的文件键只有元数据与记录两族发生变化"></figure>

## 数据结构长什么样

### Segment 与 SegmentType 的字段

```rust
pub struct Segment {
    pub id: SegmentUuid,
    pub r#type: SegmentType,
    pub scope: SegmentScope,
    pub collection: CollectionUuid,
    pub metadata: Option<Metadata>,
    pub file_path: HashMap<String, Vec<String>>,
}
```

| 字段 | 类型 | 作用 | 谁消费它 |
|---|---|---|---|
| `id` | `SegmentUuid` | 段自身身份 | 写入器 `id` 字段、`flush_key` |
| `r#type` | `SegmentType` | 底层实现族，决定构造哪个写入器 | `VectorSegmentWriter::new`、各类 `from_segment` 前置检查 |
| `scope` | `SegmentScope` | 查询角色（VECTOR/METADATA/RECORD） | `check_vector_consistency` 等一致性校验 |
| `collection` | `CollectionUuid` | 所属集合 | sysdb 关联 |
| `metadata` | `Option<Metadata>` | 段级元数据 | 序列化与 cmek 读取 |
| `file_path` | `HashMap<String, Vec<String>>` | 逻辑键到 shard 路径的映射 | `filepaths_to_prefetch`、各 flusher |

`empty_segment()` 保留身份与元数据，只清空 `file_path`——这是构造新版本段时常用的动作：身份延续，磁盘内容重新生成。`historical_segment_for_version` 则从 `CollectionVersionInfo` 里找到同 id 的 `segment_compaction_info`，把它的 `file_paths` 覆盖回 `file_path`，从而把段回退到某个历史版本的文件集合。这些操作说明 `file_path` 不只是「文件在哪」的索引，它本身就是段版本的组成部分：换一份 `file_path` 就等于换了一个版本的段内容，而 `id`、`scope`、`collection` 这些身份字段保持不变。

### 写入器镜像了段的三分结构

`ChromaSegmentWriter<'bf>` 的三个变体各自持有对应的具体 writer，并统一暴露 `get_id`、`get_name`、`apply_materialized_log_chunk`、`finish`、`commit`。这个枚举把所有「按段分派」的分支收在一处：`get_id` 返回各 writer 的 `id`，`get_name` 返回 `RecordSegmentWriter`/`MetadataSegmentWriter`/向量具体名，`commit` 把三个 writer 消费成 `ChromaSegmentFlusher` 的三个对应变体。worker 的编排代码只需要拿到一个 `ChromaSegmentWriter`，不必先判断它属于哪一段——分派发生在枚举的 match 里。

flusher 侧同样如此。`ChromaSegmentFlusher::flush` 对三变体分别调用各自的 `flush()`，返回统一的 `HashMap<String, Vec<String>>`；`flush_key(prefix_path, id)` 负责把前缀与 blockfile uuid 拼成路径，前缀为空的历史集合直接返回 uuid 字符串。三层结构一一对应：`SegmentType` 决定段的类型，`ChromaSegmentWriter` 决定内存中的写入形态，`ChromaSegmentFlusher` 决定刷盘后的路径清单。

### Record 写入器的四个 blockfile

`RecordSegmentWriterShard` 的字段是四个 `Option<BlockfileWriter>` 加一个 `Arc<AtomicU32>`：`user_id_to_id`、`id_to_user_id`、`id_to_data`、`max_offset_id`、`max_new_offset_id`，再加 `id`、`bloom_filter`、`bloom_filter_manager`、`prefix_path`。四个 `Option` 的设计是为了 `commit` 时可以 `take()` 出来，把写权限移交给 flusher，编译器层面保证同一个 writer 不会被提交两次。

`MAX_OFFSET_ID` 单独占一个 blockfile，只在 `max_new_offset_id > 0` 时用 `set::<&str, u32>("", MAX_OFFSET_ID, max_new_offset_id)` 写入一次。记录新增时还会向 bloom filter 插入 user id，但删除时**不移除**——源码注释在测试里明说「Deleted IDs are still in the bloom filter (can't remove from BF)」。这是 record 段一个真实的不精确点：bloom filter 只能判「肯定不存在」，不能判「肯定存在」。

### Metadata 写入器的类型分栏

`MetadataSegmentWriterShard<'me>` 的字段是 `fts_index_writer: Option<FtsIndexWriter>`、四个 `Option<MetadataIndexWriter<'me>>`（string/bool/f32/u32）、`sparse_index_writers: HashMap<String, SparseIndexWriter<'me>>`、`legacy_sparse_index_writer`、`id`。注意元数据不是「一个 key→value 表」，而是**按值类型分成四棵倒排索引**：字符串、布尔、f32、u32 各一个 writer。`set_metadata` 按 `MetadataValue` 的变体分派：`Str` 走 string writer，`Int` 强转 `u32` 走 u32 writer，`Float` 强转 `f32`，`Bool` 直接写；数组类型（`StringArray`/`IntArray`/`FloatArray`/`BoolArray`）则把元素 explode 成多条，逐条写同一个 offset id；`SparseVector` 按 key 路由到 `sparse_index_writers.get(prefix)`，缺 writer 时返回 `MetadataIndexError::MissingSparseWriter`。

`MetadataIndexWriter` 定义在 `rust/index/src/metadata/types.rs`，是四变体枚举，每个变体持有 `BlockfileWriter`、`Option<MetadataIndexReader<'me>>` 与一个 `Arc<tokio::sync::Mutex<HashMap<键, RoaringBitmap>>>`。注释解释了为什么要位图：blockfile 没有读后写语义，增量写位图不可行，只能攒在内存里再一次性 `write_to_blockfile`。f32 那一路用 `Vec<(f32, RoaringBitmap)>` 而不是 HashMap，因为 `f32` 不实现 `Eq`/`Hash`——注释说线性扫描可以接受，因为最多 2^16 个值。

### Vector 写入器的三实现分派

`VectorSegmentWriter` 持有 `shards: Vec<VectorSegmentWriterShard>`，`VectorSegmentWriterShard` 的三个变体分别包装 `DistributedHNSWSegmentWriter`（HNSW）、`QuantizedSpannSegmentWriterShard`、`SpannSegmentWriterShard`。`get_name` 返回 `DistributedHNSWSegmentWriter`、`QuantizedSpannSegmentWriterShard`、`SpannSegmentWriterShard` 三个字符串。`finish` 对 HNSW 是空操作（`Ok(())`），对 QuantizedSpann 调 `writer.finish()`，对 Spann 调 `writer.garbage_collect()`——三类向量的收尾动作完全不同，这也是为什么它们不能共用一个写入器实现。

<figure class="wiki-viz" data-viz="chroma-st-curve" data-kind="curve-plot" data-title="随索引元数据键数增长：元数据段 blockfile 数上升，记录段恒定四个，向量段保持一份"></figure>

## 怎么实现的

### 第一步：从 scope 与 type 决定构造哪个写入器

集合创建时 sysdb 为每个 scope 建一个段；worker 侧拿到 `Segment` 后按 `r#type` 构造写入器。`MetadataSegmentWriterShard::from_segment` 第一行就检查 `segment.r#type != SegmentType::BlockfileMetadata`，不符返回 `MetadataSegmentError::InvalidSegmentType`；record 侧对应检查 `BlockfileRecord`；vector 侧走 `VectorSegmentWriter::new` 的白名单。**类型检查是硬前置条件，不是运行时猜测。**

`MetadataSegmentWriter::from_segment` 还额外接收 `schema: Option<&Schema>`，用它决定开启哪些索引写入器；record 侧则接收 `bloom_filter_manager: Option<BloomFilterManager>`。这两个额外参数本身就说明了两族的职责差异：元数据关心「哪些 key 的值类型需要建索引」，记录关心「user id 的快速否定查询」。

### 第二步：三类段各自应用物化日志

worker 把一批 `OperationRecord` 经 `materialize_logs` 变成 `MaterializeLogsResult`，再按 shard 切分成 `PartitionedMaterializeLogsResult`。三个写入器的 `apply_materialized_log_chunk` 都先为每个 shard 找对应 reader，然后把 `(shard, partitioned, shard_reader)` 三者 zip 成 future 并发跑。record 侧留下 `// TODO: Limit concurrency?`——并发度没有上限；metadata 侧把每个 shard 返回的 `Option<Schema>` 用 `try_fold` 合并，冲突时调 `Schema::merge`。

记录侧按 `MaterializedLogOperation` 分四路：`AddNew` 写四个 blockfile 并插 bloom filter；`UpdateExisting | OverwriteExisting` 只删旧 `id_to_data` 再写新数据（源码注释明说「Offset id and user id do not need to change」），因为 blockfile 没有读后写语义；`DeleteExisting` 删三张映射；`Initial` 直接 panic，注释称其为「Invariant violation」。

### 第三步：metadata 的更新被拆成删旧值加写新值

`update_metadata` 只有两行：`delete_metadata(key, old_value, offset_id)` 然后 `set_metadata(key, new_value, offset_id)`。在 `UpdateExisting` 分支里还有一个四象限判断：`old_is_indexed` 与 `new_is_indexed` 组合成四种情况——都不索引则跳过、只旧索引则删、只新索引则写、都索引则调用 `update_metadata`。这段注释直接列了 1/2/3/4 四种情况，是「更新走新增版本而不是原地改」这一决策最清晰的落地证据：因为倒排索引的 key 是值本身，值变了就必须换 key，不能原地覆盖。

### 第四步：commit 把 writer 变成 flusher

三个 `commit(self)` 都消费自身并把每个 shard 的 commit future 用 `try_join_all` 并发等待。record shard 的 commit 依次 `take()` 四个 blockfile writer 并 `commit`，若 `max_new_offset_id > 0` 先写 `MAX_OFFSET_ID`，再提交 bloom filter（`bloom_filter_manager.commit(bf, &prefix_path)`），最后返回 `RecordSegmentFlusherShard`。metadata shard 的 commit 对 fts、四个 typed writer、每个 sparse writer 分别 commit，任一缺失返回 `MetadataSegmentError::NoWriter`。vector 的 commit 按三个实现变体分别提交。

`commit` 与 `flush` 是分离的两步：`commit` 只是把内存状态固化成可刷盘句柄，`flush` 才真正写对象存储并返回路径 map。`ChromaSegmentFlusher::flush` 对三变体分派到各自的 `flush()`，最终产出的 `HashMap<String, Vec<String>>` 会被写回集合版本的 segment 信息里。

### 第五步：读侧按段独立构造 reader

`RecordSegmentReaderShard::from_segment` 并发加载四个 blockfile reader 与 `MAX_OFFSET_ID`，并从 `file_path` 里找 bloom filter 路径，`Arc<tokio::sync::OnceCell<Option<BloomFilter<str>>>>` 保证懒加载一次。`MetadataSegmentReaderShard::from_segment` 用 `tokio::join!` 同时加载 `FULL_TEXT_PLS`、token bitmap、四个 typed 索引 reader，再按「token bitmap 优先于 trigram」的规则构造 `FtsIndexReader::TokenBitmap` 或 `FtsIndexReader::Trigram`（trigram 用 `NgramTokenizer::new(3, 3, false)`）。

两类 reader 的字段完全没有交叉：元数据 reader 没有向量索引，记录 reader 没有倒排位图。**这就是「只查元数据时不必读向量数据」的结构性保证——不是靠优化器跳过，而是靠根本没有那条依赖边。**

### 第六步：worker 算子按段取依赖

`rust/worker/src/execution/operators/filter.rs` 导入 `MetadataSegmentReaderShard` 与 `MetadataSegmentError`，在 `filter` 算子内部按元数据条件过滤 offset id。`idf.rs` 与 `sparse_index_knn.rs` 同样只导入元数据 reader，前者算 IDF、后者用稀疏索引做 KNN。这些算子从不接触 `VectorSegmentWriter` 或 HNSW reader；向量近邻另有专门的算子链。三类段的依赖方向在 import 层就已经固定。

## 一次操作里数据怎么变

拿一条新记录 `doc-42 / 文档正文 / {lang: "zh", year: 2024} / 768 维向量` 走一次完整写入，看三个段的 `file_path` 与 writer 字段怎么变。

| 步 | 动作 | record 段 | metadata 段 | vector 段 |
|---|---|---|---|---|
| 0 | 构造 writer | 四个 `BlockfileWriter` 就位，`max_new_offset_id = 0` | 四个 typed writer + fts writer 就位 | 按 `r#type` 选 HNSW/SPANN writer |
| 1 | 物化日志 | 得到 `AddNew`，offset id 由 materializer 分配 | 同一条记录带两个元数据 delta | 同一条记录带 embedding |
| 2 | 应用 record | 写四张映射，bloom filter 插入 `doc-42` | — | — |
| 3 | 应用 metadata | — | `lang`→string writer，`year`→u32 writer，各写一条 offset id | — |
| 4 | 应用 vector | — | — | 向量写入 HNSW/SPANN shard |
| 5 | commit | 四个 blockfile `commit()`，`MAX_OFFSET_ID` 更新 | fts + 4 typed + sparse 全部 `commit()` | 按实现提交 |
| 6 | flush | 返回五个逻辑键下的对象路径 | 返回 typed 索引路径 | 返回索引/posting 路径 |

第 2 步的 `max_new_offset_id` 用 `fetch_max` 在 shard 级别聚合，只有全部分片应用完后才在 commit 阶段写入 `MAX_OFFSET_ID`——**同一批写入里多个 shard 各自产生的最大 id，最终收敛成一个全局水位**。第 3 步中 `year` 被强转成 `u32` 写入，这意味着负数年份在这个索引里会溢出成很大的正数；这是类型分栏的边界，不是查询层会帮你修正的事。

现在换一种查询：只按 `lang == "zh"` 过滤并取文档正文。worker 构造 `MetadataSegmentReaderShard` 读 string 索引得到 offset id 集合，再构造 `RecordSegmentReaderShard` 用 `load_id_to_data` 批量取 `DataRecord`。整条路径上没有 `VectorSegmentWriter`、没有 `HnswIndex`、没有 SPANN posting list。**三段分工的收益在这一刻兑现：读的字节数与向量维度、图度数完全无关。**

反过来看一次 `knn` 查询的路径。它需要向量段的 reader 算出候选 offset id，再用 `RecordSegmentReaderShard` 把 `DataRecord` 与文档正文 hydrate 出来。这条路径上 metadata 段不一定出现——除非查询同时带元数据过滤条件。也就是说，三类段的组合完全由查询形状决定：纯过滤查询走 metadata + record，纯向量查询走 vector + record，带过滤的向量查询才走三段。每一类段的读取成本只在它被需要时才发生，这是拆分带来的最直接收益。注意 record 段几乎是公共分母：因为文档正文、用户 id 都在这里，任何需要返回原始内容的查询最终都要落到它上面，这也是为什么 record 段的 bloom filter 与预取列表值得单独优化。

## 关键取舍

### 取舍一：按值类型分栏，而不是一个通用 key-value 表

四个 `MetadataIndexWriter` 各自维护 `HashMap<值, RoaringBitmap>`，换来的是每种类型都能用原生比较：`u32` 直接比大小、`f32` 走线性扫描、`bool` 只有两档、`str` 走哈希。代价是类型决定索引位置——同一个 key 先写字符串再写整数，会落进两个不同的 blockfile 族，查询时必须按值的类型选 reader。`Int` 强转 `u32`、`Float` 强转 `f32` 的溢出风险也来自于这个选择。

### 取舍二：record 段用双向映射加一个水位

`user_id_to_id` 与 `id_to_user_id` 两张映射让按 id 查和按 offset id 查都快，但都必须同步维护——`DeleteExisting` 要删三处，`AddNew` 要写四处。`MAX_OFFSET_ID` 单独占一个 blockfile 而不是塞进 blockfile 元数据，源码 TODO 直说「this is not ideal, we should store it in metadata of one of the blockfiles」。这是用一张额外的表换实现简单性。

### 取舍三：三类段没有跨段原子提交

record、metadata、vector 的 `commit` 各自独立，没有统一的 LSN 或两阶段提交把它们绑在一起。上层靠 worker 的编排顺序和集合版本元数据来记录这一批写入对应的三段文件集合。好处是三段可以独立演进、独立扩容；代价是崩溃可能留下「record 已刷、metadata 未刷」的中间态，恢复依赖版本信息而不是段自身。

### 取舍四：向量族内部再分三种实现

`VectorSegmentWriterShard` 把 HNSW 与两种 SPANN 收进一个枚举，统一对上暴露 `ChromaSegmentWriter::VectorSegment`。这让 worker 不必知道底层是图还是分区索引；但 `finish` 的行为差异（空操作 vs garbage_collect）也说明这层抽象并不抹平语义，只抹平调用形状。

## 边界与常见误解

**误解一：以为一条记录存在一个文件里。** 实际上用户 id 映射、数据记录、各类型元数据倒排、向量索引分属三类段、多个 blockfile 与对象路径。`file_path` 这个 map 就是清单。

**误解二：以为 `SegmentScope::VECTOR` 等价于 HNSW。** 不是。scope 是角色标记，SPANN 与 QuantizedSpann 集合的 scope 同样是 VECTOR，只是 `r#type` 不同；`prefetch_supported` 甚至明确把 `HnswDistributed` 排除在预取之外。

**误解三：以为「元数据更新」是原地改旧值。** `update_metadata` 是删旧 key 再写新 key；同一逻辑字段的值变化会产出一个新的倒排项。这就是「更新走新增版本而不是原地改」在段内的具体形态。

**误解四：以为 bloom filter 删除记录后会同步移除 id。** 不会。record shard 只在 `AddNew` 时 `bf.insert`，删除路径不动 bloom filter，测试注释明说「can't remove from BF」。因此它只能用于排除不存在的 id。

**误解五：以为四类元数据索引共享一张表。** 它们各有一份 `BlockfileWriter` 与位图缓存，`f32` 那一路甚至因为 `f32` 不实现 `Hash` 而改用 `Vec<(f32, RoaringBitmap)>`。这是四个独立索引，不是一张表的四个视图。

**误解六：以为 shard 数固定为配置里那个值。** `Segment::num_shards` 从段元数据推导 shard 数，而 `create_new_shard` 会往 writer 的 `shards` 向量里追加新分片。写入器构造时按当时 shard 数展开 future，之后扩容需要新建 writer shard 并推进段元数据——shard 是运行期可变的横向维度，不是构造期常量。

**误解七：以为 `HnswDistributed` 段能走 `filepaths_to_prefetch`。** 不能。`prefetch_supported` 明确把 HNSW 排除，只有四种段支持预取。HNSW 的加载路径走 `HnswIndexProvider` 自己的缓存与 `load`，和 blockfile 族的两阶段预取是两套机制。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/types/src/segment.rs` | `SegmentType` | 九个枚举值与 URN 双向转换，三类段的身份 |
| `rust/types/src/segment.rs` | `Segment` | 段的字段集合与 `file_path` 清单 |
| `rust/types/src/segment.rs` | `get_shards` | 横向 shard 切分，保证至少一个 shard |
| `rust/types/src/segment.rs` | `prefetch_supported` / `filepaths_to_prefetch` | 哪些段可预取、预取哪些逻辑键 |
| `rust/types/src/segment_scope.rs` | `SegmentScope` | VECTOR/METADATA/RECORD/SQLITE 四种角色 |
| `rust/segment/src/types.rs` | `ChromaSegmentWriter` / `ChromaSegmentFlusher` | 三类写入器与 flusher 的统一枚举分派 |
| `rust/segment/src/types.rs` | `flush_key` | 逻辑键到对象路径的拼装 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentWriterShard` | 四个 blockfile、水位与 bloom filter |
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentWriterShard` | 按值类型分栏的四个索引 writer |
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentReaderShard` | 元数据读侧，字段里没有任何向量 reader |
| `rust/index/src/metadata/types.rs` | `MetadataIndexWriter` | 位图缓存与 `write_to_blockfile` |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`SegmentType`、`SegmentScope`、三类 segment writer 的原始定义。
- [Chroma 架构文档](https://docs.trychroma.com/docs/overview/introduction)：集合、记录与索引分层的设计说明。
- [RoaringBitmap 项目主页](https://roaringbitmap.org/)：元数据倒排索引所用的压缩位图结构。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）把行、各模态索引、目录放在同一套事务与 buffer pool 下；Chroma 则用三段分离换来了「按查询需要只碰一段」的能力。对照这一页，五条工程启示：

1. **职责分离要落到依赖边，而不是注释。** metadata reader 的字段里没有向量 reader，这才让「只查元数据不读向量」成为结构性事实。给 agent 设计模块时，应当用类型与构造参数把「不该读的东西」变成「拿不到句柄」。

2. **类型分栏比通用表更快，也更脆。** 四个 typed 索引换来原生比较，代价是类型决定落盘位置与溢出语义。让 agent 生成这类分栏代码时，必须把类型到索引的映射写成显式表，并测试边界值。

3. **枚举分派是统一接口的低成本做法。** `ChromaSegmentWriter` 三变体让 worker 用一套调用处理三段，同时保留每段独有的 `finish` 行为。比 trait object 更可枚举、比裸分支更可维护。

4. **无跨段原子提交要有显式版本账本。** 三段各自 commit 的场景下，恢复不能靠段自身，必须靠集合版本记录的文件集合。给 agent 设计多存储写入时，要先想清楚「哪一份元数据是最终一致的凭据」。

5. **预取清单要按类型分派。** `prefetch_supported` 把 HNSW 排除在外，是因为它的加载成本模型与 blockfile 不同。把「哪些数据值得预取」做成类型上的函数，而不是调用方的经验判断，才能让自动调优有抓手。
