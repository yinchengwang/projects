---
project: tantivy
feature: fieldnorm-byte-encoding
title: fieldnorm 的单字节词频编码：BM25 的字段长度只花一字节
page_type: feature
schema_version: 2
refs:
  - path: src/fieldnorm/code.rs
    symbols: [id_to_fieldnorm, fieldnorm_to_id, FIELD_NORMS_TABLE]
  - path: src/fieldnorm/reader.rs
    symbols: [FieldNormReaders, FieldNormReader, fieldnorm, fieldnorm_id, get_field, constant]
  - path: src/fieldnorm/writer.rs
    symbols: [FieldNormsWriter, fields_with_fieldnorm, record, fill_up_to_max_doc, serialize]
  - path: src/fieldnorm/serializer.rs
    symbols: [FieldNormsSerializer, serialize_field]
  - path: src/query/bm25.rs
    symbols: [Bm25Weight, cached_tf_component, tf_factor, score]
  - path: src/schema/text_options.rs
    symbols: [TextFieldIndexing, set_fieldnorms]
---

# fieldnorm 的单字节词频编码：BM25 的字段长度只花一字节

## 先讲个场景

BM25 打分有一条核心直觉：同一个词在一篇只有 50 个词的新闻里出现 3 次，比在一本 5000 词的书里出现 3 次更能说明相关性。所以评分时除了词频，还必须知道「这篇文档这个字段一共有多少词」。一个有一百万篇文档的索引，如果每篇文档的字段长度都用 4 字节整数存，光这一项就是 4MB；而真实索引常常有几十个可索引字段。tantivy 的做法是把这个长度压成**一个字节**：每篇文档、每个带 fieldnorm 的字段只占 1 字节，读取时按下标直接定位、查一张 256 项的表还原成近似长度。

这里有个绕不开的矛盾：一个字节最多表示 256 个不同值，但文档长度可以是几千万。tantivy 的解法是**有损压缩**——小长度（实践中常见的几十词）原样精确存，大长度用指数刻度近似，且保证解码值永远不超过真实长度（这样 BM25 不会因高估长度而误惩罚长文档）。源码里 `fieldnorm_to_id` 的注释直白地写着「This function is not injective」——它不是单射，多个真实长度会映射到同一个字节，这正是精度损失的来源。

这一页讲清楚：一字节怎么编码字段长度、256 项查找表怎么构造、写入端怎么逐文档记字节、读取端怎么一次访存取值、以及 BM25 为什么能容忍这种近似。

## 一句话职责

`FieldNormsWriter` 为每个开启 fieldnorm 的字段维护一个 `Vec<u8>`，写入时用 `fieldnorm_to_id` 把真实词数压成一个字节；`FieldNormReader` 读取时按 DocId 直接取字节、用 `id_to_fieldnorm` 查 `FIELD_NORMS_TABLE` 还原成近似长度；`Bm25Weight` 拿这个 id 索引 256 项缓存，在评分热路径上零计算得到长度归一化因子。

## 机制是什么

### 为什么 BM25 需要字段长度

BM25 的词频饱和公式里有一项 `freq / (freq + k1 * (1 - b + b * dl / avgdl))`（这正是 `bm25.rs` 里 `explain` 写的字符串），其中 `dl` 是当前文档某字段的词数、`avgdl` 是平均字段长度。它让长文档的同一个词频被打折扣。tantivy 把 `K1=1.2`、`B=0.75` 固定死（ARCHITECTURE.md 明说相关性分数不可配置），唯一运行时变化的长度项就来自 fieldnorm——公式里的 `dl` 就是 `FieldNormReader::id_to_fieldnorm(fieldnorm_id)` 解码出的近似值。所以 fieldnorm 是「长文档惩罚」的唯一数据来源——没有它，BM25 退化成纯词频计数。

字段长度在**建索引时**就确定了：分词器切出多少个 token，就是这个词数。`FieldNormsWriter::record(doc, field, fieldnorm)` 在索引文档时被调用，把整数长度压成字节存进 buffer。查询时不再重新数词，只读取这个字节。

### 一个字节装不下的长度怎么办

`FIELD_NORMS_TABLE` 是一个 256 项的 `u32` 常量数组。它的前 41 项（下标 0 到 40）恰好是 0 到 40——精确原值；从下标 41 开始变成 42、44、46、48……间隔逐渐拉大，到末项下标 255 是 `2_013_265_944`（约 20 亿）。也就是说：字段长度在 0..40 时精确存储，超过 40 后按越来越粗的刻度近似。源码的单元测试 `test_decode_code` 揭示了构造逻辑：`IDENTITY_PART = 24` 之前原值，之后用「低 3 位尾数 + 高 5 位指数」解码，`(bits | 8) << (shift - 1)` 再累加基准——这是标准的浮点式近似刻度。

### 单射的破坏：`fieldnorm_to_id` 向下取

`fieldnorm_to_id(fieldnorm)` 用 `FIELD_NORMS_TABLE.binary_search(&fieldnorm)`：若长度恰好在表里，返回它的下标；否则 `unwrap_or_else(|idx| idx - 1)`，取「比它小的最大表值」的下标。这意味着真实长度 41 会被编码成 id 40，解码回 40；长度 100 落在 96 和 104 之间，编码成 id 59（表[59]=96），解码回 96。**解码值永远 ≤ 真实长度**。测试 `test_decode_code` 明确断言 `fieldnorm_to_id(41) == 40`，且对每个 id 断言 `fieldnorm_to_id(table[id] - 1) == id - 1`、`fieldnorm_to_id(table[id] + 1) == id`。这个「向下取」是有意的：宁可低估长度（少惩罚一点），也不高估（错罚一篇其实很短的文档）。

### 读取端：一次访存 + 一次查表

`FieldNormReader::fieldnorm(doc_id)` 对 `FromData` 变体直接 `data.as_slice()[doc_id as usize]` 取出 `fieldnorm_id`，再 `id_to_fieldnorm(fieldnorm_id)` 查表还原。两个操作都是 O(1)：下标定位不解压、查表不计算。评分热路径上更常用 `fieldnorm_id(doc_id)`——它只取那个字节，不查表，因为 `Bm25Weight` 内部已经按 id 预计算好了归一化因子缓存。

<figure class="wiki-viz" data-viz="tantivy-fieldnorm-byte-array" data-kind="array-segments" data-title="每个 DocId 对应一个 fieldnorm 字节的布局"></figure>

## 数据结构长什么样

### 写入端的逐字段字节数组

`FieldNormsWriter` 持有 `fieldnorms_buffers: Vec<Option<Vec<u8>>>`，按 `field_id` 下标索引。只有 `fields_with_fieldnorm(schema)` 筛出的字段才有 buffer——条件是 `field_entry.is_indexed() && field_entry.has_fieldnorms()`。没开启的字段对应 `None`，既不占内存也不写盘。`for_schema` 用一个和字段数等长的 `Vec<Option<...>>` 初始化，开启的字段预分配 1000 字节容量。

`record(doc, field, fieldnorm)` 把新字节追加到对应 buffer：它比较 `buffer.len()` 与 `doc`，小于就先用 0 填充中间空缺（这些文档在该字段没有词），相等就直接 push `fieldnorm_to_id(fieldnorm)`，大于则 panic（`Cannot register a given fieldnorm twice`）。`fill_up_to_max_doc(max_doc)` 在收尾时把每个 buffer 补齐到段的最大文档数，保证「每个 DocId 都有一个字节」。

### 读取端的两种变体

`FieldNormReader` 包着一个 `ReaderImplEnum`，有两个变体。`FromData(OwnedBytes)` 是常规路径：一个字节一个文档。`Const { num_docs, fieldnorm_id, fieldnorm }` 是常量路径：所有文档共享同一个长度，用于没有类似度权重（不打分）或 schema 没开 fieldnorm 的场景——`FieldNormReader::constant(num_docs, fieldnorm)` 先把长度压成 id 再解码回近似值，让两条路径行为一致。`FieldNormReaders` 则是一层按字段的容器，内部 `Arc<CompositeFile>`，`get_field(field)` 按字段打开文件返回 `Option<FieldNormReader>`。

### 查找表的两段刻度

`FIELD_NORMS_TABLE` 的两段结构可以用几个采样点看清：

| id | 解码长度 | 说明 |
|---|---|---|
| 0..40 | 0..40 | 精确原值 |
| 41 | 42 | 开始近似 |
| 57 | 96 | 指数段 |
| 100 | 3_096 | 粗刻度 |
| 200 | 16_777_240 | 更粗 |
| 255 | 2_013_265_944 | 表末项 |

从 id 41 起，相邻表值的间隔从 2 逐步翻倍（2、4、8、16……），到高段一次跳几十万。这种「低段密、高段疏」的刻度符合文档长度的实际分布：绝大多数字段在几十词以内，精确存；极长的书或代码文件只要一个粗略长度，BM25 的惩罚差异已不明显。

### 为什么 buffer 用 Vec 而不是位图

字段长度不是布尔标记，一个 DocId 要占满 8 位才能表达 256 个刻度，所以不能用 `alive_bitset` 那种一位一文档的紧凑位图。但每个字段独立一段 `Vec<u8>`、按 DocId 当下标，仍是最省的结构：没有偏移表、没有块头、没有解压步骤。这与 postings 的 128 文档位打包形成对照——postings 需要跳读与块最高分，才值得付块结构的代价；fieldnorm 从不需要跳读，评分时总是按当前 DocId 顺序取值，所以一维数组就够。

### 复合文件里的字段段

`FieldNormsSerializer` 用 `CompositeWrite::for_field(field)` 为每个字段取一个独立写入器，数据体就是那段连续的字节数组。`FieldNormReaders::open` 用 `CompositeFile::open` 打开整个复合文件，`get_field(field)` 内部 `self.data.open_read(field)` 找到该字段的段再包成 `FieldNormReader`。字段号到段的映射由 CompositeFile 的索引维护，因此「哪些字段有 fieldnorm」在打开期就由复合文件的字段集合决定——这与写入端 `fields_with_fieldnorm` 的筛选结果一一对应。

### 序列化：CompositeFile 按字段分文件

`FieldNormsSerializer::serialize_field(field, data)` 通过 `composite_write.for_field(field)` 拿到该字段的写入器，直接 `write_all(data)`——每个字段的字节数组在 `.fieldnorm` 复合文件里占一段。读取端 `FieldNormReaders::open` 用 `CompositeFile::open` 打开，`get_field` 按 field 取那一段。段合并时 `FieldNormsWriter::serialize` 接收 `Option<&DocIdMapping>`，若有映射就先用 `doc_id_map.remap(buffer)` 按新 DocId 重排字节，再序列化——fieldnorm 因此跟随文档一起被重排，不会错位。

<figure class="wiki-viz" data-viz="tantivy-fieldnorm-byte-steps" data-kind="step-machine" data-title="词数超过 40 时的压缩编码过程"></figure>

## 怎么实现的

### 第一步：写入期记录每篇文档的字段词数

索引文档时，分词器产出的 token 数被作为 `fieldnorm` 传给 `FieldNormsWriter::record`。它先确认该字段有 buffer（否则什么都不做），再按 doc id 追加一个字节。中间缺失的 DocId 用 0 补——这代表「该文档这个字段一个词都没有」，而非「字段没开启」。这个 0 在 BM25 里意味着文档长度极短，若该文档命中了词会被强烈奖励，但它本来就不该命中（没词），所以是安全的。

### 第二步：整数长度压成一个字节

`fieldnorm_to_id` 用二分查找在 256 项表里定位。长度 ≤40 时精确命中表值，返回同样的下标；长度更大时落到两个表值之间，`unwrap_or_else(|idx| idx - 1)` 取前一个。整个过程是 O(log 256) = 8 次比较，在写入期每个 (doc, field) 跑一次，成本可忽略。压出来的字节直接 push 进 buffer，段内所有文档排完就是一段连续字节。

### 第三步：查表还原

`id_to_fieldnorm(id)` 就是 `FIELD_NORMS_TABLE[id as usize]`——一次数组索引。读取端 `fieldnorm(doc_id)` 把这两步串起来：先取字节，再查表。`FieldNormReader::fieldnorm_id(doc_id)` 则只做第一步，把字节直接交给 `Bm25Weight`——后者用 id 作为 256 项缓存的下标，缓存值在 weight 构造时已按 `cached_tf_component(fieldnorm, avg)` 算好（`bm25.rs` 里遍历 256 个 id、用 `id_to_fieldnorm` 还原长度后计算）。这样评分热路径上连查表都省了，只用 id 索引一次数组。

### 第四步：BM25 消费 id 的方式

`Bm25Weight::score(fieldnorm_id, term_freq)` 返回 `weight * tf_factor(fieldnorm_id, term_freq)`；`tf_factor` 用 `self.cache[fieldnorm_id as usize]` 作为归一化后的长度项。缓存的 256 个槽对应 256 个可能的 id，构造期一次算好。这就是「把计算搬到写入/构造期」的典型：查询期只有两次数组索引（缓存 + id 定位）和几次浮点乘除。

### 第五步：常量 reader 与无 fieldnorm 的回退

当相似度为 `None`（`EnableScoring::Disabled`，如 count 查询）或字段没开 fieldnorm 时，`PhraseWeight::fieldnorm_reader` 返回 `FieldNormReader::constant(reader.max_doc(), 1)`。constant 构造时先 `fieldnorm_to_id(1)` 得到 id 1，再 `id_to_fieldnorm(1)` 还原成 1，所有文档共享。这样即使不打分，评分链路也不需要为「没有 fieldnorm reader」写特例分支——用一个常量 reader 顶替，代码路径统一。

### 第六步：schema 开关决定有没有这个字节

`TextFieldIndexing::set_fieldnorms(false)` 可以在字段级别关掉 fieldnorm 存储。关掉后 `fields_with_fieldnorm` 不会为它建 buffer，`FieldNormReaders::get_field` 对它返回 `None`。这是省空间的开关：如果某字段从不用 BM25 打分（比如只做 filter 的 keyword 字段），关掉 fieldnorm 能省下每文档一字节。代价是之后若要对它做打分查询，只能拿到常量 reader，长文档惩罚失效。

<figure class="wiki-viz" data-viz="tantivy-fieldnorm-byte-diff" data-kind="state-diff" data-title="编码前后同一个字段词数的取值差异"></figure>

## 一次操作里数据怎么变

一篇文档的正文分词后得到 120 个 token，字段开启了 fieldnorm。写入时：

| 步 | 动作 | 值 |
|---|---|---|
| 1 | 分词器产出 120 个 token | fieldnorm = 120 |
| 2 | `fieldnorm_to_id(120)` 二分查找 | 表[60]=120，命中 → id 60 |
| 3 | `record(doc=7, field, 120)` | buffer[7] = 60 |
| 4 | 收尾 `fill_up_to_max_doc` | buffer 补齐到 max_doc |
| 5 | 查询 `fieldnorm_id(7)` | 取字节 60 |
| 6 | `id_to_fieldnorm(60)` | 表[60]=120（精确） |

再看一个超过精确范围的例子：另一篇文档有 5000 个词。`fieldnorm_to_id(5000)` 落在表值 4632（id 105）与 5144（id 106）之间，`unwrap_or_else(|idx| idx - 1)` 取 id 105，解码回 4632。BM25 会把它当成 4632 词的文档来惩罚，而不是真实的 5000——低估了约 7%，但排序通常不受影响，因为量级正确。

合并时，若文档 7 被映射到新段 DocId 3，`DocIdMapping::remap` 把 buffer 里第 7 个字节搬到新 buffer 第 3 位，fieldnorm 跟着文档走。没被映射（已删除）的文档字节被丢弃，空间随之回收。

### 精度损失的边界

`test_decode_code` 遍历了全部 256 个 id，验证 `id_to_fieldnorm(fieldnorm_to_id(真实值))` 的行为：对每个 id，表值本身精确往返，表值减一映射到前一个 id、加一映射回当前 id。这保证了单调性——真实长度越大，编码 id 不会变小。BM25 只需要长度的单调近似（越长惩罚越重），不要求精确值，这正是有损压缩能被接受的根因。

### 从记录到评分的一次完整往返

把前面的步骤串起来看：写入端在索引第 7 篇文档时，分词器数出 120 个 token，`fieldnorm_to_id(120)` 二分查表得 id 60，`record` 把 60 写进该字段 buffer 的第 7 个槽；段提交时 `FieldNormsSerializer::serialize_field` 把这 1000 字节（假设 max_doc=1000）整段写进复合文件。查询时 `FieldNormReaders::get_field` 打开该字段段得到 reader，评分器在第 7 篇文档命中后调 `fieldnorm_id(7)` 取出字节 60；`Bm25Weight` 用 60 索引构造期算好的 256 项缓存，取出归一化长度项与词频一起算出分数。整条链路里没有一次除法求平均长度、没有一次浮点开方、也没有解压——唯一的「计算」是写入时那 8 次比较的二分查找。

### 缺失文档的零字节

`fill_up_to_max_doc` 把没见过的 DocId 填成 0。假如第 8 篇文档这个字段一个词都没有，它的槽里是 0，`id_to_fieldnorm(0)` 还原为长度 0。若查询词恰好命中了这篇文档（这不该发生，因为没词就没有 term），BM25 会把它当成极短文档给出很高分。实际不会出问题：没有 token 就不会产生 term，这篇文档根本不会进入任何 posting 列表，fieldnorm 的 0 值只是为了让数组下标与 DocId 对齐。

## 关键取舍

**一字节 vs 四字节。** 每文档每字段省 3 字节，百万文档乘以字段数省下几十 MB；代价是长度只能取 256 个近似值。BM25 对长度的敏感度本来就低（b=0.75 且经过平均长度归一化），这点精度损失换来的空间收益非常划算。

**精确小值 + 指数大值 vs 统一刻度。** 0..40 原样存让常见短文档完全精确，高段指数刻度让极端长文档仍有合理量级。若统一用线性刻度，要么短文档分辨率不够，要么装不下 20 亿的长度。

**向下取 vs 四舍五入。** `fieldnorm_to_id` 用 `idx - 1` 保证解码值 ≤ 真实值。宁可低估长度（少罚）也不高估（错罚）——因为 BM25 的高估会把一篇其实相关的短文档错误排在后面，代价更大。

**常量 reader vs Option 分支。** 用 `FieldNormReader::constant` 顶替缺失的 fieldnorm，让评分链路不必到处判 `Option`，代码路径统一；代价是没开 fieldnorm 的字段打分时长度恒为 1，长文档惩罚失效——但这也是用户关掉 fieldnorm 时该承担的后果。

## 边界与常见误解

**误解一：以为 fieldnorm 存的是词频。** 不是。它存的是「该字段一共有多少词」（字段长度），不是某个词的出现次数；词频 `term_freq` 存在 posting 里，两者独立。

**误解二：以为一个字节精确表示长度。** 只有 0..40 精确；更大长度是指数近似，且解码值 ≤ 真实值。`FIELD_NORMS_TABLE` 末项是 `2_013_265_944`，远超一字节能精确表达的范围。

**误解三：以为 `fieldnorm_to_id` 是单射。** 源码注释明说「This function is not injective」。多个真实长度映射到同一 id，这是有损压缩的必然结果。

**误解四：以为没开 fieldnorm 的字段也能正常打分。** 不能精确打分。没开时 `get_field` 返回 `None`，走 `FieldNormReader::constant`，所有文档长度当 1，长文档惩罚失效。

**误解五：以为读取 fieldnorm 需要解压。** 不需要。`FromData` 变体把字节数组直接 mmap，`data.as_slice()[doc_id]` 一次访存，没有位包解压环节——这跟 postings 的块压缩形成鲜明对比。

**误解六：以为合并时 fieldnorm 不参与重排。** 参与。`FieldNormsWriter::serialize` 收到 `DocIdMapping` 时先 `remap` 字节数组再写盘，否则合并后长度会和文档错位。

**误解七：以为 id 是 u32。** `fieldnorm_id` 是 `u8`，取值 0..255，正好对应表的 256 项。这也是它能「一字节存下」的直接原因。

**误解八：以为 decoding 总是精确。** 只有表里的 256 个值精确；真实长度落在表值之间时向下取。也就是说 `id_to_fieldnorm(fieldnorm_to_id(x)) <= x` 恒成立，等号只在 x 本身是表值时成立。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/fieldnorm/code.rs` | `FIELD_NORMS_TABLE` / `fieldnorm_to_id` / `id_to_fieldnorm` | 256 项查找表与双向转换 |
| `src/fieldnorm/writer.rs` | `FieldNormsWriter` | 逐文档记录并压缩成一个字节 |
| `src/fieldnorm/reader.rs` | `FieldNormReader` | 按下标直接取值、查表还原 |
| `src/fieldnorm/serializer.rs` | `FieldNormsSerializer` | 写入 CompositeFile 的字段段 |
| `src/query/bm25.rs` | `Bm25Weight` / `cached_tf_component` | 按 id 预计算 256 项长度因子 |

## 参考

- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)：`src/fieldnorm` 下的编码、读写与查找表实现。
- [tantivy ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：fieldnorm 「approximately compressed over one byte」的设计说明。
- [Okapi BM25 的 Wikipedia 条目](https://en.wikipedia.org/wiki/Okapi_BM25)：字段长度归一化在评分公式中的位置。
- [Lucene 的 norms 编码](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/codecs/lucene90/package-summary.html)：同类「单字节有损长度」方案的对照。

## 与主核 / AI 的关系

主核行存里每个字段值是变长存储的，tantivy 的 fieldnorm 是定长一字节的有损摘要；两者代表「精确但占空间」与「近似但极省」的取舍。

1. **近似摘要要保单调性。** fieldnorm 解码值永远 ≤ 真实长度且随长度单调不减，所以 BM25 的排序方向不会错。AI 特征库若对计数类特征做量化，同样应保单调，否则排序/阈值判断会反转。
2. **把查表放进写入期。** `fieldnorm_to_id` 在写入时算一次，查询时只剩数组索引；256 项缓存又在 weight 构造期算好。这种「多次读、一次写」的预计算模式适合读多写少的检索服务。
3. **默认值即产品决策。** fieldnorm 默认开启一字节压缩是 tantivy 的选择；关掉它省 space 但丢排序质量。这类开关应在 schema 层显式暴露并说明代价，而不是藏在实现细节里。
