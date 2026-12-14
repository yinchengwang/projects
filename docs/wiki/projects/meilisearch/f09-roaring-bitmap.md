---
project: meilisearch
feature: roaring-bitmap
title: 文档位图的 Roaring 编码：倒排集合怎么压、交集怎么算、规模上去为什么还扛得住
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/heed_codec/roaring_bitmap/cbo_roaring_bitmap_codec.rs
    symbols: [CboRoaringBitmapCodec, THRESHOLD, serialized_size, serialize_into_writer, deserialize_from, intersection_with_serialized, merge_deladd_into]
  - path: crates/milli/src/heed_codec/roaring_bitmap/bo_roaring_bitmap_codec.rs
    symbols: [BoRoaringBitmapCodec, serialize_into, bytes_decode]
  - path: crates/milli/src/heed_codec/roaring_bitmap/roaring_bitmap_codec.rs
    symbols: [RoaringBitmapCodec]
  - path: crates/milli/src/update/new/merger.rs
    symbols: [merge_cbo_bitmaps, Operation, EntryStatus]
  - path: crates/milli/src/search/new/db_cache.rs
    symbols: [get_value, get_value_from_keys, get_value_length, MergeCboRoaringBitmaps]
  - path: crates/milli/src/search/new/resolve_query_graph.rs
    symbols: [compute_query_term_subset_docids, compute_query_term_subset_docids_within_field_id]
  - path: crates/milli/src/search/new/exact_attribute.rs
    symbols: [FieldCandidates, MultiOps]
---

# 文档位图的 Roaring 编码：倒排集合怎么压、交集怎么算、规模上去为什么还扛得住

## 先讲个场景

一篇文档含某个词，就用它的内部 docid（一个 `u32`）代表；一个词对应一堆文档，就是一堆 `u32` 的集合。最朴素的存法是把这些整数排好序写进 LMDB，但真实语料里这个集合很奇怪：一篇热门词可能命中几十万个连续编号的文档，一篇冷门词可能只命中零散几个编号。定长整数数组在前者上浪费空间（每个 id 都要 4 字节），普通 `HashSet` 又没法直接做快速集合运算。meilisearch 的选择是**RoaringBitmap**：把 32 位整数按高 16 位切成桶，每个桶内根据密度选 array 或 bitmap 容器——稀疏时存整数数组、密集时存 2^16 位的位图。在这个基础上，milli 又套了一层条件编码 `CboRoaringBitmapCodec`：集合元素不超过 7 个时直接用字节序写整数，连 Roaring 的头部都省了。这一页讲这套位图怎么编码、交集怎么算，以及为什么文档数涨上去后它仍然可用。

查询侧的体感是：搜两个词 `A AND B`，引擎并不把两篇文档列表拉回应用层逐个比对，而是取两张位图做按位与；facet 过滤、精确属性匹配、过滤表达式求值也都在位图上做集合运算。清单把这件事拆成三张图——容器层次解释「为什么省内存」、交集步骤解释「为什么 AND 快」、体积与延迟曲线解释「为什么大规模仍可承受」——本页按这三个问题展开。

## 一句话职责

把每个词对应的文档集合编成条件压缩的 Roaring 位图（`CboRoaringBitmapCodec`），小集合走裸字节序、大集合走 Roaring 的 array/bitmap 混合容器；查询时直接在序列化字节或解码后的位图上做并交差，让布尔检索与过滤都退化成按段的位运算。

## 机制是什么

### RoaringBitmap：按高 16 位切桶，桶内按密度选容器

RoaringBitmap 的基本思路是把 `u32` 写成「高 16 位 + 低 16 位」。高 16 位相同的 id 进同一个桶（key），每个桶只处理低 16 位的 65536 个可能值。桶内有两种容器：元素少时用 **array 容器**，直接存排序后的低 16 位整数（每个 2 字节）；元素多到一定程度时用 **bitmap 容器**，用 2^16 位（8 KB）的位图表示哪些低 16 位出现。临界点由 roaring crate 决定（约 4096 个元素）——超过它，数组要 8192 字节、位图也是 8192 字节，但位图的按位运算是 O(1) 的字宽批量操作，更划算。

这正好匹配倒排集合的两种极端。热门词的文档 id 往往连续密集，落进 bitmap 容器后每个桶只花 8 KB，不随命中数线性增长；冷门词的 id 零星散落，array 容器只按实际元素数付费。`crates/milli/Cargo.toml` 依赖 `roaring = "0.4.7"` 对应的 crate 提供了 `RoaringBitmap` 与 `MultiOps` 等运算——milli 不自己实现位图内核，只在它与 LMDB 之间加一层编解码。

<figure class="wiki-viz" data-viz="meilisearch-roaring-bitmap-containers" data-kind="struct-layout" data-title="Roaring 位图里桶与 array/bitmap 容器的层次结构"></figure>

### 条件编码：7 个元素是Roaring 头部的盈亏平衡点

`CboRoaringBitmapCodec` 是 milli 自有的「条件位图编解码器」（Cbo = conditional bitmap ordering）。`THRESHOLD = 7` 注释写得很直白：超过 7 个 `u32` 时，用字节序编码会比重 Roaring 编码更大，而 7 也是「仅凭字节长度就能判断用了哪种编码」的分界点。

- 编码 `serialize_into_writer`：若 `roaring.len() <= 7`，逐个 `write_u32::<NativeEndian>` 写原生字节序整数；否则 `roaring.serialize_into(writer)` 写标准 Roaring 字节。
- 解码 `deserialize_from`：若 `bytes.len() <= 7 * 4 = 28`，就按 `read_u32::<NativeEndian>` 循环读整数逐个 `insert`；否则 `RoaringBitmap::deserialize_unchecked_from(bytes)` 快速复原。
- 长度判断是安全的：7 个整数最多 28 字节，而一个带头部的 Roaring 编码至少比 28 字节长——注释明确说「we are able to determine the encoding used only by using the array of bytes length」。

为什么是原生字节序而不是大端？因为这份字节只在本机 LMDB 里读写、不跨机器传输，`NativeEndian` 省掉字节序转换；真正需要稳定格式的是 Roaring 标准编码那条路径。`serialized_size(roaring)` 按同样规则预估容量，避免 `Vec` 反复扩容。相邻的 `BoRoaringBitmapCodec` 是「总是字节序」的极端版本（`serialize_into` 直接把所有整数 `to_ne_bytes`），`RoaringBitmapCodec` 则是「总是 Roaring」的极端版本——三者在同一子目录 `heed_codec/roaring_bitmap/` 里，按场景选用。

### 不是存最终位图，而是存 DelAdd 增量与旧位图合成的结果

位图在索引里不是「写入即最终值」。文档更新时，`f07` 讲的抽取器对旧内容 `insert_del_u32`、对新内容 `insert_add_u32`，同一 key 下记录「要删哪些 docid、要加哪些 docid」。归并阶段 `merge_cbo_bitmaps(current, del, add)` 把这三者合成一个 `Operation`：

- 库中无旧值、只有 add：`Write { bitmap: add, status: Created }`；
- 有旧值、无 del、有 add：`current | add`（`Updated`）；
- 有旧值、有 del：`output = (&current - (&del - &add)) | (add - del)`，若为空则 `Delete`、若与旧值相同则 `Ignore`、否则 `Write`。

这个公式精确处理了「一个 docid 同时出现在 del 与 add」（更新前后词都在）的情况：先算 `del - add`（真正要删的），用 `current` 减掉它，再把「add 中不在 del 的部分」并回来。`debug_assert!(del.is_subset(&current))` 守住了「不能删不存在的 docid」的不变量。`Operation::Ignore` 让「无变化」的 key 不产生 LMDB 写——这是位图增量归并里很重要的一层优化。

`CboRoaringBitmapCodec::merge_deladd_into` 是等价的字节级实现：把 previous 反序列化、`previous -= del`、`previous |= add`，空了返回 `None` 让调用方删除 key。`merge_into` 则把多路序列化位图归并（小集合读成整数去重、大集合 `deserialize_unchecked_from` 后 `|=`），最后按新长度再压一次——**多路归并本身也遵循 7 元素阈值**。

### 查询侧：直接在序列化字节上求交，省掉一次全量反序列化

`search/new/db_cache.rs` 的 `get_value` 拿到 `Cow<[u8]>` 后，若有 `universe`（父规则收窄后的候选集），不先完整解出位图，而是 `CboRoaringBitmapCodec::intersection_with_serialized(bytes, universe)`：字节短（≤28）时逐个读 u32 用 `other.contains(integer)` 判断；字节长时 `other.intersection_with_serialized_unchecked(Cursor::new(bytes))` 直接在序列化流上求交。返回值是新的 `RoaringBitmap`。这条路径把「候选集通常远小于全体文档」这个事实利用起来——只构造交集中的元素，不构造整张倒排。

`get_value_from_keys` 处理「一个逻辑词要合并多张表的位图」：`restricted_fids` 非空时按多个 `(word, fid)` 键取值，若命中多个键就调用 `MergeCboRoaringBitmaps::merge(&[], &bitmaps)` 合成一张，再与 `universe` 求交；没有命中则 `None`。`get_value_length` 用 `CboRoaringBitmapLenCodec::bytes_decode_owned` 只读长度，服务的频率排序场景（`removal_order_for_terms_matching_strategy_frequency`）不必解出整个位图。`resolve_query_graph.rs` 的 `compute_query_term_subset_docids` 把命中词的位图用 `docids |= word_docids` 并起来，最后 `docids & universe` 收窄；`exact_attribute.rs` 的 `MultiOps::intersection` / `MultiOps::union` 则把多个字段的位图一次性交并。

<figure class="wiki-viz" data-viz="meilisearch-roaring-bitmap-intersection-machine" data-kind="step-machine" data-title="两个词项位图按容器逐段相与求交集的计算步骤"></figure>

## 数据结构长什么样

### 字节布局：短集合是裸整数，长集合是 Roaring 段

从 LMDB 里读出来的 value 字节只有两种形态。短集合（≤7 个 docid）是 7×4 字节上限内的一串 `NativeEndian u32`，没有头部、没有容器——长度本身告诉解码器元素个数。长集合是标准 Roaring 序列化：` RoaringBitmap::serialize_into` 写出的字节由若干 16 位桶组成，每个桶带 key 与容器类型标记，容器体是排序整数数组或 8 KB 位图。条件编码的巧思在于**格式标识不在额外字段里，而藏在字节长度里**：≤28 字节必是字节序数组，>28 必是 Roaring 段。

| 形态 | 触发条件 | 字节内容 | 求交入口 |
|---|---|---|---|
| 裸字节序 | `len ≤ 7` | 每 4 字节一个 `u32` | `read_u32` + `contains` |
| Roaring 段 | `len > 7` | 桶 key + array/bitmap 容器 | `intersection_with_serialized_unchecked` |
| DelAdd 增量 | 抽取阶段 | 删除段 + 新增段 | `merge_deladd_into` |
| 多值合并 | 归并阶段 | 多个 key 的位图 | `merge_into` / `MergeCboRoaringBitmaps` |

`heed_codec/roaring_bitmap_length/` 下还有 `CboRoaringBitmapLenCodec`，它只解出位图的长度而不构造集合，用在「按候选数量排序查询词」这类只读基数的场景。四种编解码器加上长度解码器，构成了 milli 在位图层的完整工具箱。把这些编解码器放在一起看，它们其实就是同一事实的四种权衡：Bo 永远用字节序（最简单、对极大稠密集合反而浪费）、标准 Roaring 永远带容器（可移植、但有固定头部）、Cbo 按元素数在两者间切换（省长尾空间、代价是编解码多一个分支）、Len 只看长度（放弃集合内容、换极小的读成本）。milli 的倒排库族全部选 Cbo，是因为真实词频分布天然两极分化：大量冷门词只命中零星文档，少量热门词命中海量文档，恰好落在条件编码两端的甜点区。

### 从 docid 到集合：倒排库族统一用 Cbo 编码

`index.rs` 里 `word_docids`、`exact_word_docids`、`word_fid_docids`、`word_position_docids`、`field_id_word_count_docids` 等库的 value 都声明为 `CboRoaringBitmapCodec`。也就是说，**所有倒排关系共享同一种位图表示**，差别只在 key 怎么编。上一页 `f08` 讲过 key 的方向（词在前、或字段在前），这一页补上 value：无论 key 怎么变，value 都是条件压缩位图，于是交集、并集、差集的实现只需要一份。

这种统一带来一个直接好处：查询侧 `DatabaseCache::get_value` 可以写成泛型函数，接受任意 `Database<KC, Bytes>`，只要 value 是 Cbo 编码就能用同一套「缓存 → 求交 → 解码」逻辑。`restricted_fids` 存在时它甚至可以让 `word_docids` 与 `word_fid_docids` 走同一条 `get_value_from_keys` 路径——位图格式一致是前提。

<figure class="wiki-viz" data-viz="meilisearch-roaring-bitmap-scale-curve" data-kind="curve-plot" data-title="文档数增长时位图体积与查询延迟的相互让步"></figure>

## 怎么实现的

### 编码路径：小集合省头部，大集合省运算

`serialize_into_writer` 的两条分支不是随意写的。`THRESHOLD = 7` 的测试 `verify_threshold` 断言：7 个整数用字节序比 Roaring 编码更短。因为 Roaring 即使只装一个元素也有头部与桶开销，而 7 个整数用原生 u32 恰好 28 字节——再往上 Roaring 的容器开始摊薄固定成本。这条路径让「一篇文档只命中几个词」这种长尾场景几乎不花额外字节；测试 `verify_cbo_encoding_validity` 一直跑到 25 万个元素，验证编码器在全程都正确。

### 解码路径：快路径用 unchecked

Roaring 分支用 `deserialize_unchecked_from` 而不是 `deserialize_from`，因为字节是 milli 自己刚写进 LMDB 的，格式受信任——省掉一次校验。这个决定把安全性押在「写入路径正确」上：只要序列化端没错，读取端就不必反复验。类似的快路径还有 `intersection_with_serialized_unchecked`：它假设序列化字节合法，直接在流上求交。对查询热路径，省掉的是每个倒排集合一次完整反序列化。

### 增量归并：三-state 操作避免无谓写库

`merge_cbo_bitmaps` 的返回值是 `Operation` 枚举（`Write { bitmap, status }` / `Delete` / `Ignore`），`EntryStatus` 区分 `Created` 与 `Updated`。这个三态让归并器对「没变化的 key」什么都不做，对「删空了的 key」显式删除，对「变化的 key」写入新位图。`f07` 讲过这个三态如何接到 `WordDocidsSender` 的 `write` / `delete` / 忽略出口——位图层负责算状态，写库层只执行。

### 布尔检索：位运算而不是文档遍历

两个词求 AND 时，`compute_query_term_subset_docids` 对每个词取回 `RoaringBitmap`，用 `docids |= word_docids` 先并起同一查询节点内的词，最终 `docids & universe` 收窄到当前候选。短语与邻近规则用 `word1_docids & word2_docids` 做位置交叉；`exact_attribute.rs` 用 `MultiOps::intersection` 对多字段一次求交，`MultiOps::union` 把字段候选并起来。这些操作在 bitmap 容器上是按 64 位字长的按位与/或，在 array 容器上退化为有序数组合并——两者都远快于「把文档 id 转成 HashSet 再交」。第二张图按容器逐段展示了这次求交。

### 规模变化：容器自适应而非固定宽度

Roaring 的关键优势是**混合容器随密度自适应**。文档数从一万涨到一百万时，热门词的高 16 位桶数变多，但每个密集桶最多 8 KB，总占用约等于「桶数 × 8 KB」而非「命中数 × 4 字节」；冷门词的桶留在 array 模式，按实际元素数付费。查询延迟则与「候选位图大小 + 交集结果大小」相关，而不是语料总文档数——因为 FST 已经把词解析成 key，一次查找直接定位到该词的位图（`f08`），从未命中词的部分根本不读位图。这是「词典 + 位图」组合相对暴力扫描的根本差异。

## 一次操作里数据怎么变

看一次「把 docid 7 从词 A 的倒排里删除、把 docid 9 加进去」的归并过程。

**初始态。** `word_docids` 里 key `A` 的 value 是 Cbo 编码字节，假设当前位图是 `{1, 3, 5, 7}`——4 个元素，走裸字节序分支，16 字节。抽取阶段记录了 del `{7}`、add `{9}`。注意这两份增量此刻还在 `BalancedCaches` 的内存桶里，没有碰到数据库； LMDB 里 `A` 的 value 仍是那 16 字节旧值。

**读旧值。** `merge_cbo_bitmaps` 首先对 `current` 调 `CboRoaringBitmapCodec::deserialize_from`：字节 16 ≤28，循环 `read_u32` 读出 `{1,3,5,7}` 构造成 RoaringBitmap。`del` 与 `add` 已经是 `Option<RoaringBitmap>` 形态（由 deladd 缓存通过 `merge_into` 解码来），因此这里不再读第二次数据库——整条归并只需要一次旧值读取。

**套公式。** 进入 `(Some(current), Some(del), Some(add))` 分支：`del - add = {7}`（7 不在 add 中），`current - {7} = {1,3,5}`，`add - del = {9}`，`output = {1,3,5} | {9} = {1,3,5,9}`。`debug_assert!(del.is_subset(&current))` 通过。output 非空、与 current 不同，返回 `Write { bitmap: {1,3,5,9}, status: Updated }`。若换一个场景——把 docid 3 从 `{1,3,5,7}` 里删掉而不加任何新值——则 del `{3}`、add 为空，进入 `None` 分支返回 `&current - del = {1,5,7}`；再把所有元素都删掉时 output 为空，直接返回 `Delete`。三种结果正好对应位图生命周期的「改 / 不变 / 消失」。

**写回。** `WordDocidsSender.write(key, bitmap)` 把新位图交给 `CboRoaringBitmapCodec::bytes_encode`：`serialized_size` 预估 4×4=16 字节，`serialize_into_vec` 仍走裸字节序分支，写出 16 字节覆盖旧值。若删空则 `Delete` 删除整个 key；若没变则 `Ignore` 不产生 LMDB 写入。值得强调的是三态里的后两种：删空意味着「这个词不再命中任何文档」，必须把 key 从 `word_docids` 彻底移除，否则字典里会出现一个查到位图却永远为空的幽灵词；不变则省掉一次 LMDB 写事务，批量导入时大量 key 其实落在这一档，累积起来是可观的吞吐收益。

**查询时。** 搜 `A AND B`，`get_value` 拿到 `A` 的字节（16 字节裸数组），若有 universe 就走 `intersection_with_serialized` 的短路径：逐个读 1、3、5、9，用 `B.universe.contains()` 判断，只把交集中的元素放进新位图——连完整的 `A` 位图都没构造。若 `A` 的位图很大（超过 28 字节），则走 `intersection_with_serialized_unchecked` 在 Roaring 段上按桶求交；两条路径返回的新 `RoaringBitmap` 都可以继续传给下一层排名规则做 `& universe` 收窄。

把这几步连起来看，一次文档更新在位图层留下的痕迹只有一条 key 的 value 从 16 字节变成另一段 16 字节（或一个 key 被删 / 保持不变），而查询看到的始终是「旧值或新值」中的一个完整状态——不会出现半截位图。这是因为整条归并发生在写事务里、查询发生在读事务里，LMDB 的事务隔离把位图的原子替换扛了下来；位图层自己只负责算出正确的目标集合，不负责并发控制。

## 关键取舍

**条件编码 vs 统一 Roaring。** `CboRoaringBitmapCodec` 用字节长度当格式标识，省掉短集合的头部，代价是多一套编解码分支与「长度必须唯一决定格式」的隐含约束（7 是盈亏平衡点）。统一用 Roaring 会让编码逻辑更简单，但每个冷门词的几个 docid 都要背负头部——对长尾分布明显的倒排不划算。

**原生字节序 vs 可移植格式。** 裸整数分支用 `NativeEndian`，省掉转换但绑定本机字节序；标准 Roaring 分支用可移植格式。因为 LMDB 文件不跨机器迁移，这个取舍成立；若将来支持快照跨架构恢复，这条假设要重新审视。

**unchecked 快路径 vs 每次校验。** `deserialize_unchecked_from` 与 `intersection_with_serialized_unchecked` 把校验成本从热路径移除，代价是依赖写入端正确。对本地存储的索引，这是合理的性能换风险；对来自网络的字节则不该走这条路径。

**按段位运算 vs 逐文档比较。** 位图交集在密集容器上是字宽批量运算，稀疏容器退化为有序合并——都比「遍历文档列表 + HashSet 查找」快得多，代价是 docid 必须被压成紧凑 `u32`（`f02` 讲的外部主键到内部 id 映射）并且集合要维持有序。这正是三级 id 映射存在的理由之一。

## 边界与常见误解

**误解一：以为 RoaringBitmap 就是一整块定长位图。** 不是。它按高 16 位切桶，桶内按密度在 array 与 bitmap 容器间切换；固定 8 KB 位图只在密集桶里出现，稀疏桶按元素数付费。

**误解二：以为 `THRESHOLD = 7` 是「最多存 7 个文档」。** 不是。7 是「裸字节序 vs Roaring 编码」的体积盈亏平衡点，超过它就切到 Roaring 标准编码；测试一直跑到 25 万元素仍正确。

**误解三：以为求交必须先把整张位图反序列化。** 不是。`intersection_with_serialized` 在字节短时逐个 u32 用 `contains` 判断，在字节长时用 `intersection_with_serialized_unchecked` 直接在序列化流上求交——只构造结果集合。

**误解四：以为增量归并就是 `current | add`。** 那只是「无 del」的分支。有 del 时公式是 `(&current - (&del - &add)) | (add - del)`，专门处理同一 docid 既删又加的情况；删空返回 `Delete`，不变返回 `Ignore`。

**误解五：以为 `BoRoaringBitmapCodec` 与 `CboRoaringBitmapCodec` 是一回事。** 不是。Bo 总是字节序、Cbo 按 7 元素阈值条件切换；`RoaringBitmapCodec` 则总是 Roaring。三者在同一目录，按场景选用，milli 的倒排库主要用 Cbo。

**误解六：以为位图层决定词该不该匹配。** 不是。位图只做集合运算；词是否存在由 FST 决定（`f08`），词的 typo/前缀派生由查询派生层决定，位图层只回答「这些 docid 集合的交并差是什么」。

**误解七：以为 `CboRoaringBitmapLenCodec` 会解出完整位图。** 不是。它只解长度，用在按候选基数排序查询词的场景（`removal_order_for_terms_matching_strategy_frequency`），避免为排序而构造临时位图。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/heed_codec/roaring_bitmap/cbo_roaring_bitmap_codec.rs` | `CboRoaringBitmapCodec` / `THRESHOLD` | 条件位图编解码与长度判格式 |
| 同上 | `intersection_with_serialized` / `merge_deladd_into` / `merge_into` | 带候选求交、增量合成、多路归并 |
| `crates/milli/src/heed_codec/roaring_bitmap/bo_roaring_bitmap_codec.rs` | `BoRoaringBitmapCodec` | 总是字节序的对照编解码器 |
| `crates/milli/src/update/new/merger.rs` | `merge_cbo_bitmaps` / `Operation` | del/add 与旧位图的三态归并 |
| `crates/milli/src/search/new/db_cache.rs` | `get_value` / `get_value_from_keys` / `get_value_length` | 查询侧缓存、带 universe 求交、只读长度 |
| `crates/milli/src/search/new/resolve_query_graph.rs` | `compute_query_term_subset_docids` | 命中词位图并集与最终收窄 |
| `crates/milli/src/search/new/exact_attribute.rs` | `FieldCandidates` / `MultiOps` | 多字段位图交并 |

## 参考

- [RoaringBitmap 官方网站](https://roaringbitmap.org/)：array/bitmap 混合容器与按位集合运算的设计。
- [roaring crate 文档](https://docs.rs/roaring/latest/roaring/)：Rust 实现与 `MultiOps` 接口。
- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/heed_codec/roaring_bitmap/` 的条件编解码器。
- [ heed：LMDB 的 Rust 封装](https://github.com/meilisearch/heed)：位图字节在 LMDB value 里的存取方式。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态用倒排段与 posting 列表，meilisearch 用条件压缩位图；两条路线对 agent 工程有直接启示。

1. **集合运算要下沉到数据表示层。** 主核的 BM25 打分需要先遍历 posting 再累计词频；meilisearch 把 AND/OR 做成位图按段运算，候选裁剪与布尔求值共用一份表示。给 agent 设计过滤、权限、标签检索时，若条件能转成集合运算，用位图比在应用层逐条过滤更快也更可预测。

2. **压缩阈值要写明依据并测试。** `THRESHOLD = 7` 附带 `verify_threshold` 测试，说明「为什么是 7」而不是拍脑袋。工程设计里任何「小路径/大路径」切换点都该有盈亏平衡点说明与回归测试，否则后续维护者无法判断改动是否安全。

3. **不变量要落在断言里。** `debug_assert!(del.is_subset(&current))` 把「删除集合必须是当前集合子集」写进代码；agent 系统里类似的「工具调用参数必须是前序结果子集」「缓存键必须来自同一事实源」也应该显式断言，而不是靠注释维系。
