---
project: meilisearch
feature: word-field-count
title: 词-字段键与字段词数：评分实际能取到哪些计数，词频为什么不是一张独立表
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/update/new/extract/searchable/extract_word_docids.rs
    symbols: [WordDocidsBalancedCaches, insert_add_u32, flush_fid_word_count, fid_word_count, MAX_COUNTED_WORDS]
  - path: crates/milli/src/update/index_documents/extract/extract_fid_word_count_docids.rs
    symbols: [extract_fid_word_count_docids, KvReaderU16, MAX_COUNTED_WORDS]
  - path: crates/milli/src/heed_codec/field_id_word_count_codec.rs
    symbols: [FieldIdWordCountCodec, bytes_decode, bytes_encode]
  - path: crates/milli/src/heed_codec/str_beu32_codec.rs
    symbols: [StrBEU16Codec, StrBEU32Codec, bytes_encode]
  - path: crates/milli/src/index.rs
    symbols: [word_fid_docids, field_id_word_count_docids, word_position_docids]
  - path: crates/milli/src/search/new/exact_attribute.rs
    symbols: [count_all_positions, field_id_word_count_docids, CboRoaringBitmapCodec]
  - path: crates/milli/src/search/new/query_graph.rs
    symbols: [removal_order_for_terms_matching_strategy_frequency, compute_query_term_subset_docids]
---

# 词-字段键与字段词数：评分实际能取到哪些计数，词频为什么不是一张独立表

## 先讲个场景

用户搜短语 `pretty flower`，希望命中的文档里这两个词**挨在同一字段、且顺序正确**。引擎要回答的不只是「这两个词在不在」，还有「它们在哪个字段」「那个字段里恰好有多少个词」。如果一篇文档的 `title` 字段只有 `pretty flower` 两个词，那是完全匹配；如果 `description` 字段有一百个词、两个词散落其中，就不是。meilisearch 把这两类信息都做成了可查的索引键：词与字段号一起编进 `word_fid_docids` 的 key，字段词数编进 `field_id_word_count_docids` 的 key（`fid + count`），value 都是文档位图。查询时按位求交，就能一次筛出「含这些词、在同一字段、且字段词数恰好等于 N」的文档集合。

这里有一个必须先说清的事实，否则会按清单的措辞误读源码。选题写的是「评分要用到每篇文档某词出现次数和字段总词数，两者分别存成独立索引键」——但在这份源码里，**没有「某词在某文档出现次数（term frequency, TF）」的独立索引键**。真正存在的是三样东西：`word_fid_docids`（词 + 字段 → 文档位图）、`field_id_word_count_docids`（字段 + 词数 → 文档位图）、`word_position_docids`（词 + 分桶位置 → 文档位图）。所谓「frequency」排名策略取的是**文档频率**（含某词的文档数，即位图长度），不是单文档内的词频。这一页按源码事实写，把清单里那句当作「要查什么」的意图而不是「键长什么样」的描述——这正是自审该抓出的差异。

## 一句话职责

抽取阶段在分词的同时，把「词 + 字段号」编成 `word_fid_docids` 的 key、把「字段号 + 该字段词数（≤30）」编成 `field_id_word_count_docids` 的 key，两者的 value 都是 Cbo 压缩位图；查询与排序规则用这两个键直接取回文档集合，按位求交完成字段级匹配，而不依赖任何单文档词频表。

## 机制是什么

### 三类键、三种查询方向

milli 的倒排库族把不同维度编进 key，形成三种互补的查询方向。`word_docids` 的 key 是词本身，回答「哪些文档含这个词」；`word_fid_docids` 的 key 是 `词 + [0] + fid`，回答「哪些文档在某个字段含这个词」；`field_id_word_count_docids` 的 key 是 `fid + count`，回答「哪些文档的某个字段恰好有 N 个词」。三者 value 统一是 `CboRoaringBitmapCodec` 编码的位图（`f09` 讲过），所以交集、并集的实现只有一份。

`StrBEU16Codec::bytes_encode` 给出了 `word_fid_docids` 的精确编码：`bytes.extend_from_slice(word.as_bytes()); bytes.push(0); bytes.extend_from_slice(&pos.to_be_bytes())`——词字节、一个 `0` 分隔符、大端 `u16` 字段号。解码端 `bytes_decode` 先按最后 2 字节切出字段号，再把前面部分 `split_last()` 丢掉那个 0，剩下的才是词。这个 0 字节不是装饰：`get_db_word_fids` 正是用 `word_bytes + [0]` 做 `prefix_iter` 一次性反查某词出现过的全部字段（`f08` 讲过）。若没有这个分隔符，「词 a + 字段号 1」与「词 a+1」的键空间会互相污染。

`word_position_docids` 用完全相同的「词 + 0 + 数字」布局，只是末段从字段号换成 `bucketed_position(position)`——这是 `extract_word_docids.rs` 里 `insert_add_u32` 对两张表共用同一个 `BumpVec` buffer 的原因：先拼词与 0，再按需追加字段号或位置，避免重复分配。两张表的 key 形状一致，也意味着 `get_db_word_fids` 和位置反查能共用同一类前缀区间读的实现思路。

`field_id_word_count_docids` 的 key 由 `FieldIdWordCountCodec` 编解码：`fid.to_be_bytes()` 后跟一个 `u8` 词数，总共 3 字节。解码时 `bytes_decode` 先切出 2 字节转 `u16` 字段号，再取 1 字节作 `u8` 词数。方向是「字段在前、词数在后」，正好支持 `exact_attribute.rs` 里的区间读——按固定 fid 加词数范围取值。

### 字段词数是「换文档时结算」出来的，不是逐词写库

`update/new/extract/searchable/extract_word_docids.rs` 的 `WordDocidsBalancedCaches` 里有一个 `fid_word_count: HashMap<FieldId, (Option<usize>, Option<usize>)>`——每个字段记一对「旧计数 / 新计数」（对应删除侧与新增侧）。每次 `insert_add_u32` 处理一个词时，若 `field_db_extraction == Extract`，就在 `fid_word_count` 里把该字段的 new_count 加 1；`insert_del_u32` 则把 current_count 加 1。**每来一个词不写库，只在内存里累加**。

真正的结算点在 `flush_fid_word_count`：当 `current_docid` 变化（即换到下一篇文档）时被调用，把 `HashMap` 整个 `drain` 掉；对每个 `(fid, (current_count, new_count))`，只有 `current_count != new_count` 才产出增量，并且任一计数超过 `MAX_COUNTED_WORDS` 就被 `filter` 丢弃，然后以 `fid.to_be_bytes() + [count as u8]` 为 key，把该 docid 写进 `fid_word_count_docids` 缓存的 del 侧或 add 侧。线程结束时（`extract_word_docids.rs` 尾部）还会显式再调一次 `flush_fid_word_count`，否则该线程最后一篇文档的词数永远不会被写入——这是源码注释直接点明的坑。旧路径 `extract_fid_word_count_docids` 用另一种算法达到同样目的：从 `docid_word_positions` 的 `KvReaderU16` 直接 `.iter().take(MAX_COUNTED_WORDS + 1).count()`，只保留 `≤ MAX_COUNTED_WORDS` 的计数。

<figure class="wiki-viz" data-viz="meilisearch-word-field-count-extract-machine" data-kind="step-machine" data-title="抽取器逐字段累加词数、换文档时结算写入的步骤"></figure>

### 为什么计数上限是 30 而不是类型宽度

`lib.rs` 里 `MAX_COUNTED_WORDS: usize = 30`。词数被编进 key 的 `u8`，理论上限 255，但这里主动压到 30——因为**只有短字段的词数才有区分度**：一个字段有 1、2、3 个词能区分「完全匹配」与「部分匹配」，有 100 个词与 101 个词则没有实际意义。超过 30 的字段干脆不写这条 key，查询侧也把查询词数用 `query_terms.len().min(MAX_COUNTED_WORDS)` 钳制到同一上限（`dynamic_search_rules/condition.rs`）。这是「用信息损失换键空间收敛」的典型取舍：不索引无区分度的长字段，避免 `field_id_word_count_docids` 随长文本字段数膨胀。

## 数据结构长什么样

### word_fid_docids：词与字段号一起入键

| 字节段 | 长度 | 内容 | 谁在读 |
|---|---|---|---|
| word_bytes | 变长 | 词的 UTF-8 字节 | `get_db_word_fids` 做 `prefix_iter` |
| 分隔符 | 1 字节 | 固定 `0x00` | 划清词与字段号的边界 |
| fid | 2 字节 | 大端 `u16` 字段号 | `get_db_word_fid_docids` 按 `(word, fid)` 精确取 |
| value | 变长 | Cbo 位图 | 含该词于该字段的文档集合 |

写入端 `extract_word_docids.rs` 的 `insert_add_u32` 用 `BumpVec` 在 bump 分配器里拼这个 buffer（`word_bytes.len() + 1 + size_of::<FieldId>()` 的容量），避免每条记录堆分配；`word_position_docids` 用同样的「词 + 0 + 数字」布局，只是末尾字段号换成 `bucketed_position(position)`。查询端 `db_cache.rs` 的 `get_db_word_fid_docids` 拿 `(word, fid)` 去 `index.word_fid_docids` 做一次 `DatabaseCache::get_value`，`restricted_fids` 非空时直接返回 `None` 跳过这个字段。

<figure class="wiki-viz" data-viz="meilisearch-word-field-count-key-layout" data-kind="array-segments" data-title="word_fid_docids 与 field_id_word_count_docids 的键字段组成"></figure>

### field_id_word_count_docids：字段号在前、词数在后

`FieldIdWordCountCodec` 编出的 key 只有 3 字节：2 字节大端 `fid` + 1 字节 `u8` count。value 仍是 Cbo 位图，表示「该字段恰好有 count 个词的文档集合」。方向反过来是有意为之：`exact_attribute.rs` 要按字段查「词数等于 N 的候选」，key 前缀是 fid，可以直接 `range((fid, count)..=(fid, u8::MAX))` 或精确 `get(&(fid, count))`；若词数在前、字段在后，这种按字段的范围读就做不到了。`dynamic_search_rules/condition.rs` 正是用 `word_count_db.range(&((query_words_fid, n+1)..=(query_words_fid, u8::MAX)))` 一次取出「约束词数多于查询词数」的规则位图并从活跃集里减掉。若把词数放在 key 前面，这类「固定字段、扫一段词数区间」的读法就退化成全库扫描，动态搜索规则的裁剪会立刻变贵。3 字节的短 key 也让它能塞进 LMDB 的 B-tree 节点里而几乎不增加树高——这与 `field_id_word_count_docids` 用 `FieldIdWordCountCodec` 而不是通用 serde 编码是同一个动机：key 越短，一个页里能放的键越多，范围读越省。

值得并排看的是两张表的 value 完全同构：都是 Cbo 位图。这意味着它们可以共用 `merge_cbo_bitmaps` 的 del/add 公式与 `get_value` 的缓存求交逻辑，差异全部收敛在 key 编码层。查询侧泛型函数只关心「value 是一张位图」，不关心 key 是 `词+0+fid` 还是 `fid+词数`——这正是把维度差异编进 key 而非 value 的架构收益。

### 词出现三次与一次：位图里看不出，计数键里看得出

这是理解「词频为什么不是独立表」的关键。假设文档 docid=7 的字段 fid=3 里，`pretty` 出现 1 次或 3 次：

- `word_fid_docids` 的 key `pretty + [0] + [0,3]` 的位图里，docid=7 **都是一位**——位图是集合，重复出现不会让这一位变重。这里没有 TF。
- `word_position_docids` 的 key `pretty + [0] + bucketed_position(pos)` 里，三次出现落在三个（或两个，若同桶）位置 key，docid=7 出现在多个位图中——「出现次数」被展开成「位置维度」，而不是存在一个计数字段里。
- `field_id_word_count_docids` 的 key `(3, 1)` 与 `(3, 3)` 里，docid=7 从前者移到后者——**词数变化表现为文档在不同 key 的位图之间迁移**，而不是同一 key 的 value 里某个计数器 +2。

也就是说，系统里所有「计数」都编码成了 key 的一部分，value 恒为集合。好处是计数可直接当查询条件（精确查 `(fid, 3)` 一次得到全部候选）；代价是「某词在某文档出现 3 次」没有单一入口，要按位置键展开或由调用方自己数。

<figure class="wiki-viz" data-viz="meilisearch-word-field-count-state-diff" data-kind="state-diff" data-title="同一词在一篇文档出现一次与三次的计数差异"></figure>

## 怎么实现的

### 一次 insert_add_u32 同时更新四类缓存

`WordDocidsBalancedCaches` 的 `insert_add_u32(field_id, position, word, exact, field_db_extraction, word_position_extraction, docid, bump)` 一次调用里：词本体写进 `word_docids` 或 `exact_word_docids`；`word + 0 + field_id` 写进 `word_fid_docids`；`word + 0 + bucketed_position(position)` 写进 `word_position_docids`；同时在 `fid_word_count` 的 HashMap 里给该字段的 new_count 加 1。四类信息来自同一次分词结果，不需要二次扫描文档——这是「一份抽取服务多路索引」的具体落点。删除侧 `insert_del_u32` 完全对称，只是把 docid 写进各缓存的 del 侧、并给 current_count 加 1。

### 结算：drain HashMap，两侧计数不等才产出

`flush_fid_word_count` 对每个字段比较 `(current_count, new_count)`：相等则跳过（文档更新前后该字段词数没变，无需写库）；不等则分别把两侧的计数写进 `fid_word_count_docids` 的 del / add 侧。被 `MAX_COUNTED_WORDS` 过滤掉的计数连增量都不产生。这一设计让「更新文档」与「删 + 增」共用同一套增量表示，与 `f07`/`f09` 讲的 DelAdd 归并框架无缝衔接。

### 旧路径：从位置流直接数

旧抽取器 `extract_fid_word_count_docids` 的输入是 `docid_word_positions` 的 grenad reader。它从 key 拆出 `document_id`（大端 u32）与 `fid_bytes`，从 value 的 `KvReaderDelAdd` 里取删除/新增两侧的位置序列，用 `KvReaderU16::from_slice(...).iter().take(MAX_COUNTED_WORDS + 1).count()` 计数——`take(31)` 是为了「只要判断是否 >30 就能停下」，不必数完整字段；随后 `.filter(|&word_count| word_count <= MAX_COUNTED_WORDS)` 丢弃超限的。key 是 `fid_bytes + [word_count as u8]`，value 是 `KvWriterDelAdd` 写的 docid。新旧两条路径的数据流同构，只是增量落在内存桶还是 Grenad 文件。

### 查询侧：按位图求交，不按计数器打分

`exact_attribute.rs` 的精确属性排名规则先用 `word_position_docids` 的交集筛出「位置正确」的候选，再对每个 searchable fid 用 `MultiOps::intersection` 求「该字段含所有词」的位图；若 `count_all_positions < u8::MAX`，按 `(fid, count_all_positions as u8)` 从 `field_id_word_count_docids` 取位图，用 `CboRoaringBitmapCodec::intersection_with_serialized` 与 universe 求交，得到「字段词数恰好等于查询词数」的候选。最后 `start_with_exact & exact_word_count` 给出完全匹配档，`start_with_exact -= exact_word_count` 给出「字段以这些词开头但不止这些词」的下一档。

`query_graph.rs` 的 `removal_order_for_terms_matching_strategy_frequency` 则走另一条路：对每个查询词调 `compute_query_term_subset_docids` 拿位图，用 `docids.len()`（位图基数，即**文档频率**）排序，稀用词权重小、先保留，稠密词先被移除。这里用的正是 `f09` 讲的位图长度，与单文档 TF 无关。

## 一次操作里数据怎么变

看一篇文档 docid=7 的字段 fid=3 从「`pretty` 出现一次」更新为「`pretty` 出现三次」，其余词不变。

**旧状态。** `word_fid_docids` 的 key `pretty + [0] + 00 03` 位图含 `{7}`；`word_position_docids` 的 `pretty + [0] + bucketed(0)` 位图含 `{7}`；`field_id_word_count_docids` 的 key `(3, 1)` 位图含 `{7}`——因为这个字段此前只有 1 个词。

**分词与累加。** 更新时新内容被重新分词：`insert_del_u32` 对旧的 `(fid=3, pos=0, pretty)` 走一遍，把 7 写进 del 侧、`current_count` 加 1 得 1；`insert_add_u32` 对新的三个 `pretty`（pos=0/1/2）各走一遍，把 7 写进 add 侧、`new_count` 累加到 3。三个 `word_fid_docids` 的 add 增量都是同一个 key，归并时位图去重后仍只有 `{7}`——**词出现三次不会让这个 key 的位图多三位**。

**结算。** 换到下一篇文档时 `flush_fid_word_count` 触发：`(3, (1, 3))` 两侧不等且都 ≤30，于是写 key `(3, 1)` 的 del 侧 docid=7、key `(3, 3)` 的 add 侧 docid=7。归并后 `(3, 1)` 的位图失去 7、`(3, 3)` 的位图获得 7。字段词数的变化因此表现为两个 key 之间的位图迁移。

**为什么这种迁移是安全的。** 旧 key 的 del 与新 key 的 add 在同一批增量里同时产生，归并写库时共享同一个事务；读事务只会看到「迁移前」或「迁移后」的完整状态，不存在文档 7 同时属于 `(3,1)` 与 `(3,3)`、或两者都不属于的中间态。若换文档时没有触发 flush（例如线程结束时漏掉那次显式调用），docid=7 只会留在旧 key 里，精确属性规则就会用错误的词数筛它——这正是源码在抽取循环末尾补一次 `flush_fid_word_count` 的原因。

**再看重复词本身。** 三个 `pretty` 里有两个完全相同，在 `word_fid_docids` 的 add 增量里对应同一个 key、同一个 docid；`merge_into` 会先 `sort_unstable` + `dedup` 再去重，所以归并后这个 key 的位图仍只是 `{7}`。重复出现真正留下痕迹的地方只有两处：`word_position_docids` 的三个位置键，以及 `field_id_word_count_docids` 从 `(3,1)` 迁到 `(3,3)` 的 key 变化。这再次说明「词频」在这套索引里不是一个可查的标量，而是被拆散到位置与词数两个维度中。

**归并写库。** 五张缓存共享 `merge_cbo_bitmaps`（`f09`）：`word_fid_docids` 的 del 与 add 都是 7，公式 `(&current - (&del - &add)) | (add - del)` 里 `del - add` 为空、`add - del` 也为空，output 与 current 相同，返回 `Ignore`——这次更新对该 key **不产生 LMDB 写**。`field_id_word_count_docids` 的两个 key 则分别返回 `Delete`/`Write`。这说明「词重复次数」在 `word_fid` 层被完全抹平，只有位置表与词数字典记录了差异。

**查询时。** 搜 `pretty` 且限定 exact 字段，`exact_attribute.rs` 按 `(fid=3, count=1)` 取位图已查不到 7，按 `(fid=3, count=3)` 取则命中；若查询只有 `pretty` 一个词，`count_all_positions=1`，旧文档算完全匹配、新文档不算——这就是字段词数影响排序的实际路径。

## 关键取舍

**把计数编进 key vs 在 value 里存计数器。** meilisearch 选择前者：`(fid, count)` 是 key、value 是位图，于是「取所有词数为 3 的文档」是一次键值查找；若在位图 value 里给每个 docid 挂计数器，就得先取出整张位图再逐条读计数。代价是更新时要在两个 key 之间搬移 docid，且 count 上限受 `u8` 与 `MAX_COUNTED_WORDS` 双重约束。

**词数上限 30 vs 用满 u8。** 主动截断让键空间收敛，丢弃「100 词与 101 词」这种无区分度的信息；代价是长字段无法参与精确属性匹配。这是以「排序质量」换「索引体积与查询确定性」，与 `f08` 的前缀阈值 100 是同一种工程判断。

**分隔符 0 字节 vs 定长编码。** `word + 0 + fid` 用 1 字节换来了词长可变与无歧义前缀扫描；定长编码会让长词被截断。因为 charabia 分词结果不含 0 字节，这个哨兵是免费的。

**一份抽取多路产出 vs 分阶段重扫。** 四类缓存来自同一次 `insert_add_u32`，省掉重复分词；代价是抽取函数参数多、缓存间一致性靠同一次调用维系，任何一路漏写都会造成「词在但找不到字段」的不一致。

## 边界与常见误解

**误解一：以为有「某词在某文档出现次数」的独立键。** 没有。`word_fid_docids` 的位图是集合，重复词仍是一位；源码里不存在 TF 表。`frequency` 策略用的是文档频率（位图长度）。

**误解二：以为 `field_id_word_count_docids` 的 key 是「词 + 字段」。** 不是。它是 `fid + count`，词不参与；「词 + 字段」是 `word_fid_docids` 的 key。两张表方向相反，分别服务不同的查询方向。

**误解三：以为 `MAX_COUNTED_WORDS = 30` 限制一篇文档最多 30 个词。** 不是。它限制的是「字段词数是否写入索引」的阈值，超过 30 的字段被忽略，文档本身仍可含任意多词。

**误解四：以为 `flush_fid_word_count` 每个词都调用。** 不是。它在 `current_docid` 变化与线程结束时调用，对 HashMap 做一次 drain；逐词只累加内存计数。漏掉线程结束那次调用会让最后一篇文档的词数丢失（源码注释特意补了这一步）。

**误解五：以为精确属性匹配只靠词数。** 不是。它先用 `word_position_docids` 的交集筛位置正确，再用 `MultiOps::intersection` 按字段求词交集，最后才用 `(fid, count)` 位图分「完全匹配」与「前缀匹配」两档。

**误解六：以为 `StrBEU16Codec` 的 0 字节可省。** 不可省。它既是 `get_db_word_fids` 的 `prefix_iter` 边界，也是解码时区分词与字段号的唯一标记；去掉后词含数字时无法正确切分。

**误解七：以为 `word_fid_count_docids` 是一张真实的表。** 清单里的这个名字在源码里不存在。真实的是 `word_fid_docids`（词 + 字段 → 文档）与 `field_id_word_count_docids`（字段 + 词数 → 文档）两张库，本页按源码命名写。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/update/new/extract/searchable/extract_word_docids.rs` | `insert_add_u32` / `fid_word_count` / `flush_fid_word_count` | 逐字段累加、换文档结算 |
| `crates/milli/src/update/index_documents/extract/extract_fid_word_count_docids.rs` | `extract_fid_word_count_docids` | 旧路径从位置流直接数词 |
| `crates/milli/src/heed_codec/field_id_word_count_codec.rs` | `FieldIdWordCountCodec` | `fid + count` 的 3 字节 key |
| `crates/milli/src/heed_codec/str_beu32_codec.rs` | `StrBEU16Codec` | `word + 0 + fid` 的键编解码 |
| `crates/milli/src/index.rs` | `word_fid_docids` / `field_id_word_count_docids` | 两张倒排库的声明 |
| `crates/milli/src/search/new/exact_attribute.rs` | `count_all_positions` / `field_id_word_count_docids` | 精确属性匹配按词数分档 |
| `crates/milli/src/search/new/query_graph.rs` | `removal_order_for_terms_matching_strategy_frequency` | 文档频率排序（非 TF） |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli` 的字段词数抽取器与精确属性规则。
- [heed：LMDB 的 Rust 封装](https://github.com/meilisearch/heed)：`StrBEU16Codec` 等复合键编解码器的使用方式。
- [RoaringBitmap 官方网站](https://roaringbitmap.org/)：字段词数位图的压缩与求交实现。
- [Meilisearch 官方文档：排序规则](https://www.meilisearch.com/docs/learn/core_concepts/relevancy)：exactness 与 attribute 规则如何消费这些索引键。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态把词频留在 posting 里做 BM25 闭式打分；meilisearch 把计数前移成索引 key，用位图求交替代逐文档计数。三条启示对 agent 工程直接可用。

1. **区分「文档频率」与「文档内词频」。** 前者能直接从位图长度得到、可用于查询词取舍；后者需要额外存储，meilisearch 在这份源码里根本没有存。给 agent 做检索或重排时，先确认手里是哪种计数，再选排序公式——把 DF 当 TF 用会得到系统性偏差。

2. **把常用过滤条件编进 key。** `(fid, count)` 让「字段恰好 N 词」成为一次查找；agent 的权限、标签、时间窗等高频条件若也能编进键前缀，就不必每次拉回候选再过滤。代价是更新时要在键之间迁移记录，应只对你真正会查的维度这么做。

3. **上限要在写入与查询两侧同时钳制。** `MAX_COUNTED_WORDS = 30` 在抽取侧丢弃超限计数、在查询侧用 `query_terms.len().min(30)` 对齐；只做一侧会让「超过上限的字段」与「超过上限的查询」无法互斥。agent 系统里的截断策略同样要写入侧与读取侧共享同一常量，否则边界处静默丢结果。
