---
project: milvus
feature: inverted-posting-list
title: 倒排索引：词项到候选行的 Posting 列表
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/scalar/inverted/InvertedIndexReader.cpp
    symbols: [InvertedIndexStorage, InvertedIndexReader, InStorage, ApplyValidityMask, ShouldUseForOpImpl, PatternMatchImpl, PatternQuery, terms_query, range_query]
  - path: internal/core/src/index/scalar/inverted/InvertedIndexBuilder.cpp
    symbols: [InvertedIndexBuilder, InvertedArrayIndexBuilder, AddBatch, AddContiguous, FinishBuilder, TantivyType, CreateEngine, ParseBuildParams]
  - path: internal/core/src/index/scalar/inverted/InvertedIndexArtifact.cpp
    symbols: [InvertedIndexArtifact, SerializeImpl, CreateInvertedIndexDirectory, FILE_NAMES, INDEX_NULL_OFFSET]
  - path: internal/core/thirdparty/tantivy/tantivy-binding/src/index_reader.rs
    symbols: [batch_terms_query, single_term_query, search, terms_query_keyword_strs, range_query_i64, TermSetQuery, TermQuery, RangeQuery, BATCH_THRESHOLD]
  - path: internal/core/thirdparty/tantivy/tantivy-binding/src/docid_collector.rs
    symbols: [DocIdCollector, DocIdChildCollector, collect_block, bitset_wrapper]
---

# 倒排索引：词项到候选行的 Posting 列表

## 先讲个场景

你在一个上亿行的集合上查 `city IN ('Shanghai','Beijing')`，或者对文本列做前缀匹配 `LIKE 'Shang%'`、正则匹配。逐行比较一亿次当然慢，正确做法是预先给每个词项建一张"哪些行包含它"的列表——倒排列表（posting list）。查询时按词项直接取列表、把命中的行号置进位图，全程不碰无关行。这与 f61 的 Sorted 索引是两条路：Sorted 按值排序做二分，适合范围与等值；倒排按词项分桶，适合成员查询、前缀与正则。

Milvus 仓里承担这件事的是 `internal/core/src/index/scalar/inverted/` 下的 `InvertedIndex` 家族，底层引擎是 Tantivy（Rust），本地以 `tantivy-binding` 的 C 绑定接入。它服务的是**标量列**的词项与范围查询（bool、各宽度整数、浮点、字符串）。文本列的分词倒排在另一个家族 `TextIndex` 里，稀疏向量的 Posting 检索在 Knowhere 内核里——本地仓不含 Knowhere 源码，本页不编造稀疏内核的差分编码与跳表。

先纠正清单图规划里两处与源码不符的措辞：其一，"行位差分编码压缩、跳表加速跳跃"发生在 Tantivy 内核（外部 Rust crate，本地只有 binding），milvus 这一层看不到也不实现；其二，"多词项列表求交集、先取最短列表"不是 `InvertedIndex` 的主路径——源码的批量 `In` 是把各词项命中**并集**到位图，按 10000 的阈值在逐个 `TermQuery` 与 `TermSetQuery` 之间切换。本页按真实源码讲，把能证实的机制写透，把内核黑盒明确标出来。

<figure class="wiki-viz" data-viz="milvus-inverted-terms-graph" data-kind="graph-relate" data-title="词项到 Posting 列表的指向：从查询词项到行号位图"></figure>

## 一句话职责

`InvertedIndexBuilder<T>` 把一列标量值逐行喂给 Tantivy 引擎、为每行记住一个可回指的 `doc_id` 并收集 null 行偏移；`InvertedIndexReader<T>` 把 `In`、`Range`、`PatternMatch` 翻译成 `terms_query` / `range_query` / `prefix_query`，经 Tantivy 的 `search` 收集命中文档，再由 `DocIdCollector` 把 Tantivy 内部 doc id 翻译回行号置进位图。

## 机制是什么

### 它是标量索引家族里的一员

`internal/core/src/index/scalar/README.md` 写明：标量索引家族每族各有 Builder、Artifact、Loader、Reader 四件套，族间只通过无状态 helper 与族内模板复用代码，没有跨族的有状态基类。`InvertedIndex` 就是其中一族，和 Sorted、Bitmap、Marisa、FM、Ngram、RTree、Text、Hybrid 并列。它的 Reader 继承 `IScalarPredicateReader<T>`、`IPatternMatchReader`（仅字符串）与 `INullReader`，能力声明由 `Metadata()` 给出：`predicate = true`、`pattern_match` 仅字符串为真、`exact = !nested`，域在嵌套时是 `Element`、否则是 `Row`。

### 支持的类型有明确白名单

`inverted_params::IsSupportedType` 放行 BOOL、INT8/16/32/64、TIMESTAMPTZ、FLOAT、DOUBLE 与字符串类型。构建期 `TantivyType` 把它们映射成 Tantivy 的数据类型：BOOL→Bool、FLOAT/DOUBLE→F64、整数与时间戳→I64、字符串→Keyword。Reader 构造时 `CompatibleReaderType<T>(value_type_)` 再校验一遍接口类型与字段值类型是否相符——构建与打开两道门禁，防止用 `int64_t` 的 reader 去读一个声明为字符串的索引。

### Posting 的key是词项，value是行集合

倒排的核心结构在 Tantivy 内部：每个词项指向一个文档列表。Milvus 通过 `add_data(values, n, offset)` 把值写进去，`offset` 是逻辑行号；Tantivy 给每个文档分配内部 `DocId`。为了让查询结果能回到 Milvus 行号，索引 schema 里带一个 `doc_id` fast field，写每行时把行号记进去（新版用 `user_specified_doc_id`，老版单段用向量下标）。查询命中后 `DocIdCollector::collect_block` 通过 `column.values_for_docs_flatten(docs)` 把内部 doc id 批量换成 Milvus 行号，再由 `bitset_wrapper.batch_set` 一次置位——这就是"从词项拿到候选行"的完整链路。

### 三套写入形态覆盖标量、数组与空值

`AddContiguous` 写连续标量批，字符串要先 `AssignString` 拷成 `std::string` 再写；`AddOneDocument` 写单个值并带 `valid` 标志，用于有 null 的标量列——null 行也写一条"空值"文档并记进 `null_offsets_`，这样 Tantivy 的文档序仍与行号对齐；`AddArrayDocument` / `AddArrayByType` 写数组列的每个元素（INT8/INT16 物理上按 int32 存）。`single_segment` 开关决定走 `add_data_by_single_segment_writer` 还是普通 `add_data`，对应单段与多段两种 Tantivy 版本。

### 查询翻译成 Tantivy 的 query 对象

`InvertedIndexReader<T>::Range` 在 `Equal` 时退化成 `InStorage(storage, 1, &value)`；`NotEqual` 是取反再 `ApplyValidityMask`；大于/小于走 `lower_bound_range_query` / `upper_bound_range_query`，区间走 `range_query`。字符串分支先把 `string_view` 用 `OwnString` 拷成自有 `std::string`（因为 Tantivy 查询是同步调用，借用指针必须转成自有内存）。`PatternMatchImpl` 按 `PatternOp` 分派：`PrefixMatch` 走 `prefix_query`，`RegexMatch` 走 `regex_match_query` + `PartialRegexMatcher` 回调，其余模式转成正则由 `PatternQuery` 处理。

### 批量 In 的阈值切换

Rust 侧 `batch_terms_query` 有个实测阈值 `BATCH_THRESHOLD = 10000`：词项少于它时逐个 `single_term_query`（每次构造一个 `TermQuery` 并 search），把命中并集进同一位图；达到阈值时构造一个 `TermSetQuery` 一次查询。`terms_query_f64` 还额外查一次历史 `-0` term——老版本把 `-0` 与 `+0` 分开持久化，新版本规范化，查询时无论符号都要把两份都覆盖。这条细节说明倒排的语义正确性依赖于版本兼容处理。

### 持久化是段文件加 sidecar

`FinishBuilder` 调 `engine->finish()` 封口后构造 `InvertedIndexArtifact`，它持有一个自有 `LocalDirectory`（`CreateInvertedIndexDirectory` 用 `inverted_XXXXXX` 模板创建）、`null_offsets_` 与 `nested` 标志。`SerializeImpl` 列出目录下所有非目录文件：V3 路径把文件名写进 `FILE_NAMES` meta、把是否有 null 写进 `HAS_NULL`、把 nested 写进 `is_nested`，然后把引擎文件逐个写进 sink，`null_offsets_` 单独写进 `INDEX_NULL_OFFSET` entry。-loader 侧按同样名字读回，校验条目前缀与大小——格式契约集中在 Artifact 与 Loader 两端。

### 加载有 mmap 与内存两条路

`ResolveLoadOptions` 从 `enable_mmap` 与配置解析是否 mmap。mmap 时 `Index::open_in_dir`，否则 `open_in_dir_in_ram` 把每个 Tantivy 段文件读进 RAM 目录。`IndexReader` 用 `ReloadPolicy::OnCommitWithDelay`（快照路径用 `Manual`）。`PinStorage` 先试 `TryBorrowCell`，借不到就 `PinCells` 触发加载，并断言 storage 的 `count_` / `value_type_` / `nested_` 与索引元数据一致——缓存换入后先对齐身份，再对外服务。

### 能力声明决定能否被选中

`InvertedIndexReader<T>::Caps()` 直接返回 `index_->Metadata().caps`。上一页讲过 `DetermineExecPath` 只看这份声明选 reader：谓词查走 Predicate、模式匹配查走 PatternMatch（只有字符串实例为真）、嵌套索引的 `exact = false` 意味着它只给候选集，表达式必须接受 refine 才能用。声明与实际继承的接口必须一致，否则选中的 reader 会在执行期缺少对应方法。

<figure class="wiki-viz" data-viz="milvus-inverted-posting-layout" data-kind="array-segments" data-title="倒排索引的持久化段布局：引擎文件、空值 sidecar 与元数据"></figure>

## 数据结构长什么样

### InvertedIndexStorage 持有一份已装载的段

它是 reader 共享的存储：`directory_`（mmap 时持有 `LocalDirectory`，保证映射文件在 reader 生命周期内存活）、`engine_`（`TantivyIndexWrapper`）、`null_offsets_`（不可变的 null 行偏移）、`valid_bitmap_`（打开时一次性物化的有效性位图）、`value_type_` / `nested_` / `mmap_` 标志、`engine_bytes_` / `engine_path_bytes_` 记账字段与 `count_`。引擎比目录 owner 先析构，映射文件才能活到 reader 全部结束——注释明确这条顺序。

### null 行不重复物化偏移向量

`null_offsets` 只在打开时扫一遍：验证每个偏移严格递增、非嵌套时小于 `count_`，然后把位图全置 1 再逐 null 偏移 reset。`all_valid_` 为真时不分配位图（非空列或嵌套元素域）。注释给了实测依据：`IsNull`/`IsNotNull`/`NotIn` 在倒排工作负载上占查询集群 CPU 的 13.2%，所以把偏移向量在打开时转成一张现成位图，而不是每次查询重放。偏移向量本身不保留，避免每 null 行重复占 8 字节。

### 一份具体的写入例子

标量列 `city = ['sh','bj','sh',null,'gz']`（行 0..4）：builder 逐行写文档，行 0/1/2/4 写 Keyword `sh/bj/sh/gz` 并带 doc_id=0/1/2/4，行 3 是 null，写一条空值文档、doc_id=3，并把 3 记进 `null_offsets_`。Tantivy 内部建立词项 `bj→[1]`、`gz→[4]`、`sh→[0,2]` 的 posting，另存 `doc_id` fast field。查询 `city IN ('sh','gz')`：两次 `single_term_query` 命中内部 doc id {0,2} 与 {4}，`DocIdCollector` 换成行号后置位，得 `[1,0,0,0,1]`；`city='sh'` 得 `[1,0,1,0,0]`，null 行 3 始终是 0。

### Artifact 的文件清单

`InvertedIndexArtifact` 序列化时，V3 写 `FILE_NAMES`（引擎文件名的 JSON 数组）、`HAS_NULL`、`is_nested` 三个 meta，再写引擎文件与可选的 `INDEX_NULL_OFFSET`。Loader 按 `FILE_NAMES` 逐个定位文件、按 `INDEX_NULL_OFFSET` 读回偏移向量。老版本 2.5.0/2.5.1 无条件写 `index_null_offset`，Loader 要兼容这段历史——这是源码注释里专门标注的版本差异。

### 请求 reader 的懒 pin

`InvertedIndexReader` 与 f61 的 Sorted 一样用 `std::once_flag`：第一次查询或 `Prefetch` 才 `PinStorage`。索引本体可以是常驻 storage，也可以是 `CacheSlot` 里的 cell；多个并发请求共享同一个索引版本，各自持有自己的 pin。`CellByteSize()` 把 `MemoryUsage()`（wrapper 大小、路径字符串、有效性位图、目录堆字节，非 mmap 时加引擎字节）与 mmap 文件字节分开上报，缓存层据此决定换入换出。

### 查询用的 term 只带 Basic 记录

`single_term_query` 与 `term_query_keyword` 都用 `TermQuery::new(term, IndexRecordOption::Basic)`——Basic 只记录词项与文档，不带位置。这正是等值/成员查询需要的粒度：`DocIdCollector` 只要行号不要位置。短语查询需要位置信息，走的是另一个 `TextIndex` 家族，不复用这条 reader。字符串 term 用 `Term::from_field_text`，布尔/整数/浮点各有 `from_field_*` 构造函数，类型在构建期由 `TantivyType` 决定。

### term 流的遍历形态

`regex_match_query` 展示了最贴近 posting 的源码动作：它遍历 `searcher.segment_readers()`，对每个段取 `inverted_index(self.field)` 的 `terms()` 词典流，`stream.advance()` 逐个取 term，用回调 `matcher(ctx, term.as_ptr(), term.len())` 判断是否匹配；匹配项再 `read_block_postings_from_terminfo(term_info, Basic)` 读出块 posting，`docs()` 拿文档数组、`advance()` 推进块。若段里有 `doc_id` fast field 就把 doc 换成行号再 `batch_set`，否则直接把 doc 当行号（老单段）。这是本仓能看到的最接近"词项→列表"的结构，可惜它只用于正则匹配路径。

### 前缀查询是正则的包装

`prefix_query_keyword` 并不调用专门的 prefix API：它先 `regex::escape(prefix)` 把前缀里的元字符转义，再拼上 `"(.|\n)*"` 形成正则，交给 `regex_query`。`RegexQuery::from_pattern` 构造查询后 `search`。也就是说前缀匹配在 Tantivy 侧统一走正则引擎——这解释了为什么 `ShouldUseForOpImpl` 只放行 Match/PrefixMatch 两种"能高效转正则"的操作，其余交给上层 refine。

### 零与版本兼容藏在 term 构造里

`f64_lower_bound` / `f64_upper_bound` 对 `0.0` 做特殊处理：老 V5 把 `-0` 与 `+0` 分开持久化，`legacy_negative_zero_term` 保留原始字节供查询旧段；V7 规范化新构造的零 term。`terms_query_f64` 因此无论查询零的符号都会额外查一次历史 term。这类兼容在 term 构造层完成，reader 上层完全无感。

### 快照与在线读的 reload 策略

`from_index` 用 `ReloadPolicy::OnCommitWithDelay`，`from_index_snapshot` 用 `ReloadPolicy::Manual`——前者跟随 Tantivy 提交延迟重载，后者冻结快照供一致性读。`load(path, load_in_mmap, ...)` 按配置选 `Index::open_in_dir` 或 `open_in_dir_in_ram`。`index_size_bytes` 把所有段的 `num_bytes()` 相加，用于向缓存层上报引擎占用的字节数。

## 怎么实现的

### 第一步：解析构建参数

`ParseBuildParams` 读 `field_id`、`field_type`、`nested`、`local_dir`、`value_type`、`array_element_type` 与两个版本号。它校验标量/数组/JSON 三种输入形态的字段类型与元素类型一致性，任一冲突抛 `DataTypeInvalid`；`IsSupportedType` 挡住不支持的值类型；`SCALAR_INDEX_ENGINE_VERSION` 与 `TANTIVY_INDEX_VERSION` 决定用最小还是最新版本，`single_segment` 只在最小版本下允许。参数在构造引擎前一次校验完。

### 第二步：创建引擎与目录

`InvertedIndexBuilder` 构造时 `CreateInvertedIndexDirectory(local_dir)` 建自有临时目录，`CreateEngine` 据 `TantivyType(value_type)` 建 `TantivyIndexWrapper`。`kRegistered` 在静态初始化期把 bool/各整数/float/double/string 的 builder 与数组 builder 注册进 `BuilderRegistry` 的 `families::kInverted` 键——注册表让上层按家族名拿到正确的 typed builder，而不必写类型分支。

### 第三步：逐批写文档

`AddBatch` 先断言嵌套输入的 validity 全真（嵌套用摊平的元素坐标，不能有 null 掩码），`CheckAppend` 挡住超过 `uint32_t` 文档上限的批。无 validity 时走 `AddContiguous` 整批写；有 validity 时逐行判断，null 行 push 到 `null_offsets_` 并写空值文档，有效行写值文档。字符串批用一个 `string_scratch` 复用缓冲，避免每行分配。

### 第四步：收口成 Artifact

`Build` 把 engine 与 directory 从 builder 移出，`FinishBuilder` 调 `engine->finish()` 封口、reset 引擎指针，构造 `InvertedIndexArtifact`。至此 builder 借用的输入全部释放，Artifact 只持有自有目录与 null 偏移——符合 README 的"builder 与 Artifact 都不得保留借来的输入"。

### 第五步：序列化与上传

`SerializeImpl` 列目录文件、写 V3 meta、逐个 `WriteEntriesFromLocalFiles`，最后单独写 `INDEX_NULL_OFFSET`。V3 的 `IndexEntryWriter` 路径与老 `FileSink` 路径共用同一段编码（模板 `Output` 参数），只在 `IndexEntryWriter` 分支额外写 meta——两种格式不出现两套实现。

### 第六步：打开与校验

Loader 的 `LoadState` / `FinishPackedState` 物化 Tantivy 文件、打开引擎、读 null sidecar，构造 `InvertedIndexStorage`。构造函数断言引擎非空、偏移不可变、类型匹配、mmap 时有目录 owner，并校验偏移严格递增。`PinStorage` 再比对元数据身份，不一致就抛错，杜绝缓存里换错段。

### 第七步：等值查走 terms_query

`InStorage` 对字符串把每个 `string_view` 用 `OwnString` 拷进 owned 向量，调 `engine_->terms_query(owned.data(), owned.size(), &result)`；其他类型直接传原数组。`result` 是一张 `TargetBitmap(count_)`，Tantivy 把命中写进去。空查询（n=0）直接返回空位图。

### 第八步：范围查按比较符翻译

`Range(value, op)` 把 `Equal`/`NotEqual` 归到 `InStorage` 加取反，其余按 `GreaterThan`/`LessEqual` 等分别调 `lower_bound_range_query` 或 `upper_bound_range_query` 并传 inclusive 标志；`Range(lo, hi, ...)` 调 `range_query`。Rust 侧用 `RangeQuery::new(make_bounds(term, inclusive), Bound::Unbounded / 上界)` 构造，`range_query_f64` 还先拒掉空区间。

### 第九步：批量词项按阈值切换

`batch_terms_query` 少于 10000 个词项时逐个 `single_term_query`（每次一个 `TermQuery` 并 `search`），命中累积进位图；达到阈值改成 `TermSetQuery` 一次搜。`terms_query_keyword_strs` 同样按阈值切。`terms_query_f64` 额外补一次历史 `-0` term——这是版本兼容而非算法选择。

### 第十步：search 把命中换成行号位图

Rust 的 `search` 按 schema 形态选 collector：有 `doc_id` fast field 用 `DocIdCollector`；用户自定义 doc id 用 `MilvusIdCollector`；老单段用 `VecCollector`。`DocIdCollector::collect_block` 用 `column.values_for_docs_flatten(docs)` 批量取回行号，`batch_set` 一次置位。`bitset_wrapper` 无线程安全保证，注释要求查询单线程执行——这是"批量置位"快感的代价。

### 第十一步：模式匹配分派

`ShouldUseForOpImpl` 只放行 `Match` 与 `PrefixMatch`，其余模式交给上层 refine。`PatternMatchImpl` 里 `PrefixMatch` 走 `prefix_query`；`PostfixMatch`/`InnerMatch` 把 pattern 转成 `%...` 正则，`Match` 原样、`RegexMatch` 用 `PartialRegexMatcher` 回调喂给 `regex_match_query`。字符串需用 `PatternMatchReaderAdapter` 继承接口，数值实例不暴露该能力。

### 第十二步：有效性掩码与取反

`NotIn` 先 `InStorage` 取命中、`flip()` 取反，再 `ApplyValidityMask` 与上有效性位图——null 行从头到尾不算命中。`NotEqual` 同理。`all_valid_` 时跳过掩码，省一次位与。取反后再掩有效性这个顺序不能反：先掩后取反会把 null 行错误地算成命中。

<figure class="wiki-viz" data-viz="milvus-inverted-query-state" data-kind="collection-state" data-title="批量词项查询时命中位图的累积状态"></figure>

## 一次操作里数据怎么变

看五行字符串列 `city = ['sh','bj','sh',null,'gz']` 建倒排索引再查 `IN ('sh','gz')`。

**构建**：`ParseBuildParams` 得出 `value_type = VARCHAR`、`nested = false`、`field_name = 字段ID`。`CreateEngine` 建 Keyword 类型 Tantivy 引擎。`AddBatch` 逐行写：行 0 写 `sh`+doc_id=0，行 1 写 `bj`+doc_id=1，行 2 写 `sh`+doc_id=2，行 3 是 null，写空值文档+doc_id=3 并把 3 记进 `null_offsets_`，行 4 写 `gz`+doc_id=4。`finish()` 封口，Artifact 把引擎文件与 `null_offsets_=[3]` 写进段。

**打开**：Loader 读文件、`open_in_dir`（mmap）或 `open_in_dir_in_ram`，构造 `InvertedIndexStorage`。`null_offsets` 校验 3 < count_=5 后把 `valid_bitmap_` 全置 1 再 reset 位 3，得 `[1,1,1,0,1]`，`all_valid_ = false`。`count_ = 5`。

**查询**：`InStorage` 把 `"sh"`、`"gz"` 各拷成 owned string，调 `terms_query`。词项数 2 < 10000，走逐个 `TermQuery`：`sh` 命中内部 doc {0,2}，`gz` 命中内部 doc {4}。`DocIdCollector.collect_block` 把 doc 换成行号 {0,2} 与 {4} 并 `batch_set`，得结果位图 `[1,0,1,0,1]`。

**有效性**：`In` 不额外掩有效性——只有取反操作（`NotIn`/`NotEqual`）才 `ApplyValidityMask`，因为取反会把 null 行翻成 1，必须掩回 0。查 `NotIn('sh')` 时命中 {0,2} 取反得 `[0,1,0,1,1]`，与有效性 `[1,1,1,0,1]` 相与得 `[0,1,0,0,1]`，null 行 3 保持 0。

**范围**：查 `city >= 'sh'`，`Range` 翻译成 `lower_bound_range_query("sh", true)`，Rust 用 `RangeQuery::new(Included(Term("sh")), Unbounded)` 搜出 `sh` 与 `gz` 的文档（Keyword 按字典序），得行 {0,2,4}。`city LIKE 'g%'` 走 `prefix_query("g")`，命中 `gz`，得行 {4}。

**交集边界**：若上层要做 `city='sh' AND status='active'` 这类多列 AND，不是 `InvertedIndex` 内部求交——上层分别拿到两张位图再相与。`batch_terms_query` 是同列多值的并集，清单里"先取最短列表求交"的描述在这条路径上不存在；`BooleanQuery::intersection` 出现在 ngram 的特定路径，不是标量倒排的主流程。

**宽窄影响**：词项少时逐个 `TermQuery` 各有一次 search 开销，词项上万时 `TermSetQuery` 一次搜完但构造 term 集合有固定成本——10000 这个阈值就是两条成本曲线的交点（源码注释说"based on some experiments"）。单个热门词项如 `sh` 的 posting 很长，命中置位成本随命中行数线性增长，但始终不扫无关行。

**版本兼容**：若段是老版本写的，`null_offset` 无条件存在；若查询含 0.0，Rust 侧额外查一次历史 `-0` term，保证新旧段对"零"的查询语义一致。这两处兼容逻辑都在读路径，不改变写路径。

**正则路径的 posting 遍历**：`city LIKE 'g%'` 走 `prefix_query_keyword`，它把 `g` 转义后拼成 `g(.|\n)*` 正则交给 `RegexQuery`；而 `RegexMatch` 路径更底层——`regex_match_query` 直接遍历每个段的 `terms()` 词典流，对匹配 `PartialRegexMatcher` 的 term 用 `read_block_postings_from_terminfo` 读块 posting，逐块 `docs()` 拿文档数组、换算行号后 `batch_set`。这条路径是源码里唯一直接暴露"词项→块 posting"结构的地方，但只服务于正则匹配，不是等值查的实现。

**加载形态**：这个段可用 `open_in_dir`（mmap）或 `open_in_dir_in_ram`（全量入 RAM）打开；在线读用 `ReloadPolicy::OnCommitWithDelay` 跟随提交，快照读用 `Manual` 冻结版本。`index_size_bytes` 把各段 `num_bytes()` 求和，与有效性位图、目录堆字节一起构成缓存层的 `CellByteSize()`——冷段首次查询慢在换入，热段直接命中内存，这条快慢差发生在 `PinStorage` 而不是 query 逻辑里。

## 关键取舍

**Tantivy 内核 vs 自研 posting。** Milvus 把 posting 的差分编码、跳表与段文件全交给 Tantivy，自己只做字段适配与行号回填。收益是复用成熟全文检索内核；代价是压缩细节在仓外，文档不能编造内核实现。

**逐词查询 vs 集合查询。** 批量 `In` 以 10000 为阈值在逐个 `TermQuery` 与 `TermSetQuery` 间切换：小批省构造集合的固定开销，大批省多次 search。阈值来自实验而非理论推导。

**null 写空文档 vs 跳过。** 倒排给 null 行也写一条带 doc_id 的空文档，让文档序与行号对齐；代价是索引里多一批无词项的文档，收益是查询命中能直接按 doc_id Translator 回行号，不必维护稀疏行号表。

**打开时物化位图 vs 每次重放。** null 偏移在打开时转成有效性位图，`all_valid_` 省掉非空列的分配；代价是打开多花一遍扫描，收益是占 CPU 13.2% 的 null 类查询热路径变快。

**取反后再掩有效性。** 顺序固定为命中→取反→有效性掩码，保证 null 行不被误算成命中；代价是每条取反路径都要记得调 `ApplyValidityMask`，成为一条必须守住的编码纪律。

## 边界与常见误解

- **误解一：milvus 自己实现 posting 的差分编码与跳表。** 不是。压缩段布局在 Tantivy 外部 Rust crate 里，本地只有 `tantivy-binding` 的 C 绑定与 `index_reader.rs` / `docid_collector.rs` 等胶水代码；本页不写内核里看不到的机制。
- **误解二：批量多词项查询是求交集。** 不是。`batch_terms_query` 把各词项命中并集进同一位图（同列 IN 语义）；多列 AND 由上层分别取位图再相与。清单"先取最短列表求交"不是这条主路径。
- **误解三：文本分词倒排也在 InvertedIndex 里。** 不。文本列分词与短语倒排在 `TextIndex` 家族；`InvertedIndex` 服务的是标量列的 term/range/prefix/regex，字符串按 Keyword 整体索引，不做分词。
- **误解四：稀疏向量走这个倒排索引。** 不。稀疏向量的 Posting 检索在 Knowhere 内核，本地仓不含其源码；BM25 把文本转成稀疏向量输出，但检索路径不在 `index/scalar/inverted`。
- **误解五：null 行不写进 Tantivy。** 写。null 行写一条空值文档并记进 `null_offsets_`，保证文档序与行号对齐；查询命中靠有效性位图把 null 行排除。
- **误解六：取反查询会自然排除 null 行。** 不会。`flip()` 会把 null 行翻成 1，必须紧接着 `ApplyValidityMask` 掩回 0；顺序反了就出错。
- **误解七：mmap 与内存加载的查询结果不同。** 不。两条路只是段文件驻留位置不同（MmapDirectory vs RamDirectory），命中语义一致；差异体现在首次加载延迟与内存占用。
- **误解八：DocIdCollector 直接把 Tantivy doc id 当行号。** 不是。它读 `doc_id` fast field，用 `values_for_docs_flatten` 把内部 doc id 换成 Milvus 行号再 `batch_set`；老单段无 fast field 时才用向量下标。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/scalar/inverted/InvertedIndexBuilder.cpp` | `AddBatch` / `FinishBuilder` | 逐行写文档、null 偏移收集与封口 |
| `internal/core/src/index/scalar/inverted/InvertedIndexArtifact.cpp` | `SerializeImpl` | 引擎文件清单与 null sidecar 的持久化 |
| `internal/core/src/index/scalar/inverted/InvertedIndexReader.cpp` | `InStorage` / `Range` / `PatternMatchImpl` | 查询翻译成 Tantivy query 与有效性掩码 |
| `internal/core/thirdparty/tantivy/tantivy-binding/src/index_reader.rs` | `batch_terms_query` / `search` | 逐词与集合查询切换、命中收集 |
| `internal/core/thirdparty/tantivy/tantivy-binding/src/docid_collector.rs` | `DocIdCollector` | 内部 doc id 到行号的翻译与置位 |

## 参考

- [Milvus 源码：InvertedIndexReader.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/scalar/inverted/InvertedIndexReader.cpp)：倒排 reader 的查询翻译与有效性处理。
- [Milvus 源码：index_reader.rs](https://github.com/milvus-io/milvus/blob/master/internal/core/thirdparty/tantivy/tantivy-binding/src/index_reader.rs)：Tantivy 绑定的词项/范围查询与批量阈值。
- [Tantivy 文档：倒排索引](https://tantivy-search.github.io/tantivy/)：底层 posting list 与段格式说明。

## 与主核 / AI 的关系

主核（`engine/db/`）的 GIN 倒排与这里的 `InvertedIndex` 同构：都把"词项 → 行集合"做成可快速定位的结构，查询按词项取候选而非全表扫描。

1. **内核边界要诚实。** Milvus 把 posting 压缩交给 Tantivy，文档只写到绑定层能证实的部分；主核的 GIN 自持实现则可写到页级。识别"哪层是黑盒"是写准机制文档的前提。
2. **行号翻译是倒排的落脚点。** `doc_id` fast field + `DocIdCollector` 把 Tantivy 内部 doc id 换回 Milvus 行号，对应主核 GIN 的 TID 回表。
3. **批量阈值是成本曲线交点。** 10000 以下逐个查、以上集合查，对应主核 planner 在多次索引探测与一次位图运算之间的选择。
4. **有效性要在取反后兜底。** 倒排的 null 走"写空文档 + 打开时物化位图 + 取反后掩码"，对应主核 MVCC 可见性对已删元组的最后一道过滤。
5. **不照抄清单措辞。** "差分编码/跳表/交集收缩"在实仓这条路径上不成立；回源码确认再决定怎么写，是把文档写对的唯一办法。
