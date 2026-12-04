---
project: tantivy
feature: fastfield-columnar
title: Fast Field 列存与存活位图
page_type: feature
schema_version: 1
refs:
  - path: src/fastfield/writer.rs
    symbols: [FastFieldsWriter, from_schema_and_tokenizer_manager, add_document, serialize]
  - path: src/fastfield/readers.rs
    symbols: [FastFieldReaders, column_opt, u64]
  - path: src/fastfield/alive_bitset.rs
    symbols: [AliveBitSet, is_alive, write_alive_bitset]
---
## 一句话职责

把「按文档号随机取值」实现成一种列式存储（fast field），并把「哪些文档还活着」实现成一张独立的只读位图。

## 机制是什么

**fast field 就是 Lucene 的 DocValues。** ARCHITECTURE.md 直接说：「In Lucene's jargon, fast fields are called DocValues.」它给的取值公式极简：`min_value + fetch_bits(num_bits * doc_id..num_bits * (doc_id+1))`，并解释「This operation just requires one memory fetch.」——一次内存访问就够，因为列是定宽位打包的。

**压缩只有位打包一件，「元数据」也只有两个。** ARCHITECTURE.md：「The only compression applied is bitpacking. The column comes with two meta data. The minimum value in the column and the number of bits per doc.」实际实现已迁到 workspace 里的 `columnar` crate，`FastFieldReaders` 只包一层 `Arc<ColumnarReader>`。

**用途被列举得很具体，且都是「打分/过滤/聚合」而非「取回原文」。** ARCHITECTURE.md 列了三种：拿 fast field 参与排序（如 upvotes 与内置相关性结合）、在收集器里算均值（如房价）、对 docset 做后置过滤。还补了一句：「Aside from integer values, it is also possible to store an actual byte payload.」——为了 learning-to-rank 的特征。

**facet 是一种特殊的 fast field。** ARCHITECTURE.md 明确：「Finally facets are a specific kind of fast field, and the associated source code is in `fastfield/facet_reader.rs`.」

**alive bitset 表示「活着」而不是「被删」。** `SegmentComponent::Delete` 的注释交代了版本历史：「(It was representing deleted docs but changed to represent alive docs from v0.17)」。`AliveBitSet` 持 `num_alive_docs` 与一个 `ReadOnlyBitSet`，`is_alive(doc)` 就是 `bitset.contains(doc)`，`is_deleted(doc)` 是取反。

**它是「段内」语义，不是索引级。** `TermInfo` 的注释也强调「It is segment-local.」，段内的 DocId 才是 `[0, max_doc)`；跨段没有全局文档号，所以 alive bitset 必然按段各一张。

## 怎么实现的

**写入端从 schema 出发一次建好所有列。** `FastFieldsWriter::from_schema_and_tokenizer_manager(schema, tokenizer_manager)` 先 `ColumnarWriter::default()`，再遍历 `schema.fields()`：`if !field_entry.field_type().is_fast() { continue }` 跳过非 fast 字段；`FieldType::TieBreaker` 走 `record_tie_breaker_column` 单独处理。其余字段把名字记进 `fast_field_names[field_id]`，并按类型填三份平行数组：`date_precisions`（日期精度）、`expand_dots`（JSON 点号展开）、`per_field_tokenizer`（Str/JSON 字段的分析器）。

**每个字段的分析器在构造期就解析好，而不是每文档再查表。** `resolve_fast_field_tokenizer` 的文档说明两种语义：「`tokenizer_name` is `None` when no tokenizer was configured (`FAST` flag). A configured tokenizer is always looked up, including the raw tokenizer.」——`None` 表示「原样存值」，`Some(name)` 表示「必须查到」，查不到就 `InvalidArgument`。

**JSON 深度有上限。** `JSON_DEPTH_LIMIT: usize = 20`，注释：「This is mostly to guard us from a stack overflow triggered by malicious input.」——恶意深嵌套 JSON 会让递归爆栈，所以在写入前截断。

**字符串/字节列的编解码器要显式校验。** `fast_field_str_or_bytes_codec` 从 `TextFieldIndexing`/`BytesOptions` 拿 `get_fast_field_codec()`；若 codec 是 `Plain` 但编译时没开 `plain_codec` feature，就直接报错「the plain fast field codec of field \`{field_name}\` requires the \`plain_codec\` feature」。

**写入按文档推进，内存用量可查。** `FastFieldsWriter::add_document(doc)` 逐列把值写进 `ColumnarWriter`，`mem_usage()` 汇总。段写入器 `SegmentWriter` 的 `mem_usage()` 把 `fast_fields.mem_usage()` 与倒排、store 一起算，一起参与「超预算就 flush」的判断。

**序列化时按 DocId 映射重排。** `FastFieldsWriter::serialize` 接收 `Option<&DocIdMapping>`——因为段可以按 `sort_by_field` 重排文档顺序，列存的每一行必须跟着重排，否则「DocId 到值」的对应关系会错。

**读取端是「字段名 → 列名 → 动态列句柄 → 类型化 Column」。** `FastFieldReaders::column_opt<T>(field_name)` 先 `dynamic_column_handle(field_name, T::column_type())`，再 `DynamicColumn: Into<Option<Column<T>>>` 转换。类型不匹配或列不存在都返回 `Ok(None)` 而不是错误——把「没有」与「类型不对」都归为「拿不到」，由调用方用 `u64`/`i64`/`f64`/`bool`/`date`/`ip_addr`/`str`/`bytes` 这些具体方法去拿。

**字段名到列名的解析要处理 JSON 路径。** `resolve_column_name_given_default_field` 的文档举了真实例子：「if the documents look like `{.., \"attributes\": {\"color\": \"red\"}}` and `attributes` is a json fast field, a user could want to run a term aggregation over colors, by referring to the field as `attributes.color`.」实现是 `schema.find_field_with_default(field_name, default_field_opt)` 找最长匹配的 schema 字段，剩下的部分当 JSON 路径，再用 `encode_column_name(field_name, path, expand_dots)` 拼成列键。若字段不是 fast，直接报「Field {field_name:?} is not configured as fast field」。

**alive bitset 的写入与读取都是整块字节。** `write_alive_bitset(bitset, writer)` 只是 `bitset.serialize(writer)`；读取 `AliveBitSet::open(bytes)` 是 `ReadOnlyBitSet::open(bytes)`。`intersect_alive_bitsets(left, right)` 用 `assert_eq!(left.bitset().max_value(), right.bitset().max_value())` 要求两边文档数一致，再 `intersect_bitsets` 求交——合并段时「多个来源段各自有删除集，新段的存活 = 各来源存活映射后的并集/交集」就靠这类原语组合。

**常量路径也提供了，省掉一次查表。** `FieldNormReader::constant` 是同类思路在 fieldnorm 上的体现；fast field 侧靠 `column_first_or_default` 与 `u64_lenient` 系列做「取不到就给默认值」的宽松读取，供聚合使用。

## 关键取舍

**源码事实：** ARCHITECTURE.md 的「The only compression applied is bitpacking」「two meta data」「In Lucene's jargon, fast fields are called DocValues」「facets are a specific kind of fast field」；`src/fastfield/writer.rs` 的 `JSON_DEPTH_LIMIT = 20` 与「guard us from a stack overflow triggered by malicious input」、`resolve_fast_field_tokenizer` 对 `None`/`Some` 的两种语义、`fast_field_str_or_bytes_codec` 对 `plain_codec` feature 的校验、`serialize` 接收 `DocIdMapping`；`src/fastfield/readers.rs` 的 `resolve_column_name_given_default_field` 里 `attributes.color` 的例子与「not configured as fast field」错误；`src/fastfield/alive_bitset.rs` 的 `intersect_alive_bitsets` 前置断言与 `write_alive_bitset` 的「does not call terminate」警告；`src/index/segment_component.rs` 里「changed to represent alive docs from v0.17」。

**架构推论：** 「只有位打包」是一种极端的取舍：放弃通用压缩率，换取「一次内存访问取一个值」的随机访问保证——通用压缩（如 LZ4）会让「取第 N 个值」变成「解压一个块」。

**架构推论：** 列存的物理布局由 `columnar` crate 承担、tantivy 只做 schema 到列的映射，使「列格式」与「搜索引擎」解耦，Quickwit 也能复用同一套列存。

**架构推论：** 读取侧把「列不存在」与「类型不符」统一返回 `None`，是把错误分类的成本转嫁给调用方（用具体类型的 getter 兜底），换 API 面的简短。

**架构推论：** alive bitset 与列存分居两个组件文件，意味着「删除」不改变任何列的物理布局：删除只是把某一位清零，列值仍在原处——这正是「不做原地更新」的代价与红利。

**而有一处主核明显更强：列级统计与删除空间的回收。** 主核 `engine/db/` 的列/索引元数据里带基数、空值数、页数，且有 vacuum 把死元组占用的空间真正还给文件系统；tantivy 的 fast field 没有列级统计（只能靠 `space_usage` 看字节数），alive bitset 清零的文档在段内永远占位，直到一次合并把整段重写——也就是说「删除」不释放空间，只改变可见性。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/fastfield/writer.rs` | `FastFieldsWriter` | 所有 fast field 列的写入器聚合 |
| `src/fastfield/writer.rs` | `from_schema_and_tokenizer_manager` | 按 schema 预建列与每字段分析器 |
| `src/fastfield/writer.rs` | `add_document` | 逐文档写列值 |
| `src/fastfield/writer.rs` | `serialize` | 按 DocId 映射重排后落盘 |
| `src/fastfield/readers.rs` | `FastFieldReaders` | 列存读入口（包 `ColumnarReader`） |
| `src/fastfield/readers.rs` | `column_opt` | 字段名 → 类型化列（拿不到给 None） |
| `src/fastfield/readers.rs` | `u64` | 取 u64 列的便利方法 |
| `src/fastfield/alive_bitset.rs` | `AliveBitSet` | 段内存活位图（存「活」不存「删」） |
| `src/fastfield/alive_bitset.rs` | `is_alive` | 一次位测试判可见性 |
| `src/fastfield/alive_bitset.rs` | `write_alive_bitset` | 位图整体序列化 |

## 参考

- [tantivy 源码：src/fastfield/readers.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/fastfield/readers.rs)
- [tantivy 源码：src/fastfield/alive_bitset.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/fastfield/alive_bitset.rs)
- [tantivy 的 columnar crate](https://github.com/quickwit-oss/tantivy/tree/main/columnar)
- [Lucene 的 DocValues 设计说明](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/DocValues.html)
- [列式存储与位打包压缩综述（Abadi 等）](https://stratos.seas.harvard.edu/files/stratos/files/columnstoresfntdbs.pdf)

## 与主核 / AI 的关系

tantivy 的 fast field 与主核 `engine/db/` 的列/索引结构都在服务「按行号随机取值」，但一个把压缩压到极限（只位打包），一个把存储交给页与缓冲池。

**其一，位打包列 vs 页内元组。** fast field 的列是纯数组，第 N 个值地址可算；主核的堆元组要通过页目录加行内偏移两层才定位。前者的随机读常数更小，后者能承载变长与更新。

**其二，alive bitset vs MVCC 可见性。** 位图是「段级布尔」，一位代表一个文档；主核用 xmin/xmax 与快照判断，语义更精确（同一事务内可见），但每行多 16 字节。

**其三，`columnar` 复用 vs 存储层自持。** tantivy 把列格式抽成独立 crate，让搜索库与 OLAP 复用；主核把列/索引结构做进存储层与 SPI，复用靠模态实现约定。

**其四，`DocIdMapping` 重排 vs 物理顺序即逻辑顺序。** 段写入时可按排序字段重排文档号，列与倒排一起重排；主核要改物理顺序只能重写表或建聚簇索引。

**其五，无列统计 vs 有列统计。** 主核能回答「这列的基数是多少、有多少空值」，规划器据此选索引；tantivy 的 fast field 没有统计，排序/聚合只能靠实际扫。

对 agent 工程的 5 条启示：其一，**压缩方式要服从访问模式**：随机取一个值时，位打包优于块压缩；其二，**把「不存在」与「类型不符」的区分成本想清楚**，统一返回 `None` 很简洁但会掩盖配置错误；其三，**恶意输入要在解析层设硬上限**（`JSON_DEPTH_LIMIT = 20`），别指望递归自然收敛；其四，**删除不释放空间这件事要提前说明**，否则使用者会误以为删了就能省盘；其五，**列格式抽成独立 crate** 是长期收益极高的分层，值得在项目早期就做。
