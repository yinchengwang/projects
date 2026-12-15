---
project: quickwit
feature: docmapper-orchestration
title: DocMapper 总控：一份字段映射如何把 JSON 变成可索引结构
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs
    symbols: [DocMapper, doc_from_json_obj, doc_to_json, query, validate_json_obj, tag_named_fields, schema]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_builder.rs
    symbols: [DocMapperBuilder, try_build]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapping.rs
    symbols: [DocMapping, Mode, ModeType, tag_fields, doc_mapping_uid]
  - path: quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs
    symbols: [RoutingExpr, eval_hash, field_names, RoutingExprContext]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/mapping_tree.rs
    symbols: [build_mapping_tree, MappingNodeRoot, JsonValueIterator, build_field_path_from_str]
  - path: quickwit/quickwit-doc-mapper/src/doc_mapper/tokenizer_entry.rs
    symbols: [TokenizerEntry]
  - path: quickwit/quickwit-query/src/tokenizers/mod.rs
    symbols: [create_default_quickwit_tokenizer_manager]
---

# DocMapper 总控：一份字段映射如何把 JSON 变成可索引结构

## 先讲个场景

用户给一份索引配置写下这样的字段映射：一个 `timestamp` 声明为 datetime 且 `fast: true`，一个 `body` 声明为 text 用默认分词，一个 `tenant` 声明为 text 但用 `raw` 分词，再加一句 `partition_key: hash_mod((tenant, body), 50)`。配置提交后，索引管道把这些 JSON 文档一条条喂进去，查的时候又按同一份映射把倒排索引里的字段还原成 JSON。用户眼里只有「一份映射」，但代码里至少有三套不同的规则在同时生效：**字段怎么解析**（text 切词、datetime 转时间戳、对象展开成点号路径）、**文档怎么路由**（分区表达式算出 `u64` 分片号）、**schema 怎么解释**（写入和查询两侧都按它找字段编号）。

如果把这三套规则散落在各处，新增一个字段类型就要改三处，写入侧和查询侧一旦用不同版本解释同一个字段，就会「写进去却查不到」。quickwit 的做法是把总控权交给 `DocMapper`：_CONFIG 里的 `DocMapping` 经 `DocMapperBuilder::try_build` 编译成一个自包含的 `DocMapper` 对象，它持有 tantivy `Schema`、映射树、分词器管理器、路由表达式与若干开关。写路径调 `doc_from_json_obj`，读路径调 `query` 与 `doc_to_json`，两侧共用同一个对象——这就是「文档映射器负责把 JSON 文档变成搜索引擎能索引的结构」的具体含义。

这一页讲的是 `DocMapper` 这个**总控层**：它自己不写分词算法、不实现字段类型、不解析路由 DSL，而是把具体规则下沉给 `build_mapping_tree`、`TokenizerManager`、`RoutingExpr` 三个子模块，自己只负责编译期校验、运行期编排和两侧一致性。读完你会明白为什么字段解析与路由计算在同一遍里完成、映射错误为什么在入库前就暴露，以及新增字段类型时改动范围为什么很小。

## 一句话职责

`DocMapper` 把用户写的 `DocMapping` 编译成一份带 tantivy `Schema`、映射树、分词器管理器与 `RoutingExpr` 的运行时对象：写入时 `doc_from_json_obj` 在同一遍里算出分区号并生成 `TantivyDocument`，查询时 `query` 按同一 schema 构建 tantivy 查询、`doc_to_json` 把命中结果还原成 JSON。

## 机制是什么

### 总控层只做编排，具体规则下沉

`DocMapper` 结构有十四个字段，但它们几乎都是「别人的产物」：`field_mappings` 是 `build_mapping_tree` 建出的映射树根，`tokenizer_manager` 来自 `create_default_quickwit_tokenizer_manager` 再注册用户自定义分词器，`partition_key` 是一棵编译好的 `RoutingExpr`，`schema` 是 tantivy `Schema::builder()` 的最终结果。它自己实现的逻辑集中在两类：一类是 `TryFrom<DocMapperBuilder>` 里的编译期编排（先加字段号 0 的存在性字段，再按 mode 加动态字段，再建映射树，再注册分词器，再校验），另一类是运行期的三个入口（`doc_from_json_obj`、`query`、`doc_to_json`）把输入依次交给子模块。这种「状态是别人算的、我只是串起来」的形态，就是选题里「映射器只做协调而具体规则下沉」的代码证据。

<figure class="wiki-viz" data-viz="quickwit-docmapper-layers" data-kind="arch-layers" data-title="DocMapper 与字段映射、分词、路由三个子模块的依赖分层"></figure>

### 一条文档在同一遍里完成解析与路由

`doc_from_json_obj` 的第一行就是 `let partition: Partition = self.partition_key.eval_hash(&json_obj);`。也就是说，路由计算不是「解析完之后再来一遍」，而是拿到 JSON 对象的瞬间就完成——`eval_hash` 对表达式节点逐层求值，按字段名从 JSON 里取值、经 `SipHasher` 哈希，最后输出一个 `u64`。紧接着函数才创建 `dynamic_json_obj`、`field_path` 与空的 `TantivyDocument`，逐字段解析。两者放在同一个函数里，是为了让「同一条文档的分片归属与字段内容」来自同一个 JSON 对象快照，不会出现路由用旧值、字段用新值的分裂。

### 编译期校验把错误挡在入库前

`TryFrom<DocMapperBuilder>` 是一连串 `bail!`：时间戳字段必须能在映射树里找到、必须是 datetime 类型、必须单值、必须是 fast field（否则分别给出不同的错误文案）；用户自定义分词器不能重名、不能与内置分词器撞名、必须能被 `text_analyzer()` 构造出来；所有 schema 字段引用的分词器名必须在 `TokenizerManager` 里注册过；默认搜索字段必须存在且被索引。`validate_json_obj` 则在运行期按 `Mode::Strict` 与否逐字段校验，并单独检查时间戳字段存在且是字符串或数字。这两道校验加起来的效果是：**配置错和文档错都在写进索引之前就被拒**，不会留下半条可查记录。

### 查询侧复用同一个对象

`query(split_schema, query_ast, with_validation)` 与 `query_and_ast` 把 `QueryAst`、split 自己的 schema、`default_search_field_names`、`tokenizer_manager` 一起交给 `build_query`。这里特意传 `split_schema` 而不是 `self.schema`，是因为 schema 会演进：一个索引里的不同 split 可能有不同版本的表结构，查询必须按目标 split 的解释方式翻译。`doc_to_json` 则走反方向：先从动态字段抽出对象，再让映射树 `populate_json` 把字段值按点号路径填回去，最后处理 `_source` 与动态模式下的遗留字段。两侧共用同一个 `DocMapper` 实例，是「同一份映射解释写入与查询」的保证。

### 它不解决什么

不实现分词算法——它只负责注册与按名查找，真正的切词在 `TokenizerManager` 里。不实现字段类型——text、datetime、object 的解析规则在 `FieldMappingType` 与映射树节点里。不解析路由 DSL——`RoutingExpr::new` 把字符串编译成表达式树，之后 `eval_hash` 只负责求值。不决定写入哪个 shard——它只输出一个 `u64` 分区号，真正选 shard 的是摄取层。不缓存查询结果——它是纯函数式的转换层，同一个对象可被并发调用。

### 上下游是谁

上游是 `DocMapperBuilder`（反序列化自索引配置的 `DocMapping`），下游是 `DocProcessor`/`Indexer`（消费 `(Partition, Document)`）与 `query_builder::build_query`（消费 AST 产出 tantivy `Query`）。邻居是 `FieldMappingType`、`MappingNode`、`TokenizerEntry` 与 `RoutingExpr`——它们是被总控调用的子模块，不是并列关系。

## 数据结构长什么样

### DocMapper 的十四个字段

| 字段 | 类型 | 来源 |
|---|---|---|
| `doc_mapping_uid` | `DocMappingUid` | 配置，标识同一份映射的版本 |
| `source_field` | `Option<Field>` | `store_source` 开关 |
| `index_field_presence` | `bool` | 是否索引字段存在性位图 |
| `dynamic_field` | `Option<Field>` | `Mode::Dynamic` 时加的 json 字段 |
| `document_size_field` | `Option<Field>` | `store_document_size` 时加的 fast u64 |
| `default_search_field_names` | `Vec<String>` | 默认搜索字段列表 |
| `timestamp_field_name` / `timestamp_field_path` | `Option<String>` / `Option<Vec<String>>` | 时间戳字段与点号路径 |
| `field_mappings` | `MappingNode` | 映射树根 |
| `concatenate_dynamic_fields` | `Vec<Field>` | 需要吸收动态字段值的字段 |
| `schema` | `Schema` | tantivy schema |
| `tag_field_names` | `BTreeSet<String>` | 低基数 tag 字段 |
| `partition_key` | `RoutingExpr` | 编译好的路由表达式 |
| `max_num_partitions` | `NonZeroU32` | 分区上限 |
| `mode` / `tokenizer_entries` / `tokenizer_manager` | `Mode` / `Vec<TokenizerEntry>` / `TokenizerManager` | 未映射字段策略与分词器 |

这张表的关键不在字段多，而在**所有权**：`schema`、`field_mappings`、`partition_key`、`tokenizer_manager` 四个大对象都是编译期构造好、之后只读的。`DocMapper` 自己在运行期不写它们，因此一个实例可以被多个 actor 并发使用而无需加锁——这也是它能同时服务写入与查询的前提。

### `FIELD_PRESENCE_FIELD` 被钉在字段号 0

`const FIELD_PRESENCE_FIELD: Field = Field::from_field_id(0u32);`，构造时第一件事就是 `add_u64_field(FIELD_PRESENCE_FIELD_NAME, INDEXED)` 并 `assert_eq!(field_presence_field, FIELD_PRESENCE_FIELD)`。把存在性字段钉在 0 号，是为了让后续 `populate_field_presence` 写哈希值时不用查字段名——它直接往这个固定字段写。这个细节也解释了为什么 schema 里字段的声明顺序不能被随意重排：0 号有语义，其余字段按其加入顺序编号，查询侧必须按同一份 schema 才能对上号。

### `Mode` 三态与 `dynamic_mapping` 的互斥

`ModeType` 有 `Lenient`（忽略未映射字段）、`Strict`（遇到未映射字段报错）、`Dynamic`（按配置收进动态字段）三档，`Mode` 则是带数据的版本——`Dynamic(QuickwitJsonOptions)`。`Mode::from_parts` 明确拒绝非法组合：给非 dynamic 模式传 `dynamic_mapping` 就 `bail!("dynamic_mapping is only allowed with mode=dynamic")`。这个校验发生在反序列化阶段，因此一份「mode: strict 但带 dynamic_mapping」的配置在建 mapper 之前就会被配置层拒绝。

### `FieldMappingType` 与映射树的角色分工

`FieldMappingType` 是字段类型的枚举（text、datetime、object、bytes、bool 等），它回答「这个叶子字段怎么解析」；映射树 `MappingNode` 回答「点号路径怎么定位到叶子、嵌套对象怎么展开、多值字段怎么收集」。两者在 `build_mapping_tree` 里合流：每遇到一个 `FieldMappingEntry`，先在 schema builder 里注册 tantivy 字段拿到 `Field` 编号，再把类型与编号挂到映射树对应路径的节点上。`doc_from_json` 时，映射树负责沿路径走，走到叶子才调该类型的解析规则写进文档；`populate_json` 时反向走同一棵树。这种分工带来一个直接收益：新增一个字段类型只需实现「怎么解析值、怎么生成 tantivy 字段选项」，不用碰路径展开逻辑；反过来，路径规则的改动也不影响各字段类型。

### `RoutingExpr` 编译的是树，不是字符串

`RoutingExpr::new` 先 `InnerRoutingExpr::from_str(expr_dsl_str)` 把 DSL 解析成表达式树，再 `inner.hash(&mut salted_hasher)` 对**树**做哈希而不是对字符串做哈希，注释说明这是为了让分区号不因格式微调或 DSL 改写而漂移。运行时 `eval_hash` 从这棵树的根开始，对每个字段名调用 `RoutingExprContext::hash_attribute`——`serde_json::Map` 的实现先 `find_value_in_map` 按点号路径取值，再把 JSON 值按类型写进 `SipHasher`（不同类型写不同的前缀字节，保证注入性）。空表达式返回 `0u64`，对应「所有文档进同一个默认分区」。

<figure class="wiki-viz" data-viz="quickwit-docmapper-shared-schema" data-kind="graph-relate" data-title="同一个 DocMapper 在写入与查询两侧共享 schema 与分词器的关系"></figure>

## 怎么实现的

### 第一步：builder 编译成运行时 mapper

`DocMapperBuilder` 只有三个字段：`doc_mapping`（扁平展开的 `DocMapping`）、`default_search_fields` 与一个历史遗留的 `legacy_type_tag`。`try_build` 就是 `self.try_into()`，真正的编译在 `TryFrom<DocMapperBuilder>::try_from` 里。它先建 `Schema::builder`、加 0 号存在性字段，再按 mode 决定要不要加动态 json 字段，再按 `store_document_size`/`store_source` 加对应字段，然后把 `doc_mapping.field_mappings` 交给 `build_mapping_tree`——这一步返回的 `MappingNodeRoot` 同时给出映射树根和需要吸收动态字段的 `concatenate_dynamic_fields`。

### 第二步：编译期校验逐条过

映射树建好后，`try_from` 依次校验：`concatenate_dynamic_fields` 非空但索引不是动态就报错；时间戳字段存在则走 `validate_timestamp_field`（查得到、是 datetime、单值、fast）；`schema_builder.build()` 得到 schema；创建默认 tokenizer manager，逐条注册用户 `TokenizerEntry`（查重名、查与内置撞名、构造 tokenizer、判断是否有 lowercasing filter）；`validate_fields_tokenizers` 遍历 schema 每个字段引用的 tokenizer 名，未注册就报错；最后解析默认搜索字段，逐个 `find_field_with_default` 并检查是否被索引。任何一条失败，`try_build` 都返回 error——这份 mapper 根本不会被构造出来。

### 第三步：路由字段被自动加进 tag

`partition_key` 的字符串从 `doc_mapping.partition_key` 取，默认是空串，`RoutingExpr::new("")` 返回空表达式。配置里写了的分区键，其 `field_names()` 会被逐个过 `validate_tag`——校验字段是 str/u64/i64、str 必须用 `raw` tokenizer、字段必须被索引。合法的字段名被插进 `tag_field_names`。这意味着分区键字段自动成为 tag，查询侧可以按它做 tag 剪枝；而 `tag_named_fields()` 会把这些名字映射到 schema 里的字段编号与类型，供搜索层使用。

### 第四步：写入时先算分区，再逐字段解析

`doc_from_json_obj(json_obj, document_len)` 第一行 `eval_hash` 拿到 `Partition`（`u64`）。然后它创建空的 `dynamic_json_obj`、`field_path` 与 `TantivyDocument`；若配置了 `store_source`，先把整个 JSON 对象作为 `_source` 写进文档；再调 `self.field_mappings.doc_from_json(json_obj, mode, &mut document, &mut field_path, &mut dynamic_json_obj)`，让映射树按字段类型解析——text 字段经 tokenizer 切成 token，datetime 字段转成时间戳，嵌套对象沿点号路径展开。这一步之后，动态字段被收进 `dynamic_field`，`concatenate_dynamic_fields` 逐个吸收动态字段的原始值，文档长度写进 `document_size_field`，字段存在性哈希写进 0 号字段。最后返回 `(partition, document)`。

<figure class="wiki-viz" data-viz="quickwit-docmapper-doc-flow" data-kind="flow-chart" data-title="一条文档经过 DocMapper 的处理路径：路由计算与字段解析在同一遍完成"></figure>

### 第五步：查询时按目标 split 的 schema 翻译

`query` 把调用交给 `query_and_ast`，后者把 `query_ast`、`&split_schema`、`tokenizer_manager`、`default_search_field_names` 与 `with_validation` 装进 `BuildTantivyAstContext`，交给 `build_query`。这里传的是 split 自己的 schema——因为 schema 会演进，老 split 里的字段编号可能与当前 schema 不同，用当前 schema 翻译老 split 的查询会错位。`query_and_ast` 还返回缓存解析后的 AST，供预热阶段安装 prepared hitset 使用。

### 第六步：读取时反解回 JSON

`doc_to_json` 先把动态字段对象抽出来作为结果基础，再让映射树 `populate_json` 按点号路径把 tantivy 字段值填回去；若有 `_source`，把它整个插回结果；动态模式且 `stored` 为真时，还会遍历剩余字段、用 `parse_field_name` 拆路径、逐段构造嵌套 map。这段逻辑处理的是 schema 演进留下的遗留字段——老版本曾经有独立字段定义、新版本收进动态字段，读取时必须把两种来源合并。

### 第七步：验证在运行期再兜一层

`validate_json_obj` 用 `ModeType::Strict` 决定是否严格，调映射树的 `validate_from_json` 逐字段校验，再单独检查时间戳字段：单层字段直接 `json_obj.get`，多层字段沿路径逐段 `as_object().get`，最终值必须是字符串或数字，否则返回 `DocParsingError::RequiredField`。这道校验位于 `doc_from_json_bytes` 之前还是之后取决于调用方——总控层提供能力，不强制调用顺序，但配置错误在编译期已被 `try_build` 挡掉，运行期这层主要挡「文档本身不合规」。

## 一次操作里数据怎么变

以一条包含 `tenant`、`body`、`timestamp` 的 JSON 文档为例：

| 步 | 输入 | `DocMapper` 动作 | 输出 |
|---|---|---|---|
| 0 | JSON 字符串 | `doc_from_json_str` 解析成 `JsonObject` | borrowed map |
| 1 | `JsonObject` | `partition_key.eval_hash` | `Partition = 37` |
| 2 | 同一对象 | `doc_from_json` 逐字段解析 | `TantivyDocument` 带字段值 |
| 3 | 动态字段 | `concatenate_dynamic_fields` 吸收 | 文档里追加动态值 |
| 4 | 字段存在性 | `populate_field_presence` | 0 号字段写入哈希 |
| 5 | 返回 | `(37, Document)` 交给 DocProcessor | 进入索引器 |

### 为什么分区和字段在同一遍完成

第 1 步与第 2 步用的是同一个 `json_obj` 引用，没有拷贝、没有中间结构。如果拆成两遍——先路由、再解析——要么把对象复制一份，要么在两遍之间持有可变引用，都会增加复杂度与出错机会。更重要的是语义一致性：路由表达式引用的字段与字段映射解析的字段必须来自同一份数据，否则一条文档的 `tenant` 可能在一个地方算出分区 37、在另一个地方写成值 `acme`，查询按 tag 剪枝时就会漏掉它。同遍处理把这种分裂从物理上消除了。

### 映射错误在哪一步暴露

配置错（未知分词器、时间戳字段不是 datetime、分区键字段不是 tag 候选）在 `DocMapperBuilder::try_build` 就 `bail`，mapper 根本不存在，索引创建失败。文档错（未知字段在 strict 模式、时间戳缺失、时间戳不是字符串/数字）在 `validate_json_obj` 或 `doc_from_json` 里返回 `DocParsingError`，文档被丢弃而不进入索引。两者都发生在「入库之前」——这正是选题里「映射错误会在入库前暴露」的含义。

### 同一份映射如何服务查询

查询进来时，`DocMapper::query` 用同一个 `tokenizer_manager` 把查询文本按同样规则切词——如果用户给 `tenant` 配了 `raw`，写入时它被整串保留为一个 token，查询时也必须按 `raw` 切，否则 `tenant:acme` 会被切成两个 token 而查不到。同一个实例同时服务两侧，是这种一致性最简单的实现方式：不需要同步两个 tokenizer 配置，因为它们本来就是同一个对象。

### 字段号 0 的约束如何贯穿整条链路

存在性字段被钉在 0 号不只是构造期的一个断言，它贯穿写入与查询两侧。写入侧，`populate_field_presence` 遍历 tantivy 文档里出现的字段，为每个字段算出一个哈希，统一写进 `FIELD_PRESENCE_FIELD`——让 `exists` 查询不必扫描字段值，直接查这列位图。查询侧，`exists` 类型的 AST 节点最终翻译成对这个固定字段编号的词项查询。因为编号是编译期常量，两侧都不需要查字段名，省掉一次映射，也让「字段改了名但存在性位图没跟上」这类错误无从发生。代价是 schema 的字段编号被固定了一部分，重建 mapper 时必须先加这个字段——`try_from` 里第一句就是加它并断言，顺序就是契约。

### 为什么 `query` 要接收 split 自己的 schema

`DocMapper::query` 的第一个参数是 `split_schema: Schema`，调用方传的是目标 split 自己的 schema，而不是 `self.schema()`。源码注释写明：一个索引里的 split 可能有不同的 schema（schema 会演进），所以查询要按「这个 split 的 schema」来翻译。如果直接用当前 mapper 的 schema，老 split 里的字段编号可能与当前版本错位，翻译出来的词项就会落错字段。`doc_to_json` 里处理遗留字段的那段代码，本质上是在做「把老 schema 下的字段值按新映射的嵌套规则重新组装」——schema 演进的成本被集中到了这一个总控对象里，而不是散落在每个读取点。

## 关键取舍

**总控集中 vs 规则分散。** 把校验、编排与两侧一致性放在 `DocMapper` 一个结构体里，换来的是「一份映射只有一个解释者」；代价是它成了所有写入与查询路径的必经点。如果某个字段类型要新增，只需在 `FieldMappingType` 与映射树节点里加分支，`DocMapper` 本身不用改——这是分下沉带来的收益。

**编译成对象 vs 每次读配置。** `try_build` 把配置编译成带 schema、映射树、哈希种子的运行时对象，启动成本一次性付出，之后每次文档处理都是查表与遍历；代价是配置变更必须重建 mapper，而 schema 演进要靠 split 自身的 schema 版本来兼容。

**按树哈希 vs 按字符串哈希。** `RoutingExpr::new` 对表达式树哈希，让分区号不受格式空格与 DSL 改写影响；代价是哈希值不能从配置文本直接推算，调试时要看树的 Display 输出。

**分区字段自动成为 tag vs 显式声明。** 省去了用户重复声明，也让按 tag 剪枝天然覆盖路由字段；代价是 `validate_tag` 的约束（str 必须 raw、必须 indexed）会反向限制分区键能引用哪些字段。

**同一实例服务两侧 vs 读写各建一份。** 共享保证分词与 schema 解释一致，代价是这个实例必须完全只读——这也是为什么 `DocMapper` 运行期不写自己的任何字段。

## 边界与常见误解

**误解一：以为 `DocMapper` 自己实现分词。** 不。它只负责注册 `TokenizerEntry`、构造 `TokenizerManager` 并校验字段引用的 tokenizer 名存在；真正的切词算法在 `quickwit-query` 的 tokenizers 模块。

**误解二：以为路由是文档解析完之后才算。** 不。`doc_from_json_obj` 第一行就 `eval_hash`，与字段解析在同一遍里完成，两者共用同一个 JSON 对象。

**误解三：以为查询用当前 schema 翻译所有 split。** 不。`query` 接收 `split_schema` 参数，按目标 split 自己的 schema 翻译——因为 schema 会演进，老 split 的字段编号可能不同。

**误解四：以为 `Mode::Dynamic` 可以搭配任意 `dynamic_mapping` 字段。** 可以搭配，但非 dynamic 模式传 `dynamic_mapping` 会被 `Mode::from_parts` 明确拒绝，错误在反序列化阶段发生。

**误解五：以为 `FIELD_PRESENCE_FIELD` 是哪个字段都行。** 它被钉在字段号 0，构造时第一个加入 schema 并有 `assert_eq!` 断言。字段顺序不是随意的。

**误解六：以为 `RoutingExpr` 哈希的是 DSL 字符串。** 不是。它对解析后的表达式树哈希，注释明确说这是为了让分区号不因格式微调而漂移。

**误解七：以为分区键字段要用户手动加进 tag_fields。** 不用。`try_from` 会把 `partition_key.field_names()` 中合法的字段自动插进 `tag_field_names`。

**误解八：以为 `doc_to_json` 只是把 tantivy 字段值原样打印。** 它要处理动态字段、_source、以及动态模式下遗留的独立字段——这是一次按 schema 演进历史的合并，不是简单序列化。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_impl.rs` | `DocMapper` | 运行时总控对象与三个入口 |
| 同上 | `doc_from_json_obj` / `doc_to_json` | 写入与读取方向的转换 |
| 同上 | `validate_json_obj` / `query` / `tag_named_fields` | 校验、查询翻译与 tag 解析 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/doc_mapper_builder.rs` | `DocMapperBuilder` / `try_build` | 配置到运行时的编译入口 |
| `quickwit/quickwit-config/src/doc_mapping.rs` | `DocMapping` / `Mode` / `ModeType` | 用户写的字段映射配置 |
| `quickwit/quickwit-doc-mapper/src/routing_expression/mod.rs` | `RoutingExpr` / `eval_hash` / `RoutingExprContext` | 路由表达式编译与求值 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/mapping_tree.rs` | `build_mapping_tree` / `MappingNodeRoot` | 字段映射树与动态字段收集 |
| `quickwit/quickwit-doc-mapper/src/doc_mapper/tokenizer_entry.rs` | `TokenizerEntry` | 用户自定义分词器声明 |
| `quickwit/quickwit-query/src/tokenizers/mod.rs` | `create_default_quickwit_tokenizer_manager` | 内置分词器集合 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-doc-mapper/src/doc_mapper/` 下的映射器实现。
- [Quickwit 索引配置文档](https://quickwit.io/docs/configuration/index-config)：`field_mappings`、`mode`、`partition_key` 的用户侧语义。
- [tantivy schema 文档](https://docs.rs/tantivy/latest/tantivy/schema/)：字段编号、字段类型与 tokenizer 的关系。

## 与主核 / AI 的关系

主核把表结构存在 catalog 里、由执行器按 schema 解释元组；quickwit 把字段映射编译成 `DocMapper` 对象、写入与查询两侧共用。对照这一页，四条工程启示：

1. **一份声明编译成一个只读对象，让所有路径共用。** `DocMapper` 把配置错误挡在构造期，运行期只读，因此无需同步也无需加锁。给 agent 设计配置驱动的系统时，「编译期校验 + 运行期不可变」比「每次读配置再判断」更稳。

2. **相关的两步计算放在同一遍里。** 路由与字段解析共用同一个 JSON 对象，消除了两边看到不同数据的可能。凡是「同一个输入要产出多个相互关联的结果」，同遍计算比分遍计算少一类不一致 bug。

3. **按结构哈希而不是按文本哈希。** `RoutingExpr` 对表达式树哈希，让分区号不受格式变化影响——这是「语义等价的输入应得到相同结果」的一个具体实践。

4. **让被协调的子模块保留自己的职责。** `DocMapper` 不写分词、不实现字段类型、不解析 DSL，新增字段类型只动一个子模块。总控层的价值在于编排与一致性，而不是把规则都吸到自己身上。
