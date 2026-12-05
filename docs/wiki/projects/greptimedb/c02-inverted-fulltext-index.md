---
project: greptimedb
feature: inverted-fulltext-index
title: 倒排与全文索引
page_type: feature
schema_version: 1
refs:
  - path: src/index/src/inverted_index/create.rs
    symbols: [InvertedIndexCreator]
  - path: src/index/src/fulltext_index/create.rs
    symbols: [FulltextIndexCreator]
  - path: src/index/src/fulltext_index/tokenizer.rs
    symbols: [Analyzer, ScriptTokenizer]
  - path: src/mito2/src/sst/index.rs
    symbols: [IndexBuildScheduler, IndexOutput]
  - path: src/index/src/bitmap.rs
    symbols: [Bitmap]
---
## 一句话职责

索引层负责为 SST 里的列值构建**辅助检索结构**：倒排索引把「值 → 行号」的映射建成 FST + bitmap，全文索引把文本切成 token 后再建同样的结构，两者都装进 Puffin 容器随 SST 一起发布。`IndexBuildScheduler` 决定这些构建任务在哪个 worker、按什么优先级、并发几张文件地跑。它不负责主数据扫描（那是 `read/`）、不负责分区路由（那是 `partition/`），也不负责「要不要建索引」的语义判断（那是建表/改表时写进 `ColumnSchema` 的 `IndexType`）。

## 机制是什么

**两个 creator trait 形状几乎对称，但关键差异在 `spill`。** `InvertedIndexCreator` 的方法：`push_with_name(index_name, Option<BytesRef>) -> bool`（等价于 `push_with_name_n(n=1)`）、`push_with_name_n(index_name, value, n) -> bool`、`async fn spill()`、`finish(...)`。返回 `bool` 的语义由 `#[must_use]` 属性说得很硬：**「返回 true 表示缓冲数据已超内存上限，调用方必须在继续 push 之前调 `spill`」**。`push_with_name_n` 的注释还解释了为什么是同步的：「推送是同步的，这样逐行路径不必分配 future」。`FulltextIndexCreator` 则是 `push_text(&mut self, text: &str)`、`async fn finish(puffin_writer, blob_key, put_options) -> u64`、`async fn abort()`、`memory_usage()`——**全文侧把「内存用量」暴露成可读方法，让上层自己判断何时该放弃**。

**`Analyzer` 是 tokenizer + 大小写策略的组合。** 字段只有 `tokenizer: Box<dyn Tokenizer>` 与 `case_sensitive: bool`。`Tokenizer` trait 只有一个方法 `tokenize(text) -> Vec<&str>`；`ScriptTokenizer` 直接转调 `common_base::term_token::tokenize`。`Analyzer` 的文档注释点出一个非平凡的细节：**不区分大小写时，它还会额外输出「整段小写文本」的 token，如果两者可能不同**——注释理由是「这样 `lower(col)` 上的谓词也能探到索引」。`analyze_text_hashes` 更细：ASCII token 在 `buf` 里就地小写（不分配），只有非 ASCII 才走 `to_lowercase` 分配。

**`Bitmap` 是两套位图实现的统一门面。** `enum Bitmap { Roaring(RoaringBitmap), BitVec(BitVec) }`，注释说明「这个枚举在两种格式上提供统一操作，并在跨格式运算时自动处理类型转换」。`BitmapType` 来自 `greptime_proto::v1::index::BitmapType`（protobuf 定义），所以「用哪种位图」是**写进索引元数据、跨语言可见**的持久选择。

**`IndexBuildScheduler` 是 worker 级的索引构建管理器。** 字段是 `scheduler: SchedulerRef`、`region_status: HashMap<RegionId, IndexBuildStatus>`、`files_limit: usize`（注释：「本 worker 上允许并发建索引的文件数上限」）。`IndexBuildStatus` 含 `building_files: HashSet`、`pending_tasks: PendingIndexBuilds`、`retiring: bool`，其中 `pending_tasks` 的注释是**「每个 SST 最多保留一个合并后的待办任务」**——同一文件被多次请求建索引时只跑一次。

**`Indexer` 是「一次索引构建的执行体」。** 字段包括 `file_id`、`region_id`、`physical_region_id`、`index_version`、`puffin_manager`、`write_cache_enabled`、`creators: Vec<ActiveIndex>`、`extension_memory_limit: Option<usize>`（注释：「所有注入 creator 共享的保留内存上限」）、`dense_pk_decoder`、`intermediate_manager`、`failure: Option<Arc<Error>>`、`discarded: Vec<kind::IndexKind>`。`check_success()` 的注释是关键：「即使存活的 creator 产出了部分结果，也要把失败报出来」；`discarded()` 的注释：「因为内存预算超限而被有意丢弃的索引类型」。

**`IndexOutput` 是发布回执**：`file_size`、`version`、`entries: Vec<CompletedEntry>`，注释强调**「只有在包裹它的 Puffin 文件写完之后才发布」**。它提供 `build_available_indexes()`（去重排序后映射成 `IndexTypes`）与 `build_indexes()`（聚成 `BTreeMap<ColumnId, ColumnIndexMetadata>`，并对 `FulltextIndex` 额外带上 `fulltext_bloom_version`）。

## 怎么实现的

**倒排索引的构建是「按段排序 + 溢出到中间文件 + 归并」三步。** `SortIndexCreator` 的字段把这条流水线摊开：`sorter_factory: SorterFactory`（「产出与某个索引名和段行数关联的 `Sorter` 实例的工厂」）、`sorters: HashMap<IndexName, Box<dyn Sorter>>`（索引名 → 排序器）、`segment_row_count: NonZeroUsize`（每段行数，用来产出排序器）、`pending_spills: Vec<IndexName>`（**「已经要求溢出缓冲区的那些索引」**）。它的 `push_with_name_n` 有一个不平凡的语义：索引不存在时**即使 `n == 0` 也新建一个**，注释说明「调用方可以借这个行为创建没有数据的索引」——这样「建空索引」和「写数据」共用同一条路径。若 `sorter.push_n(value, n)` 返回 true，就把索引名压进 `pending_spills` 并向上返回 true；`spill()` 则遍历 `std::mem::take` 出的待溢出列表逐个落盘。

**全文索引有两条实现路线。** `TantivyFulltextIndexCreator` 用 Tantivy：常量 `TEXT_FIELD_NAME = "greptime_fulltext_text"` 与 `ROWID_FIELD_NAME = "greptime_fulltext_rowid"`，schema 用 `TEXT` + `STORED`，索引策略用 `NoMergePolicy`（**不让 Tantivy 自己合并段**，因为合并由 GreptimeDB 的压缩决定），存储压缩用 `ZstdCompressor`，最后写进 Puffin 的 `blob_key`。它的字段里有两处防错的痕迹：`finishing: Option<JoinHandle<Result<()>>>` 的注释是「跨 await 保留，这样 abort 能 join 一个被取消的 finish 操作」；`directory: Arc<TempIndexDirectory>` 的注释是「与阻塞工作共享，这样取消时不会 unlink 一个活跃的索引」，而 `TempIndexDirectory` 的类注释是「拥有一个空临时目录，绝不拥有已存在的索引」——**用「只认自己刚建的空目录」来避免删除别人的数据**。另一条路线是 `BloomFilterFulltextIndexCreator`，用 bloom filter 替代倒排，代价是不支持短语匹配、收益是极小。

**全文分析器会额外产出一套小写 token。** `Analyzer::analyze_text_hashes` 先算 `irregular_lowercased_text(text)` 的 token 哈希（`unwrap_or_default()`，即不可小写时为空），再算原文 token 的哈希；注释说明只有「不区分大小写的非 ASCII token」会在 `to_lowercase` 里分配，ASCII token 在 `buf` 里就地小写。这让 `lower(col)` 谓词也能探到索引。

**位图有两套，且格式进 protobuf。** `Bitmap` 的 `Roaring(RoaringBitmap)` 与 `BitVec(BitVec)` 分支，`new_roaring()` / `new_bitvec()` / `full_bitvec(size)` / `full_roaring(size)` 四个构造器暗示了两种极端情形（全空、全选）都要能被廉价表示；`count_ones()` 在两种表示上分别走 `bitvec.count_ones()` 与 `roaring.len()`。`BitmapType` 从 `greptime_proto::v1::index` 重导出，所以「这批 bitmap 用哪种编码」是写进索引 footer、跨语言可读的。

**构建调度按 worker 划分，每个 SST 只保留一个待办。** `IndexBuildScheduler::new(scheduler, files_limit)` 里 `files_limit` 的注释是「本 worker 上允许并发建索引的文件数上限」；`IndexBuildStatus.pending_tasks` 的注释是「每个 SST 至多保留一个合并后的待办任务」。`schedule_build` 与 `schedule_retry` 都走 `schedule_build_inner(...)`，后者多一个 `true`——注释说明「重试在它前一个任务释放活跃槽位之前就被排队」，避免并发度出现空窗。`retire(err)` 会把 `retiring` 置成 `!building_files.is_empty()` 并对全部待办调 `on_failure`。

**索引构建的产物要等容器写完才发布。** `Indexer` 的 `finish` 走 `indexer.finish().await`，而 `IndexOutput` 的三个字段（`file_size`、`version`、`entries`）在**包裹它的 Puffin 文件写完之后**才可用；`build_available_indexes()` 把 `entries` 的 kind 去重 + `sort_unstable` 后再映射成 `IndexTypes`，`build_indexes()` 聚成 `BTreeMap<ColumnId, ColumnIndexMetadata>` 并对全文索引额外带上 `fulltext_bloom_version`（取不到就报错返回）。

## 关键取舍

**源码事实：** `push_with_name_n` 用 `#[must_use = "a true result requires calling spill before pushing more"]` 把「超限必须 spill」写成编译期提醒，且 `push_n` 是同步的（注释：「这样逐行路径不必分配 future」）；`Analyzer` 在非大小写敏感时会额外输出整段小写文本的 token；`BitmapType` 来自 protobuf 而不是 Rust 枚举；`IndexBuildScheduler` 的 `pending_tasks` 对每个 SST 只保留一个合并任务；`IndexBuildType::priority()` 让 `Manual` 高于 `SchemaChange` 高于 `Flush` 高于 `Compact`；`IndexOutput` 的注释要求「Puffin 文件写完之后才发布」；`Indexer` 保留 `discarded` 记录被内存预算丢弃的索引类型。

**架构推论：**
- **「超限」用返回值表达，而不是用错误。** `push_with_name_n -> bool` 让写者在逐行热路径上不需要处理 `Result`，只在真正超限时收到一个「请 spill」的信号。把背压设计成返回值而不是异常，是**让热路径零分配的关键**。
- **`#[must_use]` 在这里充当契约，而不是 lint 洁癖。** 忽略这个返回值 = 内存无限增长，编译器会提醒。Rust 里用类型/属性承载语义，比注释可靠。
- **全文索引的「大小写不敏感」不是简单 lower。** 额外索引整段小写文本的 token，是为了让 `lower(col) = 'x'` 这类谓词能命中索引。**这是「为查询形态反推索引形态」的例子**——索引不只服务列值，还服务谓词表达式。
- **位图格式进 protobuf。** `BitmapType` 在 proto 里，意味着索引文件的格式对跨语言读者是自描述的；代价是加一种位图要改 proto。
- **索引构建的并发度是 per-worker 的 `files_limit`，不是全局。** 每个 worker 管自己的 `region_status`，所以没有跨 worker 的争抢；代价是集群总并发度随 worker 数线性增长，需要上层配 `max_background_index_builds` 兜底。
- **部分成功是允许的，但必须显式上报。** `discarded` + `check_success()` 的组合承认了「内存不够时可以少建一类索引」，但要求把「少建了哪类」写进 `ColumnIndexMetadata`——这样查询侧能知道「这个索引可能不存在」，而不是盲目下推。

**而有一处主核明显更强：** 主核 `engine/db/` 的索引是**与表结构和页布局同生共死的**：`index/btree.c` 的叶子页与数据页在同一个 pager 下、同一套锁顺序里，索引与数据的一致性由同一次事务保证。mito2 的索引是**附属文件**——它在 SST 写完之后由后台任务异步构建，`IndexOutput` 发布之后才写进 manifest 的 `available_indexes`，中间存在一个**「数据可见但索引还没建好」的窗口**。这个窗口是索引/数据不一致的全部来源（所以才有 `IndexBuildType::SchemaChange`、`retrying`、`discarded`、`fulltext_bloom_version` 这一整套补丁）。主核不存在这个窗口，因为索引和数据在同一个写路径里。另一处差距是删除：主核删索引项与删行在同一次遍历里，mito2 删索引要等整个 Puffin 文件随 SST 一起被 `file_purger` 回收。

## 源码落点

- `src/index/src/inverted_index/create.rs` —— `InvertedIndexCreator` 的 `push_with_name` / `push_with_name_n` / `spill` 与两条 `#[must_use]` 契约、同步 push 的注释。
- `src/index/src/inverted_index/create/sort_create.rs` —— `SortIndexCreator`、`NaiveSorter`、`SpillRecordingSorter` 与外部排序落盘。
- `src/index/src/inverted_index/format/` —— `writer/single.rs` 的 FST 封装、`reader/footer.rs` 的 footer、`reader/blob.rs` 的 blob 读取。
- `src/index/src/fulltext_index/create.rs` —— `FulltextIndexCreator` trait 与 `TantivyFulltextIndexCreator` / `BloomFilterFulltextIndexCreator` 两个实现、`ROWID_FIELD_NAME` / `TEXT_FIELD_NAME`。
- `src/index/src/fulltext_index/tokenizer.rs` —— `Tokenizer`、`ScriptTokenizer`、`Analyzer::analyze_text_hashes` 的 ASCII 就地小写与非 ASCII 分配。
- `src/index/src/bitmap.rs` —— `Bitmap` 的 `Roaring` / `BitVec` 双实现与 `BitmapType`。
- `src/mito2/src/sst/index.rs` —— `IndexBuildScheduler` / `IndexBuildStatus` / `Indexer` / `IndexOutput`、`IndexBuildType::priority`、`IndexBuildOutcome`。

## 参考

- [GreptimeDB 官方文档：索引](https://docs.greptime.com/user-guide/manage-data/index)
- [Tantivy 搜索引擎库](https://github.com/quickwit-oss/tantivy)
- [RoaringBitmap 论文与实现](https://github.com/RoaringBitmap/RoaringBitmap)
- [fst：Rust 的有限状态转换器库](https://github.com/BurntSushi/fst)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `index/btree.c` 与 `catalog/`，这一页给出五条 agent 启示：

1. **热路径用返回值表达背压，不用错误。** `push_with_name_n -> bool` + `#[must_use]` 是标准做法。主核的逐行插入路径若每行都要检查一个 `DB_E_*` 错误码，开销与心智负担都会上升；改成「返回一个需要处理的标志位」更轻。
2. **索引必须能被标记为「可能不存在」。** `available_indexes` / `indexes` / `discarded` / `fulltext_bloom_version` 一整套字段都在干这件事。主核的查询优化器若假设「建过索引就一定可用」，在异步构建或部分失败时就会漏数据（不只是慢）。
3. **为查询形态反推索引形态。** `Analyzer` 额外输出小写 token 是显式例子。主核若支持 `lower(col)` 之类表达式谓词，索引侧必须有对应形态，否则谓词永远走全扫。
4. **发布顺序要写进注释：先写完容器，再发布元数据。** `IndexOutput` 的注释就是这条。主核写 WAL 时的「先写数据页，再改元数据页」是同一个道理。
5. **并发上限要分两层：worker 内 `files_limit`、集群级 `max_background_index_builds`。** 只配一层都会失衡。主核若要接后台整理任务，同样需要「每进程上限 + 全局上限」两个旋钮。
