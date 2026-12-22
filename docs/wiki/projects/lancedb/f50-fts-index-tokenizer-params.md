---
project: lancedb
feature: fts-index-tokenizer-params
title: 全文索引与分词参数：字段类型、块大小与构建期交接
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/index.rs
    symbols: [Index, IndexType]
  - path: rust/lancedb/src/index/scalar.rs
    symbols: [FtsIndexBuilder, InvertedIndexParams, DocumentGranularity, FullTextSearchQuery]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [validate_fts_field, supports_fts_field, supported_fts_data_type]
  - path: rust/lancedb/src/table/create_index.rs
    symbols: [make_index_params, resolve_lance_fts_field_path, test_create_inverted_index, test_execute_async_validates_fts_input_before_starting_job, test_nested_list_fts_uses_deepest_document_coordinates]
  - path: rust/lancedb/src/table.rs
    symbols: [tokenize, tokenize_with_column, tokenize_with_index, FtsToken]
  - path: python/src/index.rs
    symbols: [FtsParams, CodeAnalyzerOptions, extract_index_params]
  - path: python/python/lancedb/index.py
    symbols: [FTS]
---

# 全文索引与分词参数：字段类型、块大小与构建期交接

## 先讲个场景

给一张文档表建全文索引，最直接的做法是调用 `create_index("text", config=FTS())`，但要把中文切好、要支持短语查询、想让代码标识符也能被搜到，就得翻出一串参数：`base_tokenizer`、`with_position`、`block_size`、`stem`、`custom_stop_words`。参数之间的约束并不显眼：块大小只接受两个固定取值，代码分词开关只在代码分析器下有效，模型分词器要求本地存在模型文件。更常见的是把索引建到了错误的列上：往二进制列建全文索引会报出一段让人困惑的类型错误。本页沿着参数对象的字段、字段类型的准入、分词器的构造，以及最终交给 Lance 的序列化，把这些问题串起来。仓库里的 `FtsIndexBuilder` 只是 `lance_index::scalar::InvertedIndexParams` 的重新导出，所以参数的默认值与校验逻辑属于依赖版本；LanceDB 这层做的是类型检查、字段路径解析与 Python 侧的名称转换。理解了哪些事情由本仓决定、哪些交给内核，排查建索引报错时就能判断该先查列定义还是先查参数。

## 一句话职责

`Index::FTS(FtsIndexBuilder)` 是建全文索引的请求。`FtsIndexBuilder` 在 Rust 两侧都使用 `InvertedIndexParams` 这一类型，它描述分词器、词位置、块大小与文档粒度；`validate_fts_field` 先确认字段是文本、字符串列表或 `lance.json` 逻辑字段，再把参数原样交给 Lance 的倒排索引构建器；查询结果与倒排索引的落盘格式由 Lance 决定。

## 机制是什么

### 参数对象来自 Lance，不是 Lancedb 自造

`rust/lancedb/src/index/scalar.rs` 里只有两行与 FTS 相关的导出：`pub use lance_index::scalar::FullTextSearchQuery;` 与 `pub use lance_index::scalar::InvertedIndexParams as FtsIndexBuilder;`。`Index::FTS` 变体注释说它使用 BM25，支持字符串、字符串列表和 `lance.json` 逻辑字段，纯二进制字段不接受；默认 block size 为 128，只支持 128 与 256，256 走实验性的 FTS V3 格式，可能带来不兼容变更。本仓没有实现倒排，也不定义这些默认值。

### 字段类型先过 `validate_fts_field`

`make_index_params` 对 `Index::FTS(fts_opts)` 只做两件事：调用 `validate_fts_field(field)?`，然后 `Ok(Box::new(fts_opts))`。类型校验在 `utils/mod.rs`：若字段的 `data_type().is_binary()` 且不属于 `lance_arrow::json::is_json_field`，直接返回不支持；否则用 `InvertedIndexParams::default().resolved_format_version().index_version()` 构造 `{"format_version": ...}`，调用 `InvertedIndexPlugin.new_training_request`，看它是否接受。失败时 `validate_fts_field` 给出 `Error::Schema` 并附上逻辑类型名，提示字符串、字符串列表与作为 `LargeBinary` 存储的 `lance.json` 字段可用，原生二进制不支持。

### `resolve_lance_fts_field_path` 与文档粒度

FTS 列解析不走普通的 `resolve_index_field`。`prepare_index` 对 `Index::FTS(params)` 调用 `resolve_lance_fts_field_path(dataset.schema(), &opts.columns[0])?` 得到 `ResolvedFtsField`，其中 `list_depth` 统计路径上的列表层数；若 `document_granularity` 是 `ListElement` 而 `list_depth` 为 0，返回 `Error::InputError` 风格的 `InvalidInput`，说明路径没有列表层却要求按列表元素建文档。这个检查发生在 `create_index_async` 之前，所以异步入口拿到作业对象之前就会失败。

### 分词器由字段元数据决定

`Index::FTS` 的注释写得很明确：对于 `lance.json` 字段，Lance 根据字段元数据选择具备 JSON 理解的 tokenizer；查询必须使用 `path,str,value` 三元组，例如 `meta.tag,str,nature` 只匹配 `$.meta.tag` 上等于 nature 的字符串值；普通纯文本查询对 JSON tokenizer 无效，且三元组格式错误在当前 Lance 依赖里可能触发 panic（引用 lance#8812）。创建索引要建在 JSON 列本身，而不是 JSON 子路径；JSON 路径上的标量索引不提供 FTS 的路径范围限定。

### 块大小是一个二值开关

`block_size` 字段决定每个压缩倒排块容纳的文档数，合法值只有 128 与 256，其它值在 Rust 侧 `.block_size(n)` 返回 `Result` 时报错，Python 侧则把错误包成 `ValueError`。256 使用实验性的 FTS V3 存储格式，可能不兼容。`test_create_inverted_index` 以 `block_size(256)` 建索引，读回 `index_version` 为 `Some(3)`、`posting_block_size()` 为 256；而默认 128 走旧格式。

## 数据结构长什么样

### `FtsParams`：参数对象的字段全集

`python/src/index.rs` 定义 `FtsParams` 用 `FromPyObject` 从 Python 的 `FTS` dataclass 逐字段提取：`with_position: bool`、`base_tokenizer: String`、`language: String`、`max_token_length: Option<usize>`、`lower_case: bool`、`stem: Option<bool>`、`remove_stop_words: Option<bool>`、`custom_stop_words: Option<Vec<String>>`、`ascii_folding: bool`、`ngram_min_length: u32`、`ngram_max_length: u32`、`prefix_only: bool`、`block_size: usize`、`memory_limit: Option<u64>`、`num_workers: Option<usize>`、`document_granularity: String`、`analyzer: Option<String>`，以及四个代码分析器开关 `split_identifiers`、`split_on_numerics`、`preserve_original`、`index_operators`，都是 `Option<bool>`。

### Python `FTS` 的默认值

`lancedb/index.py` 的 `@dataclass class FTS` 给出默认：`with_position=False`、`base_tokenizer="simple"`、`language="English"`、`max_token_length=40`、`lower_case=True`、`stem=None`、`remove_stop_words=None`、`ascii_folding=True`、`ngram_min_length=ngram_max_length=3`、`prefix_only=False`、`block_size=128`、`custom_stop_words=None`、`memory_limit=None`、`num_workers=None`、`document_granularity=DocumentGranularity.ROW`、`analyzer=None`，四个代码开关与 `index_operators` 都是 `None`。

### 这些字段里哪些落盘、哪些只影响构建

`memory_limit`（单位 MiB）是本地构建阶段的总内存上限，平均分给各 worker；`num_workers` 是本地构建 worker 数，缺省约为可用 CPU 核的一半、受可用算力限制。docstring 说明二者只在构建期生效，不随索引持久化，也不适用于 Enterprise 远端构建。其余字段会写进索引详情：`test_create_inverted_index` 关闭表后重开读取 `index_details`，反序列化回 `InvertedIndexParams` 后 `posting_block_size()` 仍是 256，`custom_stop_words` 仍是 `["cat"]`。

这些字段大致分三组。第一组决定怎么切词与归一化：基础分词器名称、语言、大小写、最大词长、ASCII 折叠、词干、停用词与自定义停用词，以及 n 元分词的长度区间与前缀选项。第二组决定启用哪个分析器家族：`analyzer` 取文本或代码，四个代码开关只在代码分析器下有效。第三组控制存储与构建：是否保存词位置关系到能否做短语匹配；块大小是两个固定取值之一；文档粒度决定一行文本算一篇还是列表的每个元素算一篇；内存上限与工作线程数只影响本地构建。这些字段都放在同一个配置对象里，没有嵌套子配置，所以 Python 侧用一个扁平的结构体逐个提取即可，Rust 侧则是一个外部 crate 的定义。传入的字段既可能影响索引里保存的数据，也可能只影响构建时的资源使用，排查问题时先分清这一点。值得注意的是，所有字段在 Rust 侧都来自同一个外部类型，本仓的注释与测试只能固定其中的一部分行为，例如默认块大小、合法取值与停用词过滤后的词形，其余字段的含义以依赖版本的文档为准，不能只凭字段名推测。

### 文档粒度与分词候选

在上述分组之外，还有两个与字段形状和构建阶段相关的枚举。`DocumentGranularity` 只有 `ROW` 与 `ListElement` 两项，前者把一行文本视为一篇文档，后者把列表路径上最深一层的每个元素视为一篇文档，查询命中时结果里会用 `_doc_index` 返回该元素在多层列表中的坐标。`base_tokenizer` 的候选名称由 Python 文档列出：按空白与标点切分的简单分词器、只按空白切分的、整段当一个词的、面向源代码的、按字符窗口切片的、基于国际组件库的分词器及其带分隔符切分的变体，以及两个需要模型文件的中文与日文分词家族。选择哪一个直接决定同一段文本切出来的词，进而决定哪些查询能命中。

<figure class="wiki-viz" data-viz="lancedb-fts-params-layout" data-kind="struct-layout" data-title="FtsParams 字段布局与 block_size 的两个合法值"></figure>

## 怎么实现的

### Python 侧的代码分析器：`CodeAnalyzerOptions` 先合一再下发

`extract_index_params` 识别到类名 `FTS` 后，把 `analyzer` 与四个布尔开关装进 `CodeAnalyzerOptions`，再调用 `resolve_base_tokenizer(params.base_tokenizer)`：`analyzer` 为 `None` 或 `"text"` 时，若 `base_tokenizer == "code"` 就报 “requires analyzer='code'”；`analyzer == "code"` 时，要求 `base_tokenizer` 是 `"code"` 或 `"simple"`，否则报错列出实际值；`analyzer` 为其他字符串报 “must be 'text' or 'code'”。接着若最终不走代码分析器，而任一开关为 `Some(true)`，报四个开关都要求 `analyzer='code'`。函数返回最终的 `base_tokenizer`：走代码分析器时统一为 `"code"`，否则原样返回。

这里有个容易踩的细节：`analyzer="text"` 只是让分词器保持文本家族，并不会把显式给出的兼容分词器改回 `"simple"`；docstring 特别强调这一点。而只设 `analyzer="code"` 不设 `split_identifiers` 时，默认 `False`，标识符保持完整不分词；`split_on_numerics` 默认 `True` 与 `preserve_original` 默认 `True` 只有在 `split_identifiers=True` 时才生效；`index_operators` 默认 `False`，索引 `::`、`->`、`!=` 等运算符。

### 逐字段映射到 Lance builder

`resolve_base_tokenizer` 之后，代码用一个 `FtsIndexBuilder::default()` 链式赋值：`base_tokenizer`、`language`（失败时报 “LanceDB does not support the requested language”）、`with_position`、`lower_case`、`max_token_length`、`ascii_folding`、`ngram_min_length`、`ngram_max_length`、`prefix_only`、`custom_stop_words`、`document_granularity`（用 `DocumentGranularity::try_from` 解析字符串，失败转 `ValueError`）。`stem`、`remove_stop_words`、`memory_limit`、`num_workers` 仅在后三者被赋值时设置；代码开关经 `code_options.apply(inner_opts)` 补上；最后 `.block_size(params.block_size)` 报错转 `ValueError`，凡有校验失败都抛给调用方。

### `translate_fts_options`：同一套参数在远端提交时怎么变

`remote/table.rs` 的测试构造了一组 (index_type, 期望 body, Index) 三元组，对 FTS 至少覆盖：默认 `InvertedIndexParams::default()`、`block_size(256)` 期望 `body["block_size"]==256`、`custom_stop_words` 列表原样序列化（保留空格与大小写，期望 `["cat", " cat ", "CAT"]`）、`document_granularity: ListElement` 期望字符串 `"list_element"`、以及 `base_tokenizer("code")` 加 `split_identifiers(true)` 等组合，期望 body 同时含 `stem:false`、`remove_stop_words:false`、`split_on_numerics:false`、`preserve_original:true`、`index_operators:true`。也就是说选项先经 `serde_json::to_value` 转成服务端认识的 JSON 字段名，再放进索引创建请求；服务端如何解释这些字段由远端版本决定。

### 字段验证在异步入口之前

`test_execute_async_validates_fts_input_before_starting_job` 里，同一张含 `id: Int32` 与 `text: Utf8` 的表分别尝试：索引不存在的列 `missing`、对整型列 `id` 建 FTS、对 `text` 使用 `DocumentGranularity::ListElement`。三种输入在 `execute_async().await` 直接返回 `Err`，不会先返回一个作业再失败。由前文可知，第三个失败来自 `prepare_index` 对列表层数的检查，第二个来自 `validate_fts_field`，第一个来自字段路径解析。

### 字段类型与分词器的组合矩阵

`test_create_inverted_index` 还验证了删除与查询：120 行文本在 `cat`、`dog`、`fish` 三词间轮转，`block_size(256)` 加 `custom_stop_words(["cat"])` 后 `tokenize("cat dog", "text_idx")` 只剩 `["dog"]`；对同一查询 `limit(120)` 返回 40 行，恰好是 `dog` 出现的那三分之一；`index_stats` 显示 120 行已索引、未索引 0、`index_type` 为 FTS、`distance_type` 为 `None`。`block_size` 为 256 对应的索引格式版本 3，是倒排物化文件版本，不是 Lance 表版本。

<figure class="wiki-viz" data-viz="lancedb-fts-field-matrix" data-kind="matrix-grid" data-title="字段类型与可用分词器的对应矩阵"></figure>

### 嵌套列表：`list_depth` 与最深坐标

`test_nested_list_fts_uses_deepest_document_coordinates` 用 `List<List<Utf8>>` 构造两行：第 0 行外层两个列表，内层分别是 `["alpha","beta"]` 与 `["gamma","alpha delta"]`；第 1 行外层两个列表，第一个内层为空、第二个是 `["alpha"]`。对 `docs` 以 `DocumentGranularity::ListElement` 建 FTS 后查询 `alpha`，结果里每行带回 `_doc_index: List<UInt32>`，断言命中为 `(0, [0,0])`、`(0, [1,1])`、`(1, [1,0])`，恰好是 alpha 在两层列表中的深度坐标。这解释了 `resolve_lance_fts_field_path` 统计 `list_depth` 的意义：文档粒度是列表元素时，文档坐标由每层列表的位置组成，而不是外层行号。

### `tokenize`：把索引里的分词器在客户端重建

`Table::tokenize(query, index_name)` 先 `list_indices()` 按名字过滤，找不到或重名报 `InvalidInput`，索引类型不是 `IndexType::FTS` 也报错；`tokenize_with_column` 则要求该列恰好一个 FTS 索引。`tokenize_with_index` 取 `index.index_details`，缺失报 “does not include tokenizer details”，把它按 JSON 反序列化成 `InvertedIndexParams`，再用 `tokenize(query, &params)` 在本进程重建 tokenizer 返回 `Vec<FtsToken>`，其中 `text` 字段是处理后词形（会应用过滤如停用词）。对 `jieba/*` 或 `lindera/*` 这类模型分词器，细节文档说模型文件在客户端本地从 `LANCE_LANGUAGE_MODEL_HOME` 重建，远端部署时客户端与服务器文件可能不一致且客户端无法检测，缺失时错误信息会点名分词器与这个环境变量。字符串前缀判断直接看 `index_details` 里的 `base_tokenizer` 字段。

### 参数校验在哪个层次失败

分层看有四处会拒绝：Python 侧 `analyzer` 与开关组合由 `resolve_base_tokenizer` 抛 `ValueError`；`language`、`document_granularity`、`block_size` 由 Lance builder 返回错误后被转成 `ValueError`；Rust 侧 `validate_fts_field` 用训练请求试探类型，失败报 `Schema`；`prepare_index` 检查列表层数，失败报 `InvalidInput`。随后 `make_index_params` 把 builder 原样装箱，交给 `dataset.create_index_builder(...)` 直到 Lance 内部训练。因此“参数填错会在建索引时被拒”是对的，但具体在哪一层拒绝、报什么错类型，取决于错在 Python 构造、列类型还是 JSON 详情。

### 构建与查询之间的性能边界

本仓源码没有实现倒排段的编译、写块、压缩或 BM25 打分。`with_position=False` 的收益只能引用 Python docstring：省索引空间、加快构建，但禁用短语查询。默认值 `base_tokenizer="simple"` 只按空白与标点切分，`language` 只影响词干与停用词，不是开启中文分词的主要途径；中文要选 `icu`、`icu/split`、`jieba/*` 或 `lindera/*`。模型型分词器要求 `LANCE_LANGUAGE_MODEL_HOME` 指向的 `lance/language_models` 下有对应模型。

## 一次操作里数据怎么变

建索引前，表里只有文本列与少量标量列，没有倒排结构。调用 `create_index("text", config=FTS(base_tokenizer="icu/split", with_position=True, block_size=128))` 时，参数对象先被 Python 侧转换成 `FtsIndexBuilder`，经 `prepare_index` 的字段解析与 `validate_fts_field` 类型检查后装箱交给 Lance；Lance 训练分词器、把每篇文档中的词写入倒排表并把块按 128 篇文档聚合，生成索引文件，最终写入描述表。此后 `list_indices()` 能看到 `index_type` 为 FTS、版本、名称（默认 `text_idx`）与 `index_details`（序列化的参数）；`index_stats` 给出已索引与未索引行数。若把 `block_size` 改成 256，描述里版本变成 3，倒排文件按 256 文档一块重排；若再追加新行，未索引计数增加，直到再次优化或重建。查询侧推荐先读 `index_details` 反序列化出的分词器配置，再调用 `tokenize` 核对切出来的词形，这样能把“索引建立成功”与“查询词被切成什么形状”分开验证，避免把分词结果不合预期误判为索引缺失。如果追加数据后搜索仍能命中但延迟上升，多半是未索引行在增长，可用索引统计查看两个计数；统计里的索引类型是全文索引、距离类型为空，因为全文索引不使用距离度量。要改变切词方式必须重建索引：参数在索引生成时已经固化到倒排文件与描述里，事后改配置对象不会被现有索引读取。如果表格里原本已有别的标量索引，新建全文索引不会替换它们，两个索引各自记录自己的已索引行数；只有用同一个名字并开启替换时才会顶掉旧索引，因此为全文索引起一个区别于标量索引的名字有助于读列表时分辨。如果一开始把索引建在不合适的列或分词配置上，正确做法是换参数重新提交并覆盖，新索引生成后旧的文件与描述被替换，之前导入的数据也会按新分词器重新切词，不会出现新旧两套词表交错命中。

<figure class="wiki-viz" data-viz="lancedb-fts-build-scale" data-kind="space-scale" data-title="块大小与倒排占用的量级关系（示意，非实测）"></figure>

## 关键取舍

**块大小 128 与 256。** 块越大，每个压缩倒排块容纳的文档越多；但 256 是实验性的 FTS V3，可能不兼容旧版本，默认 128 更稳。需要短语查询时要开 `with_position`，代价是索引更大、构建更慢。

**分词器决定召回。** `simple` 对英文够用，对中文需要 `icu`、`jieba` 或 `lindera`，对代码要 `analyzer="code"` 并视需要打开 `split_identifiers`；`stem`、`remove_stop_words` 默认在 `code` 与 `ngram` 下为假、其他为真，想要原样检索就要显式关掉。

**字段类型的接受范围。** 文本、字符串列表与 `lance.json` 三者使用同一参数对象，但 JSON 列要按路径三元组查询，纯二进制列不接受。把二进制列误当成 JSON 存储会得到 `Schema` 错误，看到报错里附带的逻辑类型名是排查关键。

## 边界与常见误解

- **“`FtsIndexBuilder` 是 Lancedb 自己定义的结构。”** 它只是 `lance_index::scalar::InvertedIndexParams` 的重命名导出；默认值、`block_size` 的合法取值与构建行为都以 Lance 依赖为准。
- **“往二进制列建全文索引一定会失败。”** 取决于字段元数据：`lance.json` 逻辑字段底层是 `LargeBinary`，LanceDB 允许并选用 JSON 感知的分词器；只有不带该逻辑类型的原始二进制字段会被类型检查拒绝。幂等地用逻辑类型名排查，比只看报错里的物理类型更准确。
- **“把 `language` 设成中文就能分词。”** 源码注释明确说 `language` 用于词干与停用词，不是启用中文分词的主要方式，要换基础分词器为中文方案。
- **“`memory_limit` 与 `num_workers` 会写进索引。”** docstring 说明二者是本地构建期设置，不持久化，对远端 Enterprise 构建不生效。
- **“段文件、分词结果都在这仓库里实现。”** 倒排段格式与打分公式在 Lance 内核，本仓只有参数适配、类型与字段路径检查以及客户端重建分词器的调试入口。把分词选项的默认值当成本仓承诺，升级依赖时容易踩到行为差异，应以版本说明与索引详情的回读为准。

## 源码落点

- [Index 枚举与 FTS 注释](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index.rs)：`Index::FTS`、`IndexType`。
- [FTS 构建器与查询类型导出](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/scalar.rs)：`FtsIndexBuilder`、`InvertedIndexParams`、`DocumentGranularity`、`FullTextSearchQuery`。
- [字段类型准入](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/utils/mod.rs)：`validate_fts_field`、`supports_fts_field`、`supported_fts_data_type`。
- [建索引准备与测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/create_index.rs)：`make_index_params`、`resolve_lance_fts_field_path`、`test_create_inverted_index`、`test_execute_async_validates_fts_input_before_starting_job`、`test_nested_list_fts_uses_deepest_document_coordinates`。
- [客户端分词调试入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：`tokenize`、`tokenize_with_column`、`tokenize_with_index`、`FtsToken`。
- [Python 绑定参数转换](https://github.com/lancedb/lancedb/blob/main/python/src/index.rs)：`FtsParams`、`CodeAnalyzerOptions`、`extract_index_params`。
- [Python FTS 配置文档](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/index.py)：`FTS`。

## 参考

- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)：Rust 与 Python 两侧的 FTS 参数适配与测试。
- [LanceDB 文档](https://lancedb.github.io/lancedb/)：全文检索的公开用法与索引配置说明。
- [全文查询 DSL：Match、Phrase、Boost 与布尔](f51-fts-query-dsl.md)：用同一套索引执行匹配、短语与加权查询。

## 与主核 / AI 的关系

RAG 系统里全文检索常与向量检索并用，关键词命中率高度依赖分词器选择：中文要选 `icu` 或 `jieba`，代码语料打开 `analyzer="code"`，需要短语匹配就开 `with_position`。参数对象是 Lance 的一份配置，LanceDB 只做类型准入与转发，所以升级 Lance 依赖时要复查默认值与实验格式的兼容说明。把字段类型、块大小、分词器三件事分开理解，能解释绝大多数“明明建了索引却搜不到”的问题。
