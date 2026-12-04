---
project: quickwit
feature: doc-mapping-partitioning
title: Doc mapping 建 schema 与分区路由
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-doc-mapper/src/doc_mapping.rs
    symbols: [DocMapping, Mode, ModeType, tag_fields, max_num_partitions]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs
    symbols: [DocMapper, doc_from_json_obj, tag_named_fields, partition_key]
  - path: quickwit/quickwit-config/src/index_config/mod.rs
    symbols: [IndexConfig, IndexingSettings, split_num_docs_target]
  - path: quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs
    symbols: [RoutingExpr, RoutingExprContext, eval_hash]
  - path: quickwit/quickwit-doc-mapper/src/tag_pruning.rs
    symbols: [extract_tags_from_query, TagFilterAst, append_to_tag_set]
---
## 一句话职责

把一份声明式的 doc mapping 编译成 tantivy schema 与查询解析器，同时为每条文档算出一个分区号，让同一 tenant 的数据落进同一批 split、不同 tenant 的 split 不被合并到一起。

## 机制是什么

`DocMapping` 的文档注释只有一句：「Defines how the document of an index should be parsed, tokenized, partitioned, indexed, and stored.」——五个动词就是它的全部职责面。它是配置面（JSON）与 tantivy schema 之间的唯一翻译层。

**未映射字段的处理方式是三选一，默认是 dynamic。** `Mode` 有三个变体 `Lenient`（忽略未映射字段）、`Strict`（报错）、`Dynamic(QuickwitJsonOptions)`（收进一个 JSON 字段）；`ModeType` 是同一三态的无载荷版本，`Mode::from_parts` 还额外守住一条不变量：只有 `ModeType::Dynamic` 才允许带 `dynamic_mapping`，否则 `bail!("`dynamic_mapping` is only allowed with mode=dynamic.")`。`impl Default for Mode` 给的是 `Dynamic(QuickwitJsonOptions::default_dynamic())`。

**`doc_mapping_uid` 是 schema 的身份，不是配置的哈希。** 注释写着「Splits with the same doc mapping UID share the same schema and should use the same doc mapper during indexing and querying.」——它把「能不能合到一起」这件事从「配置长得像不像」变成「UID 是否相等」，于是 `SplitMetadata.doc_mapping_uid` 与 `MergePartition` 的判等键都建立在同一处。

**tag 字段是「低基数字段的取值直接写进 split 元数据」。** `tag_fields` 的注释是「Declares the low cardinality fields for which the values are recorded directly in the splits metadata.」它换来的是规划期的 split 级剪枝：查询里带 `tenant_id:acme` 时，不必打开 split 就能排除掉不含该 tag 的 split。

**分区键是一门小 DSL，产物是一个 u64 哈希。** `partition_key` 的注释是「Expresses via a `mini-DSL` how to route documents to split partitions.」，实现落在 `RoutingExpr`：`new(expr_dsl_str)` 先把 DSL 解析成 `InnerRoutingExpr` 再对整个语法树做哈希，注释给出的理由是「We hash the expression tree here instead of hashing the str, or hash the display of the tree, in order to make the partition id less brittle to a minor change in formatting, or a change in the DSL itself.」；`eval_hash` 对每条文档求值得到 `Partition = u64`。

**哈希是「带盐的 SipHasher + 类型前缀」。** `RoutingExpr` 持有一个 `salted_hasher: SipHasher`；`hash_json_val` 对每种 JSON 类型先写一个类型字节（null=0、bool=1、number=2、string=3、array=4、object=5），字符串与容器还先写长度，注释是「ensuring that the data that is sent to the hasher is unique to the value, so we do not lose injectivity there」。

**分区数有硬上限。** `max_num_partitions` 默认 200（`NonZeroU32::new(200).unwrap()`），注释是「The maximum number of partitions that an indexer can generate.」超限的处理在索引器里，不在 doc mapper 里。

## 怎么实现的

**schema 的构造顺序有讲究。** `TryFrom<DocMapperBuilder> for DocMapper` 里第一件事就是 `schema_builder.add_u64_field(FIELD_PRESENCE_FIELD_NAME, INDEXED)`，并断言 `assert_eq!(field_presence_field, FIELD_PRESENCE_FIELD)` 且 `FIELD_PRESENCE_FIELD = Field::from_field_id(0u32)`——注释写明了理由：「We want the field ID of the field presence field to be 0, so we add it to the schema first.」字段号 0 被固定给 `_field_presence`，之后 `_dynamic`、`_source`、`_document_size` 依次按开关追加。

**三个保留字段各有开关。** `Mode::Dynamic` 才加 `DYNAMIC_FIELD_NAME`；`store_document_size` 才加 `DOCUMENT_SIZE_FIELD_NAME` 为 fast 的 u64；`store_source` 才加 `SOURCE_FIELD_NAME` 为 STORED 的 JSON。三者与 `DocMapping` 上的三个布尔字段一一对应，反向转换 `From<DocMapper> for DocMapperBuilder` 用 `document_size_field.is_some()` / `source_field.is_some()` 还原。

**timestamp 字段被单独校验。** `validate_timestamp_field` 要求：路径不以 `.` 开头也不以 `.` 结尾、能在 field mappings 里找到、类型是 `DateTime`、单值、且必须 `fast`。四条都是 `bail!`，错误信息里带具体字段名。

**解析入口返回「分区 + 文档」二元组。** `doc_from_json_obj` 第一步就是 `let partition: Partition = self.partition_key.eval_hash(&json_obj);`，随后若开了 `store_source` 先把原始 JSON 整体塞进 `source_field`，再按 `mode.mode_type()` 让 `field_mappings.doc_from_json(...)` 逐字段落进 tantivy `Document`。`doc_from_json_bytes` 与 `doc_from_json_str` 只负责 JSON 解析与错误摘要（截前 20 字符加省略号）。

**索引器按分区号分发到不同 split builder。** `IndexerState::get_or_create_indexed_split` 用 `FnvHashMap<u64, IndexedSplitBuilder>` 按 `partition_id` 复用；一旦 `num_splits as u32 >= self.max_num_partitions.get()`，就把剩下所有新分区塞进一个特殊分区 `OTHER_PARTITION_ID = 3264326757911759461u64`（注释「Random partition ID used to gather partitions exceeding the maximum number of partitions.」），并 `warn!("Exceeding max_num_partition")` 一次。这意味着超限不是错误，而是退化成「共享一个 other split」。

**tag 集合在打包期从倒排词典反抽。** `Packager::create_packaged_split` 对每个 tag 字段取 `segment.inverted_index(field)`，再 `try_extract_terms(named_field, &inverted_indexes, MAX_VALUES_PER_TAG_FIELD)`；`MAX_VALUES_PER_TAG_FIELD` 生产值 1000、测试值 6。抽不出来就 `warn!("no field values will be registered in the split metadata")`——注释明说「Returns None may hurt split pruning and affects performance, but it does not affect Quickwit's result validity.」抽到后交给 `append_to_tag_set` 写成 `{field}:{value}`，并额外写 `field_tag(field_name)` 形态的 `{field}!` 标记。

**查询侧的剪枝是同一套 tag 语义的反向读。** `extract_tags_from_query` 把 `QueryAst` 转成 `TagFilterAst`（支持 `Tag`/`And`/`Or`/`Not`/`Uninformative`），`TagFilterAst::evaluate` 对某个 split 的 `tags` 求值。注释里对 `Range` 的处理是刻意留白的：「We could technically add support for range over some quantitive tag value (like we do for timestamps). This is not supported at this point.」

## 关键取舍

**源码事实：** `doc_mapping.rs` 的 `Mode::from_parts` 对 `dynamic_mapping` 的 `bail!`、`max_num_partitions` 默认 200、`tag_fields` 的「low cardinality」定位；`doc_mapper_impl.rs` 里 `FIELD_PRESENCE_FIELD = Field::from_field_id(0u32)` 与「so we add it to the schema first」、`validate_timestamp_field` 的四条 `bail!`、`doc_from_json_obj` 首行的 `eval_hash`；`routing_expression/mod.rs` 的「We hash the expression tree here instead of hashing the str」与 `hash_json_val` 的类型前缀；`indexer.rs` 的 `OTHER_PARTITION_ID` 与「Exceeding max_num_partition」；`packager.rs` 的 `try_extract_terms` 文档「does not affect Quickwit's result validity」；`tag_pruning.rs` 对 `Range` 的「not supported at this point」。

**架构推论：** 把「能合并」定义成 `doc_mapping_uid` 相等，比逐字段比较 schema 更便宜也更安全；代价是任何一次 mapping 变更都得换 UID，旧 split 与新 split 从此分属两个合并域。

**架构推论：** 分区键只产出哈希值而不落业务字段，意味着 split 的可解释性只到「分区号」这一层；排障时需要回头用同一 DSL 对文档重算才能知道它为什么进了这个分区。

**架构推论：** 把 tag 抽成「词典项」而不是「元数据快照」，让 tag 剪枝与倒排共用一份真相，代价是 tag 值必须能映射回字符串（`bytes` 类型被明确禁止，`bail!("tags collection is not allowed on `bytes` fields")`）。

**而有一处主核明显更强：schema 变更的可回滚性。** 主核 `engine/db/` 的目录与表结构变更纳入事务，可以在同一事务里改完元数据与数据布局，失败则整体不可见；Quickwit 改 doc mapping 只能换一个 `doc_mapping_uid` 并让新 split 从空开始，旧 split 仍按旧 schema 存在，查询期要同时兼容两套。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-doc-mapper/src/doc_mapping.rs` | `DocMapping` | 声明式映射：字段、模式、时间戳、tag、分区键 |
| `quickwit/quickwit-doc-mapper/src/doc_mapping.rs` | `Mode` / `ModeType` | lenient / strict / dynamic 三态与 dynamic 选项约束 |
| `quickwit/quickwit-doc-mapper/src/doc_mapping.rs` | `tag_fields` | 低基数取值写进 split 元数据的字段集合 |
| `quickwit/quickwit-doc-mapper/src/doc_mapping.rs` | `max_num_partitions` | 单索引器最多产出的分区数（默认 200） |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `DocMapper` | 编译产物：schema、分区表达式、tokenizer、tag 字段名 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `doc_from_json_obj` | 返回 (分区号, tantivy Document) |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `partition_key` | 分区 DSL 的运行时载体 |
| `quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs` | `RoutingExpr` / `eval_hash` | 语法树哈希 + 对文档求值得到 u64 |
| `quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs` | `RoutingExprContext` | 从 JSON 对象按路径取属性并写进 hasher |
| `quickwit/quickwit-doc-mapper/src/tag_pruning.rs` | `extract_tags_from_query` | 从 AST 抽 tag 过滤树 |
| `quickwit/quickwit-doc-mapper/src/tag_pruning.rs` | `TagFilterAst` | 对 split 的 tag 集合求值 |
| `quickwit/quickwit-doc-mapper/src/tag_pruning.rs` | `append_to_tag_set` | 写入 `{field}:{value}` 与 `{field}!` 标记 |
| `quickwit/quickwit-config/src/index_config/mod.rs` | `IndexConfig` | index_uri + doc_mapping + indexing/ingest/search 设置 |
| `quickwit/quickwit-config/src/index_config/mod.rs` | `split_num_docs_target` | 成熟 split 的文档数目标（默认 1000 万） |

## 参考

- [Quickwit 源码：doc_mapping.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-doc-mapper/src/doc_mapping.rs)
- [Quickwit 源码：routing_expression 模块](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs)
- [Quickwit 索引配置文档](https://quickwit.io/docs/configuration/index-config)
- [Quickwit 的 schemaless 指南](https://quickwit.io/docs/guides/schemaless)

## 与主核 / AI 的关系

Quickwit 的 doc mapping 与主核 `engine/db/` 的类型系统都在定义「一份文档长什么样、怎么落到物理结构上」，但一个面向外部 JSON 的宽松映射，一个面向强类型元组的严格编解码。

**其一，doc mapping vs catalog 表定义。** `DocMapping` 可在运行期以 JSON 形式提交、可带 `dynamic` 模式吞下未声明字段；主核的表定义要过 DDL 与事务，字段类型固定，`json` 模态另有一套溢出机制。

**其二，`doc_mapping_uid` vs schema 版本。** 前者是新旧 split 能否合并的判据，粒度是整份 mapping；主核的 schema 版本按表递增，可以表达「加一列」这种增量演进。

**其三，分区哈希 vs 分区裁剪。** Quickwit 先哈希再按 `partition_id` 分桶，查询期靠 tag 与时间范围剪 split；主核靠统计信息与谓词下推，能表达范围与等值两类裁剪。

**其四，tag 词典抽取 vs 索引统计。** 前者的取值来自倒排词典，超过 1000 个不同值就整体放弃；主核的 `catalog_stats` 记录行数、页数等统计，没有「取值基数超限就放弃」这种退化。

**其五，保留字段号 0 vs 系统列。** Quickwit 把 `_field_presence` 钉在 field id 0，好让 `exists` 查询统一；主核用系统列（如行号）而不是钉死字段号，扩展时不必重排编号。

对 agent 工程的 5 条启示：其一，**给「能不能合并/兼容」定义显式标识符**，`doc_mapping_uid` 比字段级比较更不易错；其二，**哈希要带类型前缀与长度**，`hash_json_val` 的做法能避免 `1` 与 `"1"` 撞到同一个桶；其三，**超限要有确定的退化路径**，`OTHER_PARTITION_ID` 比抛异常更符合「日志不能停」的诉求；其四，**可选优化要能安全放弃**，tag 抽取失败只降性能不影响正确性，这个边界必须在注释里写明；其五，**保留字段号这类约定要立刻断言**，`assert_eq!(field_presence_field, FIELD_PRESENCE_FIELD)` 是最便宜的自检。
