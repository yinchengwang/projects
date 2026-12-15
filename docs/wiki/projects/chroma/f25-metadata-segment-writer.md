---
project: chroma
feature: metadata-segment-writer
title: MetadataSegmentWriter 元数据段：按 key 建索引，更新走新增版本
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [MetadataSegmentWriter, MetadataSegmentWriterShard, MetadataSegmentReaderShard, MetadataSegmentFlusher, set_metadata, update_metadata, apply_materialized_log_chunk]
  - path: rust/index/src/metadata/types.rs
    symbols: [MetadataIndexWriter, MetadataIndexReader, write_to_blockfile, KeyWrapper, MetadataIndexError]
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [FtsIndexWriter, SparseIndexWriter, SparseIndexReader]
  - path: rust/types/src/collection_schema.rs
    symbols: [Schema, is_metadata_type_index_enabled, ensure_key_from_metadata]
  - path: rust/blockstore/src/types/writer_options.rs
    symbols: [BlockfileWriterOptions, ordered_mutations, fork]
---

# MetadataSegmentWriter 元数据段：按 key 建索引，更新走新增版本

## 先讲个场景

你给一条记录写元数据 `{"lang": "zh", "year": 2024, "tags": ["a", "b"]}`，随后把 `year` 改成 2025。如果这是一张普通的行表，更新就是「找到那一行，把 2024 改成 2025」——原地覆盖一个字段。但 Chroma 的元数据检索依赖倒排索引：它要能快速回答「哪些记录的 `year == 2025`」。倒排索引的 key 就是值本身，`2024` 和 `2025` 是两个完全不同的 key，根本不存在「原地改值」这种操作。

于是这次更新在元数据段里变成了三件事：从 `2024` 这个 key 的位图里移除该记录的 offset id，往 `2025` 这个 key 的位图里加入同一个 offset id，索引自身的 blockfile 不变、只是多了一批 mutation。旧值 `2024` 的 key 可能还留在索引里（如果别的记录也用它），新值 `2025` 的 key 被新增出来。**「更新走新增版本而不是原地改」在这里不是抽象原则，而是倒排索引结构的必然结果。**

这一页讲清楚元数据段怎么写：四类值类型各有自己的索引 writer，key 与 offset id 如何映射成位图，schema 如何决定哪些 key 真的建索引，以及为什么一次 `UpdateExisting` 会被拆成删旧值、写新值两步。最后解释从 writer 到 flusher 的路径——它和记录段同构，但多了全文索引与稀疏索引两条支线。

<figure class="wiki-viz" data-viz="chroma-msw-layers" data-kind="arch-layers" data-title="MetadataSegmentWriter 与 Reader 的架构层次：worker 算子经过段写入器，依赖方向朝 blockfile 与 schema"></figure>

## 一句话职责

`MetadataSegmentWriter` 把物化日志里的元数据按值类型分派到 string/bool/f32/u32 四个 `MetadataIndexWriter`，外加全文与稀疏索引，用 `set_metadata`/`delete_metadata` 在内存位图里增删 offset id；schema 决定哪些 key 建索引，`commit` 把 writer 转成 flusher，读侧由 `MetadataSegmentReaderShard` 按 key 取回位图。

## 机制是什么

### 元数据不是一张表，是四棵倒排索引

`MetadataSegmentWriterShard<'me>` 的字段里没有「key → value」的通用表，而是 `fts_index_writer: Option<FtsIndexWriter>`、四个 `Option<MetadataIndexWriter<'me>>`（string/bool/f32/u32）、`sparse_index_writers: HashMap<String, SparseIndexWriter<'me>>`、`legacy_sparse_index_writer: Option<SparseIndexWriter<'me>>`、`id: SegmentUuid`。每个 typed writer 内部维护 `HashMap<key, RoaringBitmap>`，其中 key 是元数据的值（字符串、整数、浮点、布尔），位图里装的是拥有这个值的记录 offset id。

`MetadataIndexWriter` 定义在 `rust/index/src/metadata/types.rs`，是四变体枚举：`StringMetadataIndexWriter`、`U32MetadataIndexWriter`、`F32MetadataIndexWriter`、`BoolMetadataIndexWriter`。每个变体持有 `BlockfileWriter`、可选的 `MetadataIndexReader<'me>`、以及一个 `Arc<tokio::sync::Mutex<HashMap<..., RoaringBitmap>>>`。`Option<MetadataIndexReader>` 的存在是为了「更新需要读后写」——blockfile 本身没有读后写语义，旧的位 map 从 reader 里读出来放进内存缓存，新的增删都发生在缓存里。

注释解释了为什么用 `Arc<Mutex<HashMap>>` 而不是直接写 blockfile：其一，位图不能增量写，必须先攒完整再一次性 `write_to_blockfile`；其二，`KeyWrapper` 不实现 `Hash`/`Eq`，不能当 HashMap 的 key 存泛型位图；其三，理想做法是让 key 知道如何把自己写进 store（Arrow 模式），但当前先用枚举分派把事办成。这是典型的「工程妥协但写清理由」。

### f32 用 Vec，因为浮点数不能哈希

四个变体里 f32 是异类：它的缓存类型是 `HashMap<String, Vec<(f32, RoaringBitmap)>>`。注释说明 `f32` 不实现 `Eq`/`Hash`（NaN 让 Eq 很难定义），所以用线性扫描的 Vec 代替 HashMap。注释还给了复杂度上的辩护：「线性扫描可以接受，因为最多 2^16 个值，期望情况远小于此」。这是一条明确的规模边界——如果一个 key 有超过几万个不同浮点值，这个设计会退化。

### schema 是索引开关，不是元数据本身

`MetadataSegmentWriter::from_segment` 接收 `schema: Option<&Schema>` 并传给每个 shard。`apply_materialized_log_chunk` 里每处理一条元数据，都先调 `schema.ensure_key_from_metadata(key, value_type)` 与 `schema.is_metadata_type_index_enabled(key, value_type)`：前者在 schema 里补出 key 的类型声明（返回是否修改了 schema），后者决定这个 key 的这个值类型要不要建索引。

`UpdateExisting` 分支有一段四象限注释，把 schema 发挥作用的方式写得很清楚：旧值与新值是否建索引组合出四种情况——都不建则跳过；只旧建则删旧；只新建则写新；都建则调 `update_metadata`。`schema_modified` 标志最后通过 `Option<Schema>` 返回给上层，由 worker 决定要不要把新 schema 写回集合配置。**schema 决定「索引形状」，但不会改写数据本身。**

### 全文索引与稀疏索引是两条支线

除了四个 typed 索引，元数据段还管全文检索与稀疏向量检索。`FtsIndexWriter` 是 `Trigram` 与 `TokenBitmap` 两种实现：`Trigram` 用 `NgramTokenizer::new(3, 3, false)` 建三元组索引，写 `<u32, Vec<u32>>` 的 blockfile；`TokenBitmap` 用 `WordAnalyzer::default()` 与 `FullTextBitmapWriter`，写 `<u32, RoaringBitmap>`。选哪种看 `segment.file_path` 里已有哪个 key（fork 时保留原算法），新集合则看 `schema.is_token_bitmap_fts_enabled()`，默认走 Trigram。

`sparse_index_writers` 是按元数据 key 分桶的：`HashMap<String, SparseIndexWriter>`，写时 `set_metadata` 遇到 `MetadataValue::SparseVector` 就按 `prefix`（也就是元数据 key）路由到对应 writer。缺 writer 时返回 `MetadataIndexError::MissingSparseWriter`，注释说这是「invariant violation」——启用该 key 的 schema 必须保证 writer 存在。稀疏索引内部还能 fork：`fork_sparse_index_writer` 看 `SPARSE_POSTING` 或 `SPARSE_MAX`+`SPARSE_OFFSET_VALUE` 路径，分别保留 MaxScore 算法或 WAND 算法。

<figure class="wiki-viz" data-viz="chroma-msw-trace" data-kind="trace-path" data-title="一次 year 从 2024 改到 2025 的实际轨迹：走过的类型分派与跳过的空分支"></figure>

## 数据结构长什么样

### 内存里的位图缓存

一次典型写入进入 `set_metadata` 后，先调 `look_up_key_and_populate_uncommitted_rbms(prefix, key)`：按 writer 变体与 `KeyWrapper` 变体匹配，确保 `uncommitted_rbms[prefix][key]` 存在；若不存在，则从 `MetadataIndexReader` 里读出已落盘位图作为初值，没有 reader 或读取失败则给空位图。随后 `set` 持锁取出对应位图，插入 offset id；`delete` 则移除 offset id。

```rust
pub enum MetadataIndexReader<'me> {
    StringMetadataIndexReader(BlockfileReader<'me, &'me str, RoaringBitmap>),
    U32MetadataIndexReader(BlockfileReader<'me, u32, RoaringBitmap>),
    F32MetadataIndexReader(BlockfileReader<'me, f32, RoaringBitmap>),
    BoolMetadataIndexReader(BlockfileReader<'me, bool, RoaringBitmap>),
}
```

读侧与写侧一一对应：四个 reader 变体各读一种 key 类型的位图。`get(prefix, key)` 把 offset id 位图取回来，`MetadataSegmentReaderShard` 再用它做交集、并集运算来回答「哪些记录满足 `lang == "zh" AND year > 2020`」这类条件。reader 的四个字段都是 `Option`——schema 没给某个 key 类型建索引时，对应 reader 为 `None`，查询直接得到空结果，而不是报错。

位图里存的是 offset id（u32），不是用户 id。这是元数据段与记录段之间唯一的连接点：元数据索引回答「哪些 offset id 满足条件」，记录段再用 `id_to_data` 与 `id_to_user_id` 把这些编号翻译成真正的文档与用户 id。这个分工解释了为什么三类段能独立写入——它们在 offset id 这个编号空间上对齐，但谁也不持有别人的数据。一个 offset id 在元数据位图里出现的次数，取决于该记录有多少个启用索引的 key；在记录段里它只有一条 `id_to_data` 记录。

### 数组值被 explode 成多条

`set_metadata` 对 `StringArray`、`IntArray`、`FloatArray`、`BoolArray` 四个数组变体不做整体存储，而是forEach 元素调一次 typed writer 的 `set(prefix, element, offset_id)`。`Int` 强转 `u32`、`Float` 强转 `f32`——数组元素也走强转。这意味着 `tags: ["a", "b"]` 会产生两条倒排项：`"a" → {offset_id}`、`"b" → {offset_id}`。删除时同样 explode 成多条 `delete`。这个设计让 `CONTAINS` 查询变成一次位图查找，代价是数组长度直接影响 mutation 次数。

从存储布局看，每个 typed 索引都是「逻辑 key 前缀 → 值 → offset 位图」的两级结构。`prefix` 是元数据字段名（如 `year`、`lang`），值才是 blockfile 里的物理 key。同一个字段 `year` 下，2024 与 2025 是两个独立的 blockfile 条目，各挂一个 `RoaringBitmap`；不同字段通过 prefix 隔离，即使值相同（比如 `year: 2024` 与 `count: 2024`）也不会混进同一张位图。这就是「按 key 查找」的物理含义：先按字段前缀定位索引族，再按值定位位图。f32 那一路因为不能哈希，Vec 是线性扫描的键值对，但逻辑结构一样——前缀下每个浮点值对应一张位图。

### 读侧 shard 的字段清单

`MetadataSegmentReaderShard<'me>` 的字段是 `fts_index_reader: Option<FtsIndexReader<'me>>`、`string_metadata_index_reader`、`bool_metadata_index_reader`、`f32_metadata_index_reader`、`u32_metadata_index_reader`（四个 `Option<MetadataIndexReader<'me>>`）、`sparse_index_readers: HashMap<String, SparseIndexReader<'me>>`、`legacy_sparse_index_reader: Option<SparseIndexReader<'me>>`。`from_segment` 用 `tokio::join!` 并发加载六个 reader，再按「token bitmap 优先于 trigram」的规则构造 fts reader——如果 `FULL_TEXT_TOKEN` 路径存在就用 `WordAnalyzer` + `FullTextBitmapReader`，否则用 `NgramTokenizer::new(3, 3, false)` + `FullTextIndexReader`。稀疏索引 reader 则按 key 逐个构造：`load_sparse_index_reader` 对某个 key 先试 posting 路径，存在就建 MaxScore reader；否则试 max + offset-value 两条路径，都在才建 WAND reader；都不在返回 None。legacy 匿名索引用同样逻辑但走裸 `SPARSE_*` 键，作为尚未迁移集合的回退分支。

<figure class="wiki-viz" data-viz="chroma-msw-array" data-kind="array-segments" data-title="四个 typed 索引与全文/稀疏索引的分段布局：每个 key  prefixed 一段位图，偏移按 offset id 排列"></figure>

## 怎么实现的

### 第一步：from_segment 按已有路径决定 fork 还是新建

`MetadataSegmentWriterShard::from_segment` 先检查 `segment.r#type != BlockfileMetadata`。接着确定 `prefix_path`：若 `segment.file_path` 非空，从第一个值里 `extract_prefix_and_id` 取前缀；否则 `segment.construct_prefix_path(tenant, database_id)` 生成新前缀。源码注释坦言「all collections in the fork tree share the same prefix」是临时的不理想行为。

FTS 索引走三路分支：`FULL_TEXT_TOKEN` 存在则 fork TokenBitmap，`FULL_TEXT_PLS` 存在则 fork Trigram，都不存在则按 schema 决定新建哪种。四个 typed writer 与 sparse writer 同样：有旧路径就 `.fork(uuid)` 并 `.ordered_mutations()`，没有就新建。cmek 通过 `with_cmek` 传到每个 writer——加密是逐 blockfile 的配置。

### 第二步：按操作类型分派元数据变更

`apply_materialized_log_chunk` 按 shard 并发应用，并把每个 shard 返回的 `Option<Schema>` 用 `try_fold` 合并（两个都有则 `Schema::merge`）。每条记录按 `MaterializedLogOperation` 分派：`AddNew` 把 `get_metadata_to_be_merged()` 里的每个 key 写进对应 typed 索引；`DeleteExisting` 把 `DataRecord.metadata` 里的每个 key 从索引删除；`UpdateExisting` 用 `compute_metadata_delta()` 得到三组差量——`metadata_to_update`、`metadata_to_insert`、`metadata_to_delete`；`OverwriteExisting` 先删旧元数据再写新元数据。

`compute_metadata_delta` 是这里的关键抽象：它把「一条记录的新旧元数据」变成「哪些 key 要更新、哪些要新增、哪些要删除」三张表，正好对应倒排索引的增删语义。没有这一步，更新就得自己比对每个 key。

### 第三步：set_metadata 是类型路由表

`set_metadata(prefix, key: &MetadataValue, offset_id)` 是一个纯 match：`Str` → string writer，`Int(v)` → `v as u32` → u32 writer，`Float(v)` → `v as f32` → f32 writer，`Bool` → bool writer，`SparseVector` → `sparse_index_writers.get(prefix)`，四个数组变体 → explode 后逐元素调用。每个标量分支在 writer 为 `None` 时 `panic!("Invariant violation. String metadata index writer should be set for metadata segment")`——这是硬不变量，不是可恢复错误。稀疏向量分支是唯一返回错误的分支（缺 writer 返回 `MissingSparseWriter`），因为稀疏 key 由 schema 动态启用，确实可能没有对应 writer。

### 第四步：update_metadata 是删旧加写新

```rust
pub(crate) async fn update_metadata(
    &self, key: &str, old_value: &MetadataValue,
    new_value: &MetadataValue, offset_id: u32,
) -> Result<(), MetadataSegmentError> {
    self.delete_metadata(key, old_value, offset_id).await?;
    Ok(self.set_metadata(key, new_value, offset_id).await?)
}
```

一共两行。它的语义是「同一个逻辑 key 的旧值位图去掉该 offset，新值位图加上该 offset」——由于 key 在倒排索引里是值本身，值变化必然表现为「旧 key 减一、新 key 加一」。这就是「更新走新增版本而不是原地改」的最小实现。注意它的调用点被 schema 的四象限判断包裹：只有旧值和新值都建索引时才走 `update_metadata`；否则只删或只写。

### 第五步：finish 与 commit 的刷盘准备

`MetadataSegmentWriterShard::finish` 依次对每个 typed writer 调 `write_to_blockfile()`：这一步把 `Arc<Mutex<HashMap>>` 里攒的位图真正写进 blockfile writer（每个 `(key, rbm)` 一个条目）。源码对每个 writer 的 `take()` 后写回 `Some(writer)`，失败返回 `MetadataSegmentError::BlockfileWriteError`。注意 `finish` 之后 writer 还在，可以继续应用 mutation——这与记录段的 `finish` 语义一致，真正的封段发生在 commit。

`commit(self)` 对 fts（Trigram 或 TokenBitmap）、四个 typed writer、每个 sparse writer 分别 commit，缺任一个返回 `MetadataSegmentError::NoWriter`。`MetadataSegmentFlusherShard::flush` 把各 flusher 刷盘，产出按逻辑键分组的路径 map；`MetadataSegmentFlusher::flush` 跨 shard 合并成 `HashMap<String, Vec<String>>`。f32 的 flusher 用 `flush::<f32, RoaringBitmap>()`，与它的 `Vec<(f32, RoaringBitmap)>` 内存形态相区分——落盘时每个浮点 key 仍是一个独立条目。

### 第六步：从 key 查回 offset id

`MetadataIndexReader::get(prefix, key)` 用 `KeyWrapper` 做类型化查询：string 分支读 `<&str, RoaringBitmap>`，u32 读 `<u32, RoaringBitmap>`，f32 读 `<f32, RoaringBitmap>`，bool 读 `<bool, RoaringBitmap>`。读不到的 key 返回空位图而不是错误——这让「过滤条件里出现了没写过的 key」自然返回空结果集。多条条件之间用位图的与/或/非组合，就能实现复杂的元数据过滤。

### 第七步：为什么更新必须新增而不是原地改

根因是倒排索引的 key 是值。如果 `year` 从 2024 改成 2025，而索引里 `2024 → {1, 2, 3}` 是一个 blockfile 条目，原地改意味着要把 offset id 从 2024 的位图移到 2025 的位图——这等于同时改两个 key 的条目，还要保证读者不会看到「两个都有」或「两个都没有」的中间态。新增版本模型把它变成「对两个 key 各发一条 mutation，commit 后一次性可见」，配合段版本切换，读者永远看到一致的前后状态。这与记录段的「封段后只读」是同一套治理思路在不同数据结构上的体现。

## 一次操作里数据怎么变

一条记录 `offset_id = 7`，元数据从 `{"year": 2024, "lang": "zh"}` 更新为 `{"year": 2025, "lang": "zh"}`，走一次完整链路。

| 步 | 动作 | u32 writer 缓存 | string writer 缓存 | schema |
|---|---|---|---|---|
| 0 | `from_segment` | 从旧 blockfile fork，reader 读出 `2024 → {5,7}` | reader 读出 `"zh" → {7,9}` | 从集合配置加载 |
| 1 | `compute_metadata_delta` | `to_update: year 2024→2025` | 无变化 | `ensure_key_from_metadata` 确认类型 |
| 2 | `delete_metadata` | `2024 → {5}`（移除 7） | 不动 | 只读不改 |
| 3 | `set_metadata` | 新增 `2025 → {7}` | 不动 | `is_metadata_type_index_enabled` 为真 |
| 4 | `finish` | `write_to_blockfile` 写入两个 key | 写入一个 key | — |
| 5 | `commit` | fork 出新 blockfile flusher | flusher 就位 | — |
| 6 | `flush` | 路径写入 `u32_metadata` 键 | 路径写入 `string_metadata` 键 | schema 版本随集合配置推进 |

第 2、3 步是同一次逻辑更新的两面：offset id 7 从 `2024` 位图移到 `2025` 位图，`lang` 的 `"zh"` 位图完全没动。如果这时有读者正在查 `year == 2024`，它读的是旧版本段的 blockfile，仍然看到 `{5, 7}`——新段 commit 并切换版本之后才看到 `{5}`。**一致性靠版本切换，不靠在位图上加锁。**

`year` 被强转成 `u32` 意味着负数年份会溢出成很大的正数；`Float` 走 `as f32` 意味着 f64 精度被截断。这两个边界是类型分栏的直接后果，查询层不会替你修正。

再看一个反例：如果新值与旧值的索引状态不同（比如 schema 在两次写入之间关闭了 `year` 的索引），`UpdateExisting` 的四象限判断就会走另一条路——旧值建索引、新值不建，只调 `delete_metadata`；反过来只调 `set_metadata`。也就是说这次逻辑更新在元数据段里可能只产生一侧的 mutation，而记录段的 `id_to_data` 仍然照常更新。两段看到的「更新」形状不同，但因为都在同一个集合版本下切换，读者看到的元数据和文档仍然一致。这种「不同段对同一逻辑操作有不同物理动作」的现象，是按段分工系统的常态，不是 bug。

最后看一次纯删除。`DeleteExisting` 分支从 `DataRecord.metadata` 取出每个 key 并调 `delete_metadata`，offset id 7 会从所有相关的位图里移除。但删除不会触发 `MAX_OFFSET_ID` 水位变化——记录段的水位只管分配，不管回收。所以元数据位图里被删除的 offset id 不会复用，新记录拿到的是更大的编号。这个「编号只增不减」的性质让位图可以安全地增量更新，不用担心删除后新记录复用旧编号、误进某个历史位图。

## 关键取舍

### 取舍一：按值类型分四棵索引，而不是一张通用表

四种 typed writer 换来对每种值类型最合适的比较方式（字符串哈希、整数哈希、浮点线性、布尔两档），代价是同一个 key 的不同类型会落进不同索引。加上 `as u32`/`as f32` 强转，类型边界成了数据语义的一部分。

### 取舍二：内存位图 + 一次性写回，因为 blockfile 没有读后写

`Arc<Mutex<HashMap>>` 让 set/delete 在内存里累积，`write_to_blockfile` 在 finish 时一次性写下。好处是位图操作快且原子，代价是写入期间内存随 key 数与位图大小增长——大批量更新时这是真实的内存开销。

### 取舍三：schema 只决定索引形状，不存索引数据

`ensure_key_from_metadata` 与 `is_metadata_type_index_enabled` 让集合配置控制哪些 key 建索引。`schema_modified` 返回给上层决定是否持久化新 schema。好处是加索引不必重写已有段，代价是查询一个未启用索引的 key 时只能返回空——这是配置决策，不是数据丢失。

### 取舍四：稀疏索引按 key 分桶，legacy 索引只保留不写

`sparse_index_writers: HashMap<String, SparseIndexWriter>` 让每个稀疏向量元数据 key 有自己的索引；`legacy_sparse_index_writer` 只在 fork 时保留旧匿名索引，不接收新写入。这是协议演进的中间态：兼容老集合，同时把新写入收敛到按 key 的新布局。

## 边界与常见误解

**误解一：以为 `update_metadata` 原地改旧值。** 不是，它先 `delete_metadata(key, old_value, offset_id)` 再 `set_metadata(key, new_value, offset_id)`。倒排索引的 key 是值，值变了必须换 key。

**误解二：以为四个 typed writer 共享一张位图表。** 不共享。每个变体有自己的 `Arc<Mutex<HashMap>>`，f32 那一路甚至是 `Vec<(f32, RoaringBitmap)>`，因为 f32 不能哈希。

**误解三：以为 schema 会被元数据段自己持久化。** 不会。`schema_modified` 只是返回给上层，真正写回集合配置的是 worker 的编排逻辑。元数据段只负责按传入 schema 建索引。

**误解四：以为 `finish()` 之后不能再写。** 可以。`finish` 只是把攒的位图写进 blockfile writer，writer 本身还可继续 set/delete；封段发生在 `commit(self)`。

**误解五：以为 fts 索引固定是 Trigram。** 不是。fork 时保留已有算法，`FULL_TEXT_TOKEN` 路径存在就用 TokenBitmap；新集合看 `schema.is_token_bitmap_fts_enabled()`，默认才走 Trigram。

**误解六：以为查不到 key 会报错。** 不会。`MetadataIndexReader::get` 对缺失 key 返回空 `RoaringBitmap`，让过滤条件自然产出空结果集。

**误解七：以为稀疏向量元数据共用一个索引。** 不是。`sparse_index_writers` 是按元数据 key 分桶的 HashMap，每个 key 有自己的稀疏索引；`legacy_sparse_index_writer` 是旧协议留下的匿名索引，只保留不接收新写入。

**误解八：以为 `write_to_blockfile` 会封段。** 不会。它只是把内存位图刷进 blockfile writer，之后 writer 仍可继续接收 mutation。真正的封段点是 `commit(self)`，与记录段一样。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentWriter` / `MetadataSegmentWriterShard` | 按 shard 并发写入，schema 驱动 |
| `rust/segment/src/blockfile_metadata.rs` | `set_metadata` / `delete_metadata` / `update_metadata` | 类型路由、删旧加写新 |
| `rust/segment/src/blockfile_metadata.rs` | `apply_materialized_log_chunk` | 四种操作分派，schema 四象限判断 |
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentReaderShard` | 按 key 取回位图，fts 与 sparse 分支 |
| `rust/segment/src/blockfile_metadata.rs` | `FtsIndexWriter` / `SparseIndexWriter` | 全文与稀疏索引支线 |
| `rust/index/src/metadata/types.rs` | `MetadataIndexWriter` / `MetadataIndexReader` | 四变体位图缓存与 blockfile 读写 |
| `rust/index/src/metadata/types.rs` | `KeyWrapper` | 类型化 key，f32 不能哈希的根因 |
| `rust/types/src/collection_schema.rs` | `Schema` | `ensure_key_from_metadata` 与索引开关 |
| `rust/blockstore/src/types/writer_options.rs` | `BlockfileWriterOptions` | `fork`、`ordered_mutations`、`with_cmek` |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`MetadataSegmentWriter`、`MetadataIndexWriter` 与 schema 的原始实现。
- [RoaringBitmap 项目主页](https://roaringbitmap.org/)：元数据倒排索引所用的压缩位图结构。
- [Chroma 文档：元数据过滤](https://docs.trychroma.com/docs/collections/metadata)：用户侧元数据过滤与索引配置的说明。

## 与主核 / AI 的关系

主核把元数据存在目录与堆表里，更新走 WAL 与原地页面修改；Chroma 用倒排位图加段版本换来了「过滤只读元数据段」的能力。对照这一页，五条工程启示：

1. **索引的 key 决定更新的形状。** 当 key 是值本身时，更新必然是「旧 key 删、新 key 加」。让 agent 理解这一点，就能解释为什么很多搜索系统的更新本质上都是新增。

2. **没有读后写的存储要用内存缓存补。** blockfile 不支持读后写，Chroma 用 `Arc<Mutex<HashMap>>` 补出读改写语义。给 agent 设计基于不可变存储的更新时，要显式区分「权威数据」与「可丢弃的写缓冲」。

3. **配置决定索引形状，不决定数据内容。** schema 控制哪些 key 建索引，但不改写元数据本身。把「索引策略」与「数据」分开，才能让加索引不必重写历史数据。

4. **类型分栏要标出边界。** `as u32`/`as f32` 与 f32 不能哈希这些细节，都是类型分栏的代价。给 agent 生成这类代码时，要把强转与复杂度边界写成显式约束和测试。

5. **版本切换承担一致性。** 位图更新不加锁，靠新段 commit 后切换版本让读者 atomic 地看到新状态。多结构更新场景下，显式版本凭据比逐结构加锁更简单。
