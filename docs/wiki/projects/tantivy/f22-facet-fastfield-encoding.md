---
project: tantivy
feature: facet-fastfield-encoding
title: facet 作为特殊 fast field：把路径编码进值，让选择性过滤与分层聚合合用一套列存
page_type: feature
schema_version: 2
refs:
  - path: src/schema/facet.rs
    symbols: [Facet, FACET_SEP_BYTE, FACET_SEP_CHAR, from_text, from_path, encoded_str, is_prefix_of, to_path, root]
  - path: src/schema/facet_options.rs
    symbols: [FacetOptions]
  - path: src/fastfield/facet_reader.rs
    symbols: [FacetReader, facet_ords, facet_dict, facet_from_ord, num_facets]
  - path: src/tokenizer/facet_tokenizer.rs
    symbols: [FacetTokenizer, FacetTokenStream]
  - path: src/query/query_parser/query_parser.rs
    symbols: [QueryParser]
  - path: src/fastfield/writer.rs
    symbols: [FastFieldsWriter]
---

# facet 作为特殊 fast field：把路径编码进值，让选择性过滤与分层聚合合用一套列存

## 先讲个场景

电商搜索要给商品贴分类：`/electronics/audio/headphones`、`/electronics/audio/speakers`、`/books/fiction`。页面左侧要按 `electronics` 下的“直接子类”分组数命中，点进去还要能按 `electronics/audio` 过滤，而类目的层级是运营随时会加的，不是固定的三列。数据库里常见做法是给每一层建一个字段（`cat1`、`cat2`、`cat3`），但层数一变就要改 schema，而且筛选和分面统计得用两套数据。

tantivy 的答案是 schema 里一种专门的字段类型 `FieldType::Facet(FacetOptions)`：值是一串带层级的路径，`Facet` 内部把它编码成以 `0` 字节分隔的字符串，存进与其它字段同样的列存（fast field）里。`FacetReader` 给出每篇文档的 facet 序号列表与字典，所以同一列既能按文档取“它有哪些 facet”，也能按字典做“某个父路径下的所有子路径”范围扫描。同时，facet 字段在倒排一侧也有词项：`FacetTokenizer` 把一条路径展开成它自己和所有祖先，所以 `facet:/electronics` 这样的 term 查询能命中所有落在 electronics 下面的文档。本页讲这层编码与“特殊”在哪、常见误解在哪，以及它与倒排和分面聚合的分工。

<figure class="wiki-viz" data-viz="tantivy-facet-path-encoding" data-kind="struct-layout" data-title="Facet 编码：文本路径 → 以 0 字节分隔的字节串"></figure>

## 一句话职责

`Facet` 把展示用的路径文本编码成层级分隔符为 `0` 的字节串，`FastFieldsWriter` 以普通字符串列的方式记录编码后的值，`FacetReader` 再从该列读出每个文档的 facet 序号与字典，从而让分面筛选、前缀范围查询和分面聚合共享同一份数据。

## 机制是什么

### 文本形式与编码形式

`Facet` 是一个 `struct Facet(String)`，里面存的是**已编码**的路径。文本形式是 `/electronics/audio/headphones`：以斜杠开头、层与层之间用斜杠分隔。编码形式则把开头那个斜杠丢掉，层间分隔符换成空字节 `0`，得到 `electronics\0audio\0headphones`。选 `0` 而不是 `/` 的理由在 `facet.rs` 注释里写明：`0` 是合法 UTF-8 字节、不会出现在普通文本里，因此“是某个路径的后代”可以表达为“以该路径字节为前缀，且紧跟一个 `0` 字节”。有序字典里所有以同一前缀开头的条目天然连续，因此子树的查找能变成一次范围扫描，不必逐个判断父子关系。

**转义。** 如果路径的某一层里本身含斜杠（例如分类名 `audio/video`），文本形式要用反斜杠转义写成 `audio\/video`。`Facet::from_text` 用一个小状态机 `Idle / Escaped` 扫描字节：遇到反斜杠就吞掉它并进入转义态，转义态里无论下一个字符是什么都按普通字符收下；而 `from_path` 接收的是已经拆好的层级数组，直接 join，不做转义。`Display` 再转回文本时用 `escape_slashes` 把每一层里的 `\` 与 `/` 重新转义。

**根的表示。** `Facet::root()` 是空字符串，`is_root()` 就是 `encoded_str().is_empty()`；`/` 的文本形式没有对应的首斜杠，所以编码后什么都不剩。`is_prefix_of` 对根特判：空串 `other.len() > 0` 时恒为真。

### 它与普通“保留斜杠的字符串列”差在哪里

差别一层在类型：`FieldType::Facet(_)` 一建出来就同时打开两个开关。`FieldType::is_indexed()` 对 `Facet` 无条件返回 `true`，`is_fast()` 也无条件返回 `true`——`FacetOptions` 里只有一个 `stored: bool`，没有“要不要索引/要不要列存”的开关。普通文本字段则要分别通过 `TextOptions::set_indexing_options` 与 `set_fast` 打开。差别另一层在值：写入倒排时是 `FacetTokenizer` 把编码串拆成祖先链，写入列存时是 `FastFieldsWriter` 把整条编码串直接交给 `columnar_writer.record_str`——列存里那个值是**完整路径**，不是拆开的层级。所以“普通字符串字段也能设 fast、也能设成不分词的 raw”这句近似没错，但它缺了 facet 的层级编码与倒排侧祖先展开这两件事给出的语义。

### 倒排侧的祖先链

写文档时 `inverted_index_plugin.rs` 对 facet 字段取出 `Facet` 的编码串，做 `FacetTokenizer::default().token_stream(facet_str)`。这个 tokenizer 的 `FacetTokenStream` 状态机把编码串在每一个 `0` 字节处切开，累计前缀：对 `/america/north_america/canada` 会依次产出 `/america`、`/america/north_america`、`/america/north_america/canada` 三个词项（测试里还验证了根 `/` 会作为第一个 token 产出）。于是 `facet:/electronics` 解析成的 term 查询命中的是倒排表里“electronics 及其所有后代”这一组 posting。查询解析器对 `FieldType::Facet` 走 `Facet::from_text`，解析失败会在查询构造阶段报错而不是静默返回空结果。

## 数据结构长什么样

**编码串。** 最核心的是 `Facet(String)`。文本 `/books/fiction` 的编码是 `books\0fiction`——九个英文字符加一个空字节，长度比文本少一（首斜杠不存）。用到的常量只有两个：`FACET_SEP_BYTE = 0u8` 与 `FACET_SEP_CHAR = '\u{0}'`。父与子的字节关系是“前缀相等，且父之后的下一个字节是分隔符”，这就是 `is_prefix_of` 里 `other_str.starts_with(self_str) && other_str.as_bytes()[self_str.len()] == FACET_SEP_BYTE` 的全部内容。

**字典与序号。** `FacetReader` 只有一个字段 `facet_column: StrColumn`。它背后有两样东西：一棵按字节排序的字典（`facet_dict()` 返回 `columnar::Dictionary`），以及每个文档的序号列表（`facet_ords(doc)` 返回 `facet_column.ords().values_for_doc(doc)`）。每个文档可以挂多个 facet，所以序号列表是变长的。`facet_from_ord` 用 `ord_to_str` 把序号还原成文字，`num_facets()` 是字典里不同 facet 的个数。源码注释明确：序号是**段内**定义、只在给定段里有意义。

**为什么编码让范围扫描可行。** 字典按字节序排列。若父路径编码为 `p`，它的所有严格后代编码都以 `p` 后接 `0` 字节开头；在有序字典里这些键占据连续的一段区间。分面收集器的 `compute_collapse_mapping_one` 正是用 `facet_dict.range().into_stream()` 顺序扫描这段区间，并用 `is_child_facet` 判断某个键是否落在父的下一层。这是文档、`FacetReader` 与收集器三层共同依赖的同一个顺序性质。

**字段选项结构与开关表。** `FacetOptions` 只有一个布尔字段 `stored`，`set_stored()` 返回把它翻成真的新值；`From<StoredFlag>` 与 `From<IndexedFlag>` 都接受，但后者给出的仍是 `stored: false`。`FieldType` 上决定行为的三个方法对 `Facet` 的返回值是固定的：`is_indexed()` 为真、`is_fast()` 为真、`has_fieldnorms()` 为假。换言之，facet 没有“可以关掉哪一路”的旋钮——`stored` 只决定要不要把原值另存进行存文档（`docstore`），与两路索引无关。`FieldEntry::new_facet` 用 `FacetOptions` 构造出来的字段类型是 `FieldType::Facet`，写文档时值必须是 `Value::Facet`，写错类型由 `make_schema_error` 报错。

**文件与编码的落点。** 写入端把 facet 值交给列存写器 `columnar_writer.record_str(doc_id, field_name, val)`，其中 `val` 是 `Facet::encoded_str()` 给出的编码串。列存储侧对每个字符串字段在内存里维护一份字典构建器，重复的编码串只分配一个 id；序列化时把字典与每个文档的 id 列表一起落盘。`FacetReader` 读的时候拿到的是同一个 `StrColumn` 的两面：字典（`columnar::Dictionary`，按字节排序）与按行组织的序号列。另有一个容易忽略的事实：尽管名字叫 facet，它在段文件里与普通字符串列共享同一套字符串列结构，没有单独的 facet 扩展名或专用压缩器。

**三个量之间的关系。** `num_facets()` 是字典中的不同 facet 条数；`facet_ords(doc)` 的长度是该文档在索引里挂的 facet 个数（缺失值不计，多值各占一项）；全段所有文档的序号集合是 `0..num_facets()` 的一个子集，并且同一条路径在一段里只会有一个序号。字典里的键是编码串，因此“根”排在所有非空路径之前，“同一个父”的后代连在一起——这一点跨越了段内的序号列与字典本身，是后续范围扫描与分面收集的公共约定。

<figure class="wiki-viz" data-viz="tantivy-facet-ancestor-scan" data-kind="tree-ops" data-title="按编码值做范围扫描：父路径下的条目连续排布"></figure>

## 怎么实现的

### 写入：编码、双写、建字典

一条 `Facet` 进入文档后依次经过两处写入。列存一侧由 `FastFieldsWriter::add_doc_value` 处理，它的匹配分支 `ReferenceValueLeaf::Facet(val) => self.columnar_writer.record_str(doc_id, field_name, val)` 把编码串原样记录。`ColumnarWriter` 对字符串列有字典与明文两种编码，默认字典：`StrOrBytesColumnWriter::record_bytes` 调 `get_or_allocate_id` 拿到一个尚未排序的 id 并写入列，同一份编码串在多篇文档里重复出现只占一个字典条目。倒排一侧由 `InvertedIndexPlugin::index_document` 的 `FieldType::Facet` 分支处理，它对每个 facet 值跑一遍 `FacetTokenizer`，把祖先链上的每个前缀都作为该字段的一个 term 写入 posting。字段级没有任何开关可选：facet 一定同时有倒排与列存。

### 读取：FacetReader 的两条访问路径

段读端通过 `FastFieldReaders` 按字段名取列，facet 字段取出的就是 `StrColumn`，然后包成 `FacetReader::new(facet_column)`。用它有三类操作。按文档读：`facet_ords(doc)` 把一个 DocId 映射到一串段内序号，这是分面聚合与分面收集器的入口。按序号读：`facet_from_ord(ord, output)` 把序号还原成 `Facet`，内部是 `ord_to_str` 查字典。按父路径扫：`facet_dict()` 暴露 `columnar::Dictionary`，调用方可以拿到 `range()` 或 `stream()` 在有序键上做区间枚举。序号在本段有效，跨段要经 `facet_from_ord` 还原成编码串，才能按名字或字节比较——分面收集器在段末 `harvest` 时就是这么做的。

### 层级判断与深度

`Facet::is_prefix_of(other)` 的判定是严格后代：先看 `other` 长度是否大于 `self`，相等或更短直接返回假（`/happy` 不是 `/happy` 的前缀）；`self` 为空则返回真；否则要求 `other` 以 `self` 开头且 `other[self.len()]` 是 `0` 字节。这样 `/a` 是 `/a/b` 的真前缀，却不是 `/ab` 的前缀——分隔符那一字节把“层级边界”和“字符串前缀碰撞”区分开了。`to_path()` 则按 `FACET_SEP_CHAR` 切回层级数组，是编码的逆操作。

### 特权：查询侧把路径当 term

查询解析器在 `QueryParser` 里遇到 facet 字段时，把用户写的路径经 `Facet::from_text` 转成编码，再 `Term::from_facet` 构造 term 查询。因为写入时 `FacetTokenizer` 把祖先都写进了倒排，这个 term 实际匹配的是“包含该路径或其后代”的文档。测试 `test_doc_search_by_facet` 用 `/A/A`、`/A/B`、`/A/C/A`、`/D/C/A` 四篇文档验证：`facet:/A` 命中三篇，`/A/B` 一篇，`/A/C` 一篇（`/A/C/A` 的祖先被命中）。注意普通“精确匹配字符串”的字段做不到这个效果——它只索引整串或按词切分后的词，不会自动补出所有祖先。

### 与 fast field 位压缩路径的关系

facet 走的是 `FastFieldsWriter` 的字符串分支，落到 `columnar` 的字符串列；字符串列默认用字典编码（字典 + `bitpacked term ordinals`），也可以是明文编码。它不像数值列那样走本批前几页讲的 u64 `BitpackedCodec`，也不像 fieldnorm 那样是固定一字节。所谓“特殊 fast field”，特殊在 schema 侧把“总是索引、总是列存、值以空字节编码层级、倒排侧展开祖先”这一整套行为打包成一个类型，而不是在存储层换了什么压缩算法。

<figure class="wiki-viz" data-viz="tantivy-facet-vs-string" data-kind="state-diff" data-title="普通字符串字段 vs facet 字段：索引差异"></figure>

## 一次操作里数据怎么变

以 `/books/fiction` 为例，追踪它从文本到可查询、可聚合的每一步；对照一条普通文本值 `books/fiction`。

| 步 | 动作 | facet 的值 | 普通字符串（不分词） |
|---|---|---|---|
| 1 | 输入文本 | `/books/fiction` | `books/fiction` |
| 2 | `Facet::from_text` | 编码为 `books\0fiction` | 无此步骤 |
| 3 | `record_str` 进列存 | 记录整串 `books\0fiction` | 记录整串 `books/fiction` |
| 4 | `FacetTokenizer` 展开 | 倒排写入 `/`、`/books`、`/books/fiction` 三个词项 | 倒排只写入一个词项 `books/fiction` |
| 5 | 查询 `facet:/books` | term 命中，文档在结果中 | 查 `books/fiction` 精确命中，查 `books` 不命中 |
| 6 | `facet_ords(doc)` | 返回该文档的序号列表（段内整数） | 不适用，普通字段取到的是原值 |
| 7 | `facet_from_ord` | 还原为 `books\0fiction`，显示为 `/books/fiction` | 不适用 |
| 8 | 分面子树扫描 | 以 `books\0` 为前缀在字典区间里枚举 | 需应用层自己拆字符串判断父子 |

若把路径换成带转义的层内斜杠，状态机还会多做一次切换。例如文本 `/audio\/video/headphones`：第一个 `/` 之后是 `audio`，接着 `\/` 被当作层内的普通斜杠收进字符串但反斜杠本身不保留，然后真正的层级分隔 `/` 让状态机写入一个 `0` 字节，最后是 `headphones`。编码结果是 `audio/video\0headphones`——层内那个斜杠原样留在字符串里，不再具有层级含义。因为层间分隔符已经换成 `0` 字节，层内是否含 `/` 不再影响前缀判断；而 `Display` 输出文本时会由 `escape_slashes` 把层内斜杠与反斜杠重新转义回 `\/`、`\\`，所以编码与文本两条往返路径对称。

删除与过滤时数据的变化也值得记录。用户点左侧 `electronics` 这个分面，引擎把过滤条件转成一次针对 facet 字段的 term 查询（或分面收集器在 Query 预先过滤后的命中上统计），命中集从全量收窄到该路径及其后代；随后同一份列存上的 `facet_ords(doc)` 给分面聚合去数。这里发生过两种“变化”：命中文档集合变了，而列存本身不变——列存只回答“某文档有哪些 facet，以及某个父路径下有哪些 facet 条目”，筛选交给倒排 term 匹配，聚合交给收集器，两者共用同一份编码。

## 关键取舍

**一是固定开销换统一语义。** facet 字段没有“只索引不列存”或“只列存不索引”的选项，`FacetOptions` 只决定是否 `stored`。写一条路径，倒排那边要为每个祖先建词项，列存那边要为整串建字典条目，这个代价是固定的。想要省一边，只能用普通 `STR`/`TEXT` 字段自己配索引与 fast，但那会失去祖先自动命中与层级编码。

**二是编码选 `0` 字节。** 好处是前缀即子树、有序字典上做范围扫描、不需要额外父子表；代价是值里不能自由包含空字节，且路径层含 `/` 时必须按文本语法转义，`from_path` 则不转义、假定调用方给的层级已经拆好。

**三是序号与字典都是段内概念。** `facet_ords` 返回的整数只在当前段里有意义，段合并后序号会随新字典重新分配。跨段汇总或跨段比较必须经 `facet_from_ord` 回到编码串（字节）或 `Display` 回到文本。这也决定了分面聚合每段各建一份映射、再按 `Facet` 名合并。

**四是它不替代全文检索。** facet 的路径层不会被分词器切词、也不做小写化，查询按 `Facet::from_text` 的编码精确匹配；想对类目名做模糊或分词检索，要另建一个普通文本字段。

## 边界与常见误解

**误解一：“facet 只存在 fast field 里”。** facet 字段同时进倒排与列存：`is_indexed()` 与 `is_fast()` 都无条件为真。跨段或跨索引的层级判断靠的是编码后字节串上的前缀关系，不是数值序号。

**误解二：“文本里的 `/` 直接当分隔符存”。** 存储的编码把层间分隔符换成空字节、且不存第一个斜杠；文本形式只在展示与输入解析时出现。把 `encoded_str()` 当人类可读路径打印会看到 `0` 字节。

**误解三：“facet 的查询是全等匹配”。** 倒排里一条路径会展开成它自己和全部祖先，所以 `facet:/a` 会命中 `/a/b` 下的文档；而列存里那条值是完整路径，两者口径不同，写 `term` 与用 `facet_dict` 扫描时别混淆。

**误解四：“Ordinal 可以跨段比较”。** 每个段的字典只包含本段出现的 facet，序号按本段字典顺序给定。要跨段合并统计，要先把序号还原成编码串再按名字对齐。

**关于分面聚合。** 基于 `FacetCollector` 的“按父路径列直接子类计数”是另一条处理器：它消费 `FacetReader` 的序号列表，在段内把后代折叠到共同子类后计数，再在段间按 `Facet` 合并。编码与范围扫描能力是它成立的前提。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| [facet.rs](D:/opensource-repos/search/tantivy/src/schema/facet.rs) | `Facet` / `from_text` / `from_path` / `is_prefix_of` / `FACET_SEP_BYTE` | 路径文本与 `0` 字节编码互转、前缀判定 |
| [facet_options.rs](D:/opensource-repos/search/tantivy/src/schema/facet_options.rs) | `FacetOptions` | 唯一选项 `stored`；索引进列存是固定的 |
| [field_type.rs](D:/opensource-repos/search/tantivy/src/schema/field_type.rs) | `FieldType::Facet` | `is_indexed` 与 `is_fast` 恒为真 |
| [facet_reader.rs](D:/opensource-repos/search/tantivy/src/fastfield/facet_reader.rs) | `FacetReader` / `facet_ords` / `facet_from_ord` | 段内（文档 ↔ 序号 ↔ 字典）三条访问路径 |
| [facet_tokenizer.rs](D:/opensource-repos/search/tantivy/src/tokenizer/facet_tokenizer.rs) | `FacetTokenizer` / `FacetTokenStream` | 倒排侧把路径展开成祖先链 |
| [writer.rs](D:/opensource-repos/search/tantivy/src/fastfield/writer.rs) | `FastFieldsWriter` | facet 值经 `record_str` 写入字符串列 |

## 参考

- [Tantivy 的 Facet 类型与编码规则](https://github.com/quickwit-oss/tantivy/blob/main/src/schema/facet.rs)
- [Tantivy 的 FacetReader 与段内序号](https://github.com/quickwit-oss/tantivy/blob/main/src/fastfield/facet_reader.rs)
- [Tantivy 的 FacetTokenizer 祖先展开](https://github.com/quickwit-oss/tantivy/blob/main/src/tokenizer/facet_tokenizer.rs)

## 与主核 / AI 的关系

facet 是检索系统里“结构化分类维度”的统一表示：同一套层级编码既服务查询过滤，也服务分页侧栏的事实计数。对 AI 检索与 RAG，用 facet 字段可以先按来源、领域、权限、时间等层级把候选集收窄，再在收窄后的命中上做向量或语义排序，分类分布也会随命中一起返回。其“把语义编进值、让排序顺序承担结构查询”的思路，与向量检索里把属性过滤下推到索引侧是同一类权衡：减少一份专门的层级索引，把成本压到编码与扫描顺序上。
