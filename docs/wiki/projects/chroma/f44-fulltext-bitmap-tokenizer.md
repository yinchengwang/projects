---
project: chroma
feature: fulltext-bitmap-tokenizer
title: FullText 位图索引与分词：把文本切成桶，再用 RoaringBitmap 做交并
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/fulltext/tokenizer.rs
    symbols: [WordAnalyzer, tokenize_document, plan_query, DocumentTokens, QueryPlan, TokenLookup, hash_token, hash_transition]
  - path: rust/index/src/fulltext/bitmap_index.rs
    symbols: [FullTextBitmapWriter, FullTextBitmapReader, add_document, delete_document, search, write_to_blockfiles, trigram_resolve]
  - path: rust/index/src/fulltext/types.rs
    symbols: [DocumentMutation, FullTextIndexWriter, FullTextIndexReader, handle_batch]
---

# FullText 位图索引与分词：把文本切成桶，再用 RoaringBitmap 做交并

## 先讲个场景

用户在 Chroma 集合里存了一批文档，每条文档附带一段正文，然后想问「哪些文档同时包含 hello 和 world」。向量索引在这里帮不上忙：它回答的是「哪个向量离查询向量最近」，靠的是 HNSW 图游走或 SPANN 分区中心，比较的是 f32 距离；而这个问题要回答的是「哪个文档的词集合覆盖了查询词」，是自集合运算。两者的输入、索引结构、打分方式完全不同。

Chroma 的做法是把文本索引做成另一套独立的段：分词器先把文档拆成词元，词元经 Murmur3 哈希落成数字桶 id，每个桶维护一个「哪些文档含它」的 RoaringBitmap；查询时把查询词也拆成桶，再把各桶的文档位图取交集。一个只存 vec 距离的 HNSW 索引不可能回答这个问题，所以它需要一条与向量检索并行的路径——这正是这一页要讲清楚的分野。

更微妙的是前缀与模糊匹配：用户搜 `wor` 希望命中 `world`。分词器为此额外建了 trigram（三元字符）倒排与相邻词转移位图，把「字符串相似度」也变成了位图交并。整条链路里没有一个地方计算浮点距离，所有判定都落在位图的与、或、空集检查上。

## 一句话职责

`WordAnalyzer` 把文本切成 `DocumentTokens`（桶 id、trigram、相邻转移）与 `QueryPlan`（直接桶查找或 trigram 解析、转移哈希），`FullTextBitmapWriter` 把这三类信息攒成 delta 写进 blockfile，`FullTextBitmapReader::search` 执行查询计划：先解析每个词的候选桶并用转移位图过滤，再加载文档位图跨词求交，返回候选文档集合。

## 机制是什么

### 两条分析流水线

`WordAnalyzer::new(hash_bits)` 构造两条 tantivy `TextAnalyzer`。词流水线是 `SimpleTokenizer → LowerCaser → RemoveShortFilter(min_length=3) → RemoveLongFilter(limit=128)`：先按标点切词并转小写，再丢掉不足 3 字符的短词和超过 128 字符的长串。trigram 流水线是 `NgramTokenizer(3,3)`，输入已经是小写词，不再加过滤器。常量 `TRIGRAM_LENGTH=3`、`MAX_TOKEN_LENGTH=128`、`DEFAULT_HASH_BITS=24`、`HASH_SEED=0x5f3759df`、`TRANSITION_CHARS=2` 都固定写在源码里——注释明确说改 hash seed 或 transition 宽度会让所有存量 blockfile 失效。

### 文档侧：从文本到三组数字

`tokenize_document` 先切词，再对每个词算 `hash_token`（Murmur3 固定种子后对 `num_buckets` 取模），把桶 id 去重排序写进 `buckets`。每个唯一词的 trigram 按位置写成 `(trigram, key, bucket_id)`：首 trigram 是 key=0、中间是 key=1、末 trigram 是 key=2；只有一个 trigram 的词同时 emit key=0 和 key=2。相邻两词再算 `hash_transition`：取前词末 2 字符、后词首 2 字符，中间插一个 0 字节分隔，Murmur3 后取模。最后产出的 `DocumentTokens` 只有数字与短字符串，不含任何原始词频或位置浮点值。

### 查询侧：直接桶与 trigram 两条查找

`plan_query` 根据词在查询串里的边界决定查找方式：若词贴着查询开头（`offset_from == 0`），用 `Trigram` 查找；若贴着结尾（`offset_to == query.len()`），也用 `Trigram`；中间的词用 `Direct(bucket_id)`。只有一个词且两端都贴边时 `singleton=true`，这时单 trigram 查询不会误判成首尾位置。查询词之间的相邻对算成 `transitions`，交给 reader 做位置过滤。空查询或全被短词过滤器吃掉的查询返回 `NoSelectiveToken`。

### 写侧：三张 delta 表按分区落盘

`FullTextBitmapWriter` 持有三张 `DashMap` 累加器：`token_deltas`（每桶的 adds/deletes 文档位图）、`transition_deltas`（每转移的文档 adds/deletes 与桶 adds）、`trigram_deltas`（每 trigram 的 prefix/infix/suffix 桶位图）。`add_document` 只改内存：桶的删除位先清掉再加插入位，这样同 id 重加能覆盖旧删除；`delete_document` 只动桶与转移的文档位图，trigram 与转移桶位图故意留成过期值——它们是候选集的过度估计，宁可多取不可漏。`write_to_blockfiles` 按四个逻辑分区顺序写：token 桶位图、转移文档位图、转移桶位图、trigram 桶位图，全部塞进同一个 `u32 → RoaringBitmap` blockfile。

<figure class="wiki-viz" data-viz="chroma-ft-steps" data-kind="step-machine" data-title="一篇文档从切词到三张位图逐步改了哪些字段"></figure>

### 读侧：两级过滤再求交

`search` 分两段。第一段解析每个查询词的候选桶：`Direct` 直接构一个单元素位图，`Trigram` 走 `trigram_resolve` 按 trigram 在词内的位置选择 key 子集，每个 trigram 内做或、跨 trigram 做与；若相邻词之间有转移，前一个桶集与当前桶集都与该转移的桶位图取与，任一桶集变空立刻返回空结果。第二段按存活桶加载文档位图：每个桶集内部各桶取或，再跨词与转移文档位图取与。为了少扫大位图，代码先按位图长度升序排，再 `reduce(BitAnd::bitand)`——最短的先参与，交集越算越小。

### 为什么是两套索引

向量检索的「相似」是距离函数 `DistanceFunction` 在 f32 上算出来的标量；全文检索的「匹配」是 RoaringBitmap 上的集合运算。前者要近似最近邻、允许召回损失，后者要求词集合精确覆盖、只把 trigram 当作过度估计的候选过滤器。HNSW 的邻域无法按词跳转，位图也无法按距离排序——这就是它们必须是两条独立路径的根本原因，不是实现偷懒。

## 数据结构长什么样

### DocumentTokens 的三个字段

`DocumentTokens` 是文档侧唯一产物：`buckets: Vec<u32>` 是排序去重的桶 id；`trigrams: Vec<(String, u32, u32)>` 每项含 trigram 字符串、位置 key、目标桶 id；`transitions: Vec<(u32, u32, u32)>` 每项含转移哈希、前桶、后桶。三者都是扁平 Vec，没有树或嵌套 map——写侧拿到后直接按 key 分组累加。单 trigram 词 emit 两次（key=0 与 key=2）是这里唯一的重复形态。

### QueryPlan 的三个字段

`QueryPlan` 含 `lookups: Vec<TokenLookup>`、`transitions: Vec<u32>`、`singleton: bool`。`TokenLookup` 只有两种变体：`Direct(u32)` 表示桶 id 已知，`Trigram(Vec<String>)` 表示要靠 trigram 索引反查桶。位置信息不显式存字段，而是靠 `lookups` 的下标（首/尾/中间）与 `singleton` 共同决定读哪些位置 key——这是一处省字段的设计，也意味着调用方不能随意重排 lookups。

### blockfile 的 32 位 key 布局

`bitmap_index.rs` 顶部注释给出 key 布局：`[partition:2][id:24][chunk:6]`。常量 `CHUNK_BITS=24`、`CHUNK_SHIFT=6`、`MAX_CHUNK=63`。文档位图按 2 的 24 次方文档 id 切成 16M 一段，key 低 6 位是 chunk 号；高 2 位分区标记把四类数据放进互不重叠的键范围：`prefix=""`、`keys [0, 2^30)` 是 token 桶文档位图；`[2^30, 2^31)` 是转移文档位图；`[2^31, 2^31+2^24)` 是转移桶位图（不分 chunk）；`prefix="{trigram}"`、`key 0/1/2` 是 trigram 位置桶位图。一个 32 位整数就装下了分区、桶 id、chunk 三件事，不需要额外的键结构。

### 三张 delta 的字段差异

`TokenDelta` 只有 `adds` 与 `deletes` 两个 `RoaringBitmap`；`TransitionDelta` 有 `bucket_adds`、`doc_adds`、`doc_deletes` 三个；`TrigramDelta` 有 `infix`、`prefix`、`suffix` 三个。删除文档时只动两类位图：token 与 transition 的文档位加删除标记，trigram 与 transition 的桶位图不回收。这个不对称是刻意的——桶位图只用来决定「要不要去看这个桶」，多保留一个桶只会多读一次文档位图，不会把不该命中的文档放进来。

### RoaringBitmap 的角色

所有值都是 `roaring::RoaringBitmap`，存进 blockfile 的 value 类型统一是 `RoaringBitmap`。稀疏文档集合用 Roaring 的容器压缩，密集时退化为位图容器，交并运算在容器层完成。读侧 `get_doc_bitmap` 用 `get_range` 把某桶的全部 chunk 一次读出再逐块取或；`get_id_bitmap` 用点读取单个转移桶位图。一个是范围读、一个是点读，对应上面「分 chunk」与「不分 chunk」两种布局。

### 为什么 key 布局能省掉标签字段

这四类数据若各建一个 blockfile，就要维护四个文件 id 与四套 flusher，段层还得记住每个 id 对应哪类索引。现在靠 32 位 key 的高 2 位做分区，靠 `prefix` 字符串区分 trigram，一个 blockfile 就能同时装四类值；`FullTextBitmapFlusher` 只需持有底层 `BlockfileFlusher`，`id()` 与 `prefix_path()` 直接转发。代价是 key 的位布局变成格式契约：`CHUNK_BITS`、`CHUNK_SHIFT`、`TRANSITION_DOC_FLAG`、`TRANSITION_BUCKET_FLAG` 四个常量任何一个改动，都会让存量 blockfile 里的 key 解析错位，而不是得到一条清楚的报错。这也解释了为什么这些常量都写成 `const` 并配大段注释——它们是磁盘格式的一部分，不是运行期可调参数。

### 三张 delta 的生命周期

`token_deltas`、`trigram_deltas`、`transition_deltas` 都包在 `Arc<DashMap<...>>` 里，意味着 `FullTextBitmapWriter` 可以 clone 后并发写不同文档，各线程只锁自己命中的 key 分片。三张表的条目数都不等于文档数：`token_deltas` 的键空间是桶，`trigram_deltas` 的键空间是三元字符串，`transition_deltas` 的键空间是转移哈希。写完后 `write_to_blockfiles` 按顺序 `remove` 已消费的 delta 条目——这既避免重复写盘，也让同一 writer 在 commit 前不会把旧 delta 再合并一次。删除请求与插入请求因此能在一批里按先后顺序折叠进同一张表，最终只落一次盘。

<figure class="wiki-viz" data-viz="chroma-ft-timeline" data-kind="timeline-gantt" data-title="分词、攒 delta、落盘、查询四条工作线在一次写入与查询中的重叠"></figure>

## 怎么实现的

### tokenize_document 的去重与位置发射

切词后代码用 `HashSet<u32>` 做桶去重：`seen.insert(bucket)` 为真时才 emit 该词的 trigram，这样重复词不会重复写 trigram 表；但 transitions 是在 `prev` 上逐对算的，重复词相邻仍会产生转移条目。桶 id 最后从 `seen` 收进 Vec 并 `sort_unstable`，保证写侧遍历顺序稳定。trigram 的位置 key 由 `emit_trigrams` 决定：单个 trigram 发 0 与 2 两条，多 trigram 首 0、尾 2、中间 1。

### hash_transition 的字节拼接

转移哈希不是简单拼接两个字符串：代码开了 `CAP = TRANSITION_CHARS*4*2+1` 的定长字节缓冲，先把前词末 2 字符的 UTF-8 字节拷进去，中间写 0，再拷后词首 2 字符，然后对整个 `buf[..len]` 做 Murmur3 取模。0 分隔符保证「ab|c」与「a|bc」不会撞成同一个键。注释说明 2 字符是基准测试后的选择：用 bigram 比 trigram 索引小 28–33%，精度损失不超过 1.3%。

### add_document：先把删除位清掉

写入某个桶时，代码先 `entry.deletes.remove(offset_id)` 再 `entry.adds.insert(offset_id)`。顺序很关键：如果同一个文档 id 在同一批里先删后加，删除位会被这次插入抵消，最终状态是「存在」。反过来 `delete_document` 先 `adds.remove` 再 `deletes.insert`。这种「后写覆盖前写」的语义靠两个位图配合完成，不需要去旧 blockfile 里查当前值。

### write_to_blockfiles 的四趟顺序

四趟分别由 `write_token_buckets`、`write_transition_docs`、`write_transition_buckets`、`write_trigrams` 执行，顺序与 key 分区一致，满足 blockfile 对 `(prefix, key)` 有序写入的要求。每趟先从 `old_reader` 预加载要改的 key（`load_keys`），再把旧位图与新 delta 做 `|=` / `-=` 合并。若没有旧 reader（新建段），从空 `RoaringBitmap` 起。

### write_doc_bitmap 的切块

文档位图写盘时按 `a >> CHUNK_BITS == b >> CHUNK_BITS` 把有序文档 id 切成 chunk 组，每组单独构一个 `RoaringBitmap`，以 `flag | (id << CHUNK_SHIFT) | chunk` 为 key 写一条。这样单个桶横跨多个 16M 区间时会拆成多条记录，避免一个 value 装下上亿文档。读侧 `get_doc_bitmap` 用 `lo = flag | (id << CHUNK_SHIFT)`、`hi = lo | MAX_CHUNK` 的范围读把它们全取回来取或。

### search 的预加载策略

`search` 一开始就把所有转移的两类位图（文档位、桶位）批量 `load_keys`，避免第二段解析时反复点查。第一段逐词解析时，若某词的桶集为空立即返回空——这是最便宜的短路。第二段在加载文档位图前，为每个桶展开全部 chunk key 再一次性 `load_keys`，把随机点读压成一批预取。

### trigram_resolve 的位置 key 选择

这个函数是前缀/后缀匹配的关键。它把 trigram 序列按 `(i==0, i==last)` 分四种情况：首尾同时满足读 `[0,1,2]`；只为首时看 `is_suffix`，真则只读 `[0]`，假则读 `[0,1]`；只为尾时看 `is_prefix`，真则只读 `[2]`，假则读 `[1,2]`；中间只读 `[1]`。每个 trigram 内把选中的 key 取或，跨 trigram 取与。`is_prefix` / `is_suffix` 由 `plan_query` 的边界判定传入，`singleton` 时两者都不置位，于是首尾 trigram 走 `[0,1,2]` 的全集。

### 转移过滤发生在桶集层面

拿到某词的桶集后，若它不是第一个词，就用前一个转移的桶位图同时收窄「前一个词的桶集」与「当前词的桶集」：`*prev &= bkt_bm; buckets &= bkt_bm`。这一步在文档位图加载之前，把不可能相邻的桶直接剔除。转移的文档位图则留到第二段，与词文档位图一起取交，保证最终文档里真的出现这两个相邻词。

### 最小位图优先的求交

每个词生成一个文档位图（该词所有桶的文档位取或），所有转移的文档位图也追加进来。代码按 `bm.len()` 升序排序后 `reduce(BitAnd::bitand)`。Roaring 的交运算成本近似正比于较小集合，先按最短的做能 rapid 缩小中间结果。若任何一个位图为空，同样立即返回空结果。

### 与 trigram 老索引的关系

`fulltext/types.rs` 里还有一套 `FullTextIndexWriter` / `FullTextIndexReader`，走 `NgramTokenizer` 与 `TokenInstance` 位置编码，`DocumentMutation` 有 Create/Update/Delete 三态。段层 `blockfile_metadata.rs` 的 `FtsIndexWriter` 枚举同时挂了 `Trigram(FullTextIndexWriter)` 与 `TokenBitmap(WordAnalyzer, FullTextBitmapWriter)` 两种实现。这一页讲的是后者，前者是保留的另一套全文实现，两者的 blockfile 产物不互通，不要混着读。

<figure class="wiki-viz" data-viz="chroma-ft-matrix" data-kind="matrix-grid" data-title="查询边界与 trigram 位置 key、以及删除后各张位图是否回收的判定矩阵"></figure>

## 一次操作里数据怎么变

设文档 id=7，正文是 `hello world`，`num_buckets = 2^24`，哈希结果记为 `H(hello)=100`、`H(world)=200`、`H(llo|wor)=300`。

1. `tokenize_document("hello world")`：词流水线产出 `hello`、`world`；两者都超过 3 字符、不足 128，保留。`buckets=[100,200]`（假设哈希后升序）。
2. trigram：`hello → hel(0), ell(1), llo(2)`；`world → wor(0), orl(1), rld(2)`，各条目带自己的桶 id。`transitions=[(300,100,200)]`，其中 300 由 `llo` 的末 2 字符与 `wor` 的首 2 字符哈希得到。
3. `add_document(7, tokens)`：`token_deltas[100].adds` 与 `[200].adds` 插入 7；`trigram_deltas["hel"].prefix` 等三张位置位图插入 100/200；`transition_deltas[300].doc_adds` 插入 7，`bucket_adds` 插入 100 与 200。
4. `write_to_blockfiles`：四趟按 key 顺序写。token 桶 100 的文档位图 key 是 `100 << 6 | 0 = 6400`；转移文档位图 key 是 `TRANSITION_DOC_FLAG | (300 << 6) | 0`；转移桶位图 key 是 `TRANSITION_BUCKET_FLAG | 300`；trigram `hel` 以 `prefix="hel"`、key=0 写一条只含桶 100 的位图。
5. 查询 `hello world`：`plan_query` 得到 `lookups=[Trigram([hel,ell,llo]), Trigram([wor,orl,rld])]`（两端都贴边）、`transitions=[300]`、`singleton=false`。`trigram_resolve` 对首词读 `[0,1]`、对尾词读 `[2]` 开头的集合，各自解析出桶 100 与 200。
6. 转移过滤：第一个词无前置转移；第二个词用 `bkt_bm(300)` 收窄，桶 100 与 200 都在该位图里，存活。文档位图加载后桶 100 含 {7}，桶 200 含 {7}，转移文档位图含 {7}，三者取交得 {7}。
7. 若随后 `delete_document(7, tokens)`：`token_deltas[100].adds` 去掉 7、`deletes` 加入 7；转移文档位同样翻转；但 trigram 桶位图与转移桶位图不变——它们还是 {100,200}。下一次查询仍会去读这两个桶的文档位图，只是取到的位图已不含 7，最终结果为空。

三点不变式：**桶位图可以过度估计、文档位图必须精确**；**删除只改文档位图、不改桶位图**；**写入 key 必须按分区有序**，否则 blockfile 的顺序写约束会失败。

把同样的流程放到前缀查询 `hello wor` 上，能看清 trigram 位置 key 的实际作用。查询串首词 `hello` 贴开头，走 `TokenLookup::Trigram(["hel","ell","llo"])`，`is_prefix` 为真、`is_suffix` 为假，`trigram_resolve` 对首 trigram `hel` 读 key `[0,1]`、中间 `ell` 读 `[1]`、末 `llo` 读 `[2]`；三段各自解析出桶 100 后取交，仍得 {100}。尾词 `wor` 贴结尾，`is_suffix` 为真，`wor` 作为首 trigram 只读 key `[0]`，解析出桶 200。两个词之间的转移哈希由 `hello` 末 2 字符 `lo` 与 `wor` 首 2 字符 `wo` 算出，桶位图里装着 {100,200}，两个词集都在其中，存活。第二段文档位图相交得到 {7}，与整词查询一致，但走的是完全不同的桶解析路径。

再看一个会短路的例子。若查询里有三个词，第二个词的所有 trigram 都解析出空桶集（比如生僻拼写没建过索引），`search` 在第一段的循环里 `buckets.is_empty()` 处直接返回空结果——转移位图与文档位图一个都不会加载。这就是为什么查询阶段先解析桶、后加载文档：把最便宜的空集判定放在最前面，对象存储读被完全省掉。

还要说明位置过滤与打分的关系：全文查询返回的 `RoaringBitmap` 只是候选文档集合，它不排序、不打分。若用户既要文本条件又要向量相似度，调用方得把这个集合当作过滤掩码交给向量侧（段层的 bloom/record 过滤或 knn filter），再按距离排序。位图交集里「所有文档平权」，这是它与向量检索最本质的语义差异，也是两套索引不能合并的直接原因。

## 关键取舍

**哈希桶换词表。** 词直接做 key 会膨胀字符串索引，Murmur3 取模把词压进 24 位桶空间，代价是不可避免的哈希碰撞——两个不同词可能共享桶，查询时会多读一些文档位图，再由精确阶段兜底。源码注释强调种子固定，说明这个碰撞分布是索引的一部分，不能升级时随便换。

**trigram 过度估计换前缀能力。** 首尾词走 trigram 反查让 `wor` 能命中 `world`，但 trigram 桶位图在删除后不回收，会产生已删词仍被查的假候选。作者选择接受这些假候选，因为文档位图的交集最终会把它挡掉，而维护精确桶位图需要额外一次写盘与更复杂的删除语义。

**16M 分 chunk 换单值体积。** 文档位图按 24 位 id 切段，避免一个桶的 value 无限增长；代价是读一个桶要走范围读并把多块取或。对稀疏桶通常只落一个 chunk，范围读退化为点读。

**两套全文实现并存。** `TokenBitmap` 与 `Trigram` 分别对应 `bitmap_index.rs` 与 `types.rs`，段层用枚举分别持有。这让迁移可以渐进，但读者必须先看 `FtsIndexWriter` 的变体才知道当前集合用的是哪套索引。

## 边界与常见误解

**误解一：以为全文检索走的也是 HNSW。** 不是。这里没有任何向量、距离或图游走，索引是 `u32 → RoaringBitmap` 的 blockfile，查询是位图交并。它与向量检索在同一集合里并存，但产物登记在不同 file_path 下。

**误解二：以为 trigram 是精确匹配。** 不是。trigram 桶位图只提供候选桶，删除文档后故意不回收，所以它是过度估计；精确性靠第二段的文档位图交集恢复。把它当精确倒排会误判「查到了就是删失败」。

**误解三：以为 `RemoveShortFilter` 会丢掉所有短查询。** 它丢的是索引与查询两侧同样被过滤的短词：文档侧不足 3 字符的词不建桶，查询侧同样被丢。若查询全是短词，`plan_query` 返回 `NoSelectiveToken`，而不是静默返回空结果——调用方能区分「查询无选择性」与「确实没有命中」。

**误解四：以为 key 的高 2 位只是分区装饰。** 它们把四类位图放进互不重叠的整数区间，让一块 blockfile 能同时承载四类数据而不用额外标签字段。改动 `TRANSITION_DOC_FLAG` 或 `TRANSITION_BUCKET_FLAG` 会让存量 key 全部错位。

**误解五：以为 `TokenBitmap` 就是唯一的全文实现。** 段层 `FtsIndexWriter` 还有 `Trigram` 变体，走 `TokenInstance` 位置编码与 ngram 索引。两套接不同的 blockfile，读侧也分 `FtsIndexReader` 的两个变体，不能互换。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/fulltext/tokenizer.rs` | `WordAnalyzer::tokenize_document` / `plan_query` | 文档与查询两侧的分词与数字键生成 |
| `rust/index/src/fulltext/tokenizer.rs` | `DocumentTokens` / `QueryPlan` / `TokenLookup` | 写侧与读侧各自持有的扁平产物结构 |
| `rust/index/src/fulltext/bitmap_index.rs` | `FullTextBitmapWriter` / `add_document` / `write_to_blockfiles` | 三张 delta 与四趟有序落盘 |
| `rust/index/src/fulltext/bitmap_index.rs` | `FullTextBitmapReader::search` / `trigram_resolve` | 两级过滤与最小位图优先求交 |
| `rust/index/src/fulltext/types.rs` | `FullTextIndexWriter` / `DocumentMutation` | 并存的 trigram 全文实现与三态变更 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/fulltext/` 下的 tokenizer、bitmap_index、types 与 README 是本页机制与 key 布局的出处。
- [tantivy 分词器文档](https://docs.rs/tantivy/latest/tantivy/tokenizer/index.html)：`SimpleTokenizer`、`LowerCaser`、`NgramTokenizer`、`RemoveLongFilter` 的组合方式来自这里。
- [RoaringBitmap 论文与实现](https://roaringbitmap.org/)：位图压缩容器的交并运算是全文候选集合求交的底座。

## 与主核 / AI 的关系

主核若要做混合检索，这一页最值得借鉴的是**把文本匹配降维成整数键加集合运算**：字符串比较只在分词期发生一次，查询期完全在整数位图上跑，这让它能直接复用 blockfile 的范围读与缓存，不必再建一套倒排文件格式。其次是**过度估计与精确判定的分层**：桶位图允许脏、文档位图必须准，把删除的代价从「全索引重写」降到「只改文档位」。这种分层对任何带删除的近似索引都适用。

对 AI 应用而言，全文支路常用来给向量检索补关键词硬约束。「包含某精确标识符」这类条件向量检索做不了，必须靠这条位图路径；而 agent 生成的查询词往往带前后缀，trigram 的位置 key 选择就决定了召回边界。使用时要注意：桶位图的过度估计会让过滤条件看起来「命中了」，但真正的结果以文档位图交集为准——调试时若只看桶层，会误判删除没生效。另外，hash seed 与 transition 宽度是索引格式的一部分，升级时不能当作可调参数随手改，否则存量集合的全文索引会整体失效。
