---
project: meilisearch
feature: inverted-index-batch-extract-merge
title: 倒排索引的批量抽取与合并：词项到文档列表的两条生成路径
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/update/new/extract/searchable/extract_word_docids.rs
    symbols: [WordDocidsBalancedCaches, WordDocidsExtractors, run_extraction, insert_add_u32, insert_del_u32, flush_fid_word_count, WordDocidsCaches]
  - path: crates/milli/src/update/new/indexer/extract.rs
    symbols: [word_docids, merge_and_send_docids, retain]
  - path: crates/milli/src/update/new/merger.rs
    symbols: [merge_and_send_docids, merge_scan_and_send_docids, merge_cbo_bitmaps, transpose_and_freeze_caches]
  - path: crates/milli/src/update/index_documents/helpers/grenad_helpers.rs
    symbols: [create_sorter, sorter_into_reader, GrenadParameters, MAX_GRENAD_SORTER_USAGE]
  - path: crates/milli/src/update/index_documents/extract/extract_word_docids.rs
    symbols: [extract_word_docids]
  - path: crates/milli/src/index.rs
    symbols: [WORD_DOCIDS, word_docids, exact_word_docids]
---

# 倒排索引的批量抽取与合并：词项到文档列表的两条生成路径

## 先讲个场景

你一次导入十万篇文档，每篇几十个词。如果每来一个词就打开 `word_docids` 数据库、读出该词的位图、加一个 docid、写回去，LMDB 会因为海量随机写而崩溃——写放大、事务膨胀、页缓存抖动一起找上门。meilisearch 的做法完全相反：抽取阶段**根本不写数据库**，只在内存缓存或 Grenad 临时文件里累计「词 → (删, 加) 文档集合」的增量；等一批文档全部抽完，再把这些有序增量按词 key 归并，一次写入数据库。

这里有两套并存的实现，容易读混。旧路径（`update/index_documents/extract/extract_word_docids.rs`）用 Grenad sorter 把增量写进临时文件，再 `sorter_into_reader` 得到有序 reader。新路径（`update/new/extract/searchable/extract_word_docids.rs`）改用 `BalancedCaches`——按 rayon 线程数分桶的内存缓存，攒到内存阈值就刷盘，归并时用 `transpose_and_freeze_caches` 转成有序结构并行归并。两条路径的**数据流形状相同**：抽取产增量、按键有序归并、与库中旧位图合并后写回；差别只在增量落在内存桶还是 Grenad 文件。

清单里写的是「先写进 Grenad 临时文件，再有序合并成最终倒排键」——这条规划对应旧路径。新路径已经在用内存桶。这一页把两条路径都讲清楚：词与位置怎么在解析阶段同时产出、增量怎么编码、`merge_cbo_bitmaps` 怎么把 (del, add) 与库中旧值合成新值，以及为什么同一词在多篇文档出现时会自然汇总到一个位图。

## 一句话职责

抽取阶段用 `tokenize_document` 把每篇文档切成 `(field_id, position, word)`，通过 `insert_add_u32` / `insert_del_u32` 把词写进 `word_docids`、`exact_word_docids`、`word_fid_docids`、`word_position_docids`、`fid_word_count_docids` 五张缓存；归并阶段按词 key 有序扫描缓存/临时文件，用 `merge_cbo_bitmaps(current, del, add)` 与数据库旧位图合成结果，写回最终倒排键；新路径用 `BalancedCaches` 分桶、旧路径用 Grenad sorter，均为「内存可控的有序归并」。

## 机制是什么

### 五张缓存一次抽取同时产出

`WordDocidsBalancedCaches` 里有五张 `BalancedCaches`：`word_docids`（普通词 → 文档位图）、`exact_word_docids`（精确词）、`word_fid_docids`（词 + 字段 → 文档）、`word_position_docids`（词 + 分桶位置 → 文档）、`fid_word_count_docids`（字段 + 词数 → 文档）。一次 `insert_add_u32(field_id, position, word, exact, ...)` 调用会同时更新其中多张：词本体进 word/exact 之一，`word + 0 + field_id` 进 `word_fid_docids`，`word + 0 + bucketed_position(position)` 进位置表，字段词数在换文档时由 `flush_fid_word_count` 统一结算。

这就是「短语查询和邻近排名共享同一份数据」的落点：position 在解析阶段就写进 `word_position_docids`，而不是查询时再算。位置经过 `bucketed_position(position)` 分桶——把精确位置量化成桶，控制索引体积，代价是邻近判断有一定粒度误差。

### 词的编码：分隔符与字段号

`word_fid_docids` 的 key 是 `word_bytes + [0] + field_id.to_be_bytes()`——词后面跟一个 0 字节分隔，再接大端字段号。位置表同理：`word_bytes + [0] + position.to_be_bytes()`。用 0 作分隔符是安全的，因为词本身经过分词不含 0 字节。`insert_add_u32` 用 `BumpVec` 在 bump 分配器里拼这个 buffer，避免每条记录都堆分配。

### DelAdd 增量：删除与新增一起编码

每张缓存存的不是最终位图，而是 `DelAddRoaringBitmap`——同一 key 下记录「哪些 docid 要删、哪些要加」。`insert_add_u32` 往 add 侧加 docid，`insert_del_u32` 往 del 侧加。文档更新（Update）会先对旧内容 `insert_del`、再对新内容 `insert_add`——如果一个词在更新前后都存在，同一 docid 会同时出现在 del 与 add，归并时 `merge_cbo_bitmaps` 会正确处理（先删后加，净效果是保留）。这个设计让「改文档」与「删 + 增」用同一套增量表示。

<figure class="wiki-viz" data-viz="meilisearch-inverted-extract-merge-steps" data-kind="step-machine" data-title="词项出现位置被抽取成 docid、position 与字段号的步骤"></figure>

### 新路径：BalancedCaches 分桶

新路径按 `rayon::current_num_threads()` 建桶数（`extract_word_docids.rs` 里 `buckets: rayon::current_num_threads()`），每线程一个 `WordDocidsBalancedCaches`。`BalancedCaches::new_in(buckets, max_memory, alloc)` 接收每线程内存上限——缓存攒到阈值就刷到磁盘临时区，因此内存占用可控，不随文档总数增长。归并阶段 `merger.push(cache)` 收集所有线程的缓存，`transpose_and_freeze_caches` 把它们转成按 key 有序的冻结结构，再 `into_par_iter()` 并行归并。

### 旧路径：Grenad sorter + 临时文件

旧路径 `extract_word_docids()` 创建两个 grenad sorter（普通词与精确词），每个词通过 `sorter.insert(w, obkv)` 写进去。`create_sorter` 配置 sorter：`chunk_compression_type/level`、`max_nb_chunks`、`max_memory`（用 `dump_threshold(memory.min(MAX_GRENAD_SORTER_USAGE))` 钳制上限，`allow_realloc(false)`）。`sorter_into_reader` 把 sorter 的内容写进临时文件（`tempfile::tempfile()`）再包成 `grenad::Reader`——一个按 key 有序的可迭代流。Grenad 的 sorter 本身就是「外部排序」：内存放不下就溢出到临时文件，归并时按序读，因此批量导入的内存占用可控。

### DocIdsSender 的三类出口

`merge_scan_and_send_docids` 把合成结果通过 `WordDocidsSender<D>` 发出，出口只有三种：`docids_sender.write(key, &bitmap)` 写新位图、`docids_sender.delete(key)` 删除该 key、什么都不做（Ignore）。这个三态与 `Operation` 枚举一一对应，让下游 channel（`update/new/channel.rs` 的 `Database::WordDocids` / `ExactWordDocids`）能统一处理五张表的写入。归并侧只负责"算出该 key 的最终状态"，写库侧只负责"执行写/删"——职责分离让五张表共用同一套归并框架。

### 为什么 exact 词单独一张表

`is_exact(fname, word)` 决定词进 `word_docids` 还是 `exact_word_docids`。精确字段（exact_attributes 里声明的）的词写进后者，查询时 exactness 排名规则优先查它，命中给更高分。两张表 key 相同、value 都是位图，只是语义分层——把一个词同时写进两张表（若字段既 searchable 又 exact）也不冲突，因为它们在不同 LMDB 数据库里。这个设计让"完全匹配"无需在查询时再做字符串比较，直接查另一张位图表即可。

### 分桶数与线程数的绑定

`buckets: rayon::current_num_threads()` 把内存桶数绑到并行线程数：每个 rayon 工作线程独立持有一个 `WordDocidsBalancedCaches`，无锁累计。归并时桶数又决定 `transpose_and_freeze_caches` 的并行度。这种"抽取并行度 = 归并并行度"的绑定简化了调度——不需要额外的任务切分逻辑，线程数就是天然的工作单元数。代价是桶数随机器核心数变化，同一批文档的缓存分布在不同机器上不同，但最终归并结果一致（按 key 排序，与桶边界无关）。

### 它不解决什么

- **不在抽取阶段写数据库。** 所有写库推迟到归并阶段，避免随机写。
- **不存精确位置。** 位置经 `bucketed_position` 分桶，邻近判断有粒度误差。
- **不做词干化/同义扩展。** 那是查询侧的派生逻辑；这里只写分词器产出的原词。
- **不单独为每篇文档建倒排。** 一批文档的增量先汇总，再一次性归并写库。

### 上下游是谁

- **上游**：`DocumentTokenizer::tokenize_document` 按 searchable 字段与分词器把文档切成 `(fname, fid, pos, word)` 流。
- **核心**：`WordDocidsExtractors::run_extraction` 驱动抽取；`merge_and_send_docids` 归并。
- **下游**：`index.word_docids`、`index.exact_word_docids` 等 LMDB 数据库；查询侧的 `db_cache.word_docids` 读取。

## 数据结构长什么样

### 五张 BalancedCaches 的 key 形状

| 缓存 | key 编码 | value | 服务什么 |
|---|---|---|---|
| `word_docids` | `word_bytes` | del/add 位图 | 普通词匹配 |
| `exact_word_docids` | `word_bytes` | del/add 位图 | 精确匹配规则 |
| `word_fid_docids` | `word + 0 + field_id` | del/add 位图 | 属性排名（词在哪个字段） |
| `word_position_docids` | `word + 0 + bucketed_position` | del/add 位图 | 短语、proximity |
| `fid_word_count_docids` | `field_id + count` | del/add 位图 | 字段词数（BM25/长度） |

五张表的 key 虽然都是「词 + 分隔 + 数字」的拼接，但服务路径完全不同。`word_docids` 与 `exact_word_docids` 的 key 是纯词，查询时直接按词查；`word_fid_docids` 与 `word_position_docids` 在词后附加字段号/位置桶，让「同一个词在不同字段、不同位置」能有独立位图；`fid_word_count_docids` 反过来以字段号开头、词数结尾，回答「某字段恰好有 N 个词的文档有哪些」。这种 key 编码顺序的差别（词在前 vs 字段在前）决定了各自支持的查询方向：前者按词扫字段，后者按字段扫词数。

每张缓存的 value 都是 `DelAddRoaringBitmap`——用 Roaring 位图存文档集合，交集并集按位快速算。key 共用一个 `BumpVec` buffer 拼接（每写一个 key 就 clear），减少分配。

### BalancedCaches 的两级结构

`WordDocidsCaches` 是 `Vec<BalancedCaches>`——每个线程一份。而每份 `BalancedCaches` 内部又是「按 key 哈希分桶 + 每桶一个可溢出的缓冲」：写入时先按 key 落到某个桶，桶内按 key 排序；内存超过 `max_memory` 时把桶内容刷到临时文件。这种两级结构让「线程并行」与「桶内有序」同时成立：线程之间无共享，桶内天然有序便于归并。`transpose_and_freeze_caches` 做的正是把「每线程每桶」转置成「每桶跨线程」，再把同 key 的增量合并成有序流——转置之后每个桶可以独立并行归并，互不干扰。

### fid_word_count 的结算时机

`fid_word_count: HashMap<FieldId, (Option<usize>, Option<usize>)>` 存「当前词的旧计数与新计数」。`insert_add_u32` 里若 `current_docid` 变了（进入新文档），先 `flush_fid_word_count`：只有 `current_count != new_count` 才写增量，且计数超过 `MAX_COUNTED_WORDS` 的被过滤掉——避免为超长文档存一个无意义的大计数。`flush` 把旧值写 del、新值写 add，写进 `fid_word_count_docids`。这个「换文档才结算」的设计让同一文档的多个词只结算一次。

### GrenadParameters 的旋钮

`GrenadParameters { chunk_compression_type, chunk_compression_level, max_memory, max_nb_chunks }` 四个参数控制排序器的资源行为。`create_sorter` 把 `max_memory` 转成 `dump_threshold` 并 `allow_realloc(false)`——一旦达到阈值就溢出到临时文件，不再申请更多内存。`MAX_GRENAD_SORTER_USAGE` 是硬上限，即使用户配得更大也会被 `min` 钳住。这些参数来自 `indexer_config.grenad_parameters()`，可由索引配置调节。

### merge_cbo_bitmaps 的三态结果

`merge_scan_and_send_docids` 对每个 key 读数据库旧值 `current`，调 `merge_cbo_bitmaps(current, del, add)`，返回 `Operation::{Write { bitmap, status }, Delete, Ignore}`。三种结果分别触发 `docids_sender.write(key, &bitmap)`、`docids_sender.delete(key)`、什么都不做。这正是「同一词在多篇文档出现怎么汇总」的答案：同一 key 的多个 del/add 增量先由 `merge_caches_sorted` 合并成一个 (del, add)，再与库中旧位图合成新位图——一次写操作落定，不是每个文档写一次。

<figure class="wiki-viz" data-viz="meilisearch-inverted-extract-merge-array" data-kind="array-segments" data-title="临时文件里有序键值对的排布与五张缓存的 key 编码"></figure>

## 怎么实现的

### 第一步：构造分词上下文

`run_extraction` 先读 stop_words、allowed_separators、dictionary，用 `tokenizer_builder` 构造分词器；再结合 `localized_attributes_rules` 与 `MAX_POSITION_PER_ATTRIBUTE` 构造 `DocumentTokenizer`。`should_tokenize` 闭包按 searchable 字段过滤——只有声明为可搜索的字段才分词。这一步把设置（stop words 等）与分词绑定，保证查询侧用相同配置解析查询词。

### 第二步：逐文档分词产增量

对每种 `DocumentChange`：`Deletion` 用 `inner.current(...)` 读旧内容，`insert_del` 每个词；`Update` 先用 `current` 做 del、再用 `merged` 做 add；`Insertion` 用新内容做 add。`token_fn` 闭包调用 `cached_sorter.insert_add_u32 / insert_del_u32(fid, pos, word, is_exact(fname, word), field_db_extraction, word_position_enabled, docid, bump)`。`is_exact` 由字段是否在 exact_attributes 里决定——精确字段的词写进 `exact_word_docids` 而非 `word_docids`。

### 第三步：写进五张缓存

`insert_add_u32` 依次更新 word/exact 缓存（按 exact 标志二选一）、`word_fid_docids`（若字段需要）、`word_position_docids`（若开启位置且字段需要）、累计 `fid_word_count`。换文档时 `flush_fid_word_count` 结算字段词数。每条记录的 key 用 bump 里的 `BumpVec` 拼装，词字节 + 分隔符 + 数字，保证不同字段/位置的 key 不碰撞。

### 第四步：归并线程缓存

`merger.push(cache)` 收集所有线程的 `WordDocidsCaches`，`transpose_and_freeze_caches` 转成按 key 有序的冻结结构。`merge_and_send_docids` 里 `into_par_iter().map(...)` 并行处理各组：每组先 `merge_caches_sorted` 把 del/add 增量按 key 合并，对每个 key 读数据库当前值，调 `merge_cbo_bitmaps` 得 Operation，再写/删/忽略。`try_reduce` 汇总各组的扫描结果。

### 第五步：写回数据库与词 FST

`docids_sender.write(key, bitmap)` 把最终位图写进 `word_docids` 等数据库。之后还会 `recompute_word_fst_from_word_docids_database` 用最终的词集合重建 FST 词典——词典不是抽取时写的，而是倒排写完后从 `word_docids` 的 key 反推，保证词典与倒排严格一致。这是「词项先落倒排、再从倒排建字典」的顺序，与 tantivy 先建 FST 再写 posting 相反。

### 第六步：旧路径的等价流程

旧路径 `extract_word_docids()` 把词写进两个 grenad sorter，`sorter_into_reader` 得有序 reader，`typed_chunk.rs` 里用 `MergerBuilder::new(MergeDeladdCboRoaringBitmaps)` 把多个 reader 归并，`write_into_stream_writer` 写回数据库，并由 `merge_word_docids_reader_into_fst` 建 FST。数据流与新路径同构：增量 → 有序归并 → 与旧值合成 → 写库 → 建词典。

### 第七步：为什么内存可控

新路径的 `BalancedCaches` 按 `max_memory` 溢出、按线程数分桶，旧路径的 grenad sorter 按 `dump_threshold` 溢出到临时文件。两者都保证「内存占用与并行度/阈值相关，而非与文档总数相关」——这是批量导入十万、百万篇文档不 OOM 的根本原因。归并阶段按 key 顺序扫描，是一次顺序 I/O，不是随机访问。

### 第八步：token_fn 怎么拿到词与位置

抽取的核心是 `DocumentTokenizer::tokenize_document(content, &mut should_tokenize, &mut token_fn)`。它把文档按可搜索字段逐字段分词，每个词回调一次 `token_fn(fname, fid, pos, word)`。`pos` 是字段内的 token 序号，从 0 递增，但经过 `MAX_POSITION_PER_ATTRIBUTE` 上限裁剪——超长字段的后续词不再产位置，防止单个超大字段撑爆位置表。`should_tokenize` 闭包先按字段名过滤（只有 searchable 字段才分词），再决定该字段是否参与 exact 与位置索引。

`token_fn` 的四个参数各有去处：`fname` 只用于 `is_exact` 判定（是否在该字段上开启精确匹配），`fid` 编进 `word_fid_docids` 与 `fid_word_count` 的 key，`pos` 经 `bucketed_position` 编进位置表的 key，`word` 是三张词表的 key。这就是「解析阶段同时产词与位置」的实现细节——一次回调把同一个词分发到四张表，不需要二次解析文档。

### 第九步：键拼装的字节级细节

`insert_add_u32` 里那段 `buffer.clear(); buffer.extend_from_slice(word_bytes); buffer.push(0); buffer.extend_from_slice(&field_id.to_be_bytes())` 揭示了 key 的精确布局。分隔符 0 之所以安全，是因为分词器产出的词不含 0 字节；大端编码（`to_be_bytes`）让 key 的字节序与数值序一致，有序归并时按字节比较就等价于按字段号/位置桶排序。value 侧用 `insert_add_u32(key, docid)` 把 docid 加进对应 key 的 DelAdd 位图——注意 key 是借来的 bump 引用，写进缓存时会被复制，所以 buffer 可以每写一条就 clear 复用。这种「借来的 key + 复用的 buffer」是 bump 分配器在热路径上的典型用法，把每条记录的分配成本压到最低。

### 第十步：归并里的并行与汇总

`merge_scan_and_send_docids` 的并行粒度是「转置后的桶」：`transpose_and_freeze_caches` 把每线程的缓存按桶重排，每个桶汇总了所有线程 contributions，然后 `into_par_iter().map(...)` 让不同桶并行归并。每个桶内部 `merge_caches_sorted` 按 key 顺序遍历，对每个 (key, DelAddRoaringBitmap) 做一次数据库读 + 合成 + 写。并行桶之间互不重叠（key 空间被桶划分），因此不需要锁。末尾 `try_reduce(Default::default, |lhs, rhs| Ok(lhs | rhs))` 把各桶的扫描结果按位或合并——这里 `St` 是被 `BitOr` 的类型（如 boolean 标记），聚合是纯结合律运算，适合并行归约。

`must_stop_processing` 在每个桶开始时检查一次：若索引任务被取消（如用户删索引），立即返回 `AbortedIndexation`。这个检查放在桶边界而非每个 key，避免打断顺序扫描的局部性——取消请求最多等一个桶扫完，延迟可控。

### 第十一步：前缀倒排的派生

词 FST 重建之后还有一步前缀倒排的派生：`words_prefix_docids.rs` 里的 `compute_word_prefix_docids`、`compute_exact_word_prefix_docids`、`compute_word_prefix_fid_docids`、`compute_word_prefix_position_docids` 分别把普通词、精确词、字段词、位置词的前缀位图算出来。它接受 `prefix_to_compute` 与 `prefix_to_delete` 两个 `BTreeSet<MiniString>`——只重算受本次变更影响的前缀，不是每次全量重扫。计算时对每个前缀用 `prefix_iter` 在词数据库上枚举同前缀的词，把它们的位图合并后写进前缀数据库；不再需要的前缀则 `delete_prefixes` 清掉。这样查询一个不完整的前缀时不必在查询期枚举字典里所有匹配词——前缀位图已经预计算。它同样是从最终倒排单向派生，一致性由执行顺序与增量前缀集合保证，代价是索引体积增加。

### 第十二步：精确词与容错的配合

查询 `exact_word_docids` 命中时，exactness 排名规则给更高分；`word_docids` 命中则可能经过 typo 派生、前缀派生。两条路径在 `db_cache` 里分别缓存（`word_docids` 与 `exact_word_docids` 两个 `FxHashMap`），查询时按词的类型选择。抽取阶段把精确字段的词同时或择一写进两张表，是这套查询分工的前提——若抽取时漏了 exact 表，查询侧再怎么优化也找不到精确命中的文档。这解释了为什么 `is_exact(fname, word)` 在 `token_fn` 里是每次回调都要算的判断：它决定这个词进哪张表，直接影响后续排名规则能否工作。

### 第十三步：为什么这一切都在一个事务里

从 `put_field_distribution` 到五张倒排表的 `write`，再到 FST 与前缀位图的重建，所有写库操作都在 milli 传给更新器的 `wtxn`（可写事务）里完成。要么全部提交，要么全部回滚——不会出现「倒排写了、FST 没写」或「词位图有了、前缀位图缺了」的中间态。LMDB 的 MVCC 让正在执行的查询继续读旧事务快照，写入完成后新查询才看到新版本。这就是批量导入十万篇文档时「查询不受影响」的保证：_reader 不锁、writer 不阻塞 reader_，两边靠事务快照隔离。

### 第十四步：与旧版 transform 路径的对照

旧版 `update/index_documents/transform.rs` 在归并 sorter 流时逐条判断 `KvReaderDelAdd` 的状态：`(None, Some(_))` 视为新字段 +1、`(Some(_), None)` 视为删除 −1，与新版 `insert_add_u32` / `insert_del_u32` 的语义完全对应。两条路径的差异只在「增量存哪里」——旧版把增减编码进 OBKV 值交给 sorter，新版用 DelAddRoaringBitmap 直接存在 BalancedCaches 里。理解这个对应关系，才能在读到旧代码时认出它和新代码是同一套数据流，而不是两套无关机制。

### 第十五步：批量导入的代价模型

一次批量导入的开销可以拆成四部分：分词（与文档数 × 字段数 × 词数成正比）、增量缓存写入（内存操作或溢出文件 I/O）、归并（与唯一词数成正比，每词一次 LMDB 读 + 写）、派生（FST 与前缀位图，与词数 × 平均前缀长度成正比）。其中只有分词与唯一词数是真正与内容规模相关的，其余都可以通过配置（max_memory、压缩、桶数）调节。`GrenadParameters` 暴露的旋钮正对应第二部分——调大 `max_memory` 减少溢出 I/O 但增加内存峰值，调小则相反。理解这个代价模型，才能解释为什么「同样十万篇文档，不同机器上的导入时间不同」。

<figure class="wiki-viz" data-viz="meilisearch-inverted-extract-merge-tree" data-kind="tree-ops" data-title="多个临时倒排流归并成单一字典的路径"></figure>

## 一次操作里数据怎么变

三篇文档，doc1=`hello world`，doc2=`hello there`，doc3=`world`。字段都是 `title`：

| 步 | 文档 | 抽取的 (word, docid) | 缓存增量 |
|---|---|---|---|
| 0 | doc1 | hello→1, world→1 | word_docids[hello]+1, [world]+1 |
| 1 | doc2 | hello→2, there→2 | [hello]+2, [there]+2 |
| 2 | doc3 | world→3 | [world]+3 |
| 3 | 归并 hello | del={} add={1,2} | 与库中旧位图合成 → 写 {1,2} |
| 4 | 归并 world | del={} add={1,3} | 写 {1,3} |
| 5 | 归并 there | del={} add={2} | 写 {2} |
| 6 | 建 FST | key 集合 {hello, there, world} | 词字典生成 |

`hello` 在三篇里出现两次（doc1、doc2），增量里 add 侧累积两个 docid，归并时合成一个位图 {1,2}——这就是「同一词在多篇文档出现时怎么汇总」：不是两条记录，而是一个位图里的两个 bit。查询 `hello` 时从 FST 找到词、从 `word_docids` 取出位图 {1,2}，一次位图读取就得到全部命中文档。

### 更新时的 del + add 净效果

若把 doc2 改成 `hello world`，Update 分支：对 doc2 旧内容 `there` 做 del、对 doc2 新内容 `hello`、`world` 做 add。归并时 `there` 的增量是 del={2} add={}，与库中旧值 {2} 合成 → 删除该位图项；`hello` 的 add 侧已有 {1,2}（其中 2 是新增），`world` 的 add 侧 {1,2,3}。一个词的 docid 若同时落在 del 与 add（如字段值微调但词仍在），`merge_cbo_bitmaps` 先删后加，净效果保留——这正是「更新用 del+add 统一表示」的好处。

### 位置与字段的旁路

同一批抽取里，`word_fid_docids` 得到 `hello+title → {1,2}`、`word_position_docids` 得到 `hello+bucketed(0) → {1,2}`（两个文档里 hello 都在位置 0），`fid_word_count_docids` 在每篇文档结束时结算 title 字段的词数。这几张表与 `word_docids` 同批产出、同批写库，查询时分别服务属性排名、短语/邻近、字段长度评分。它们是「解析同时产词与位置」的直接证据——位图共享同一份分词结果，只是 key 不同。

### 分词设置进入 key 之前

抽取前读出的 stop_words、allowed_separators、dictionary 会改变 `tokenizer_builder` 的行为：停用词不产词、自定义分隔符改变切分点、词典保证特定词组不被拆开。所以上面表格里的 `(word, docid)` 序列依赖当时的设置——改了这些设置必须重索引，否则旧倒排的 key 与查询侧新分词对不上。这正是前一页「设置与可配置字段」里 `reindex_searchable` 判定的具体实现：设置 diff 触发重索引，重索引重新跑这段抽取，产出与新分词一致的 key。

### 归并阶段的有序性保证

三步里归并能按 key 顺序扫描，是因为每一步都维持了有序性：每线程桶内按 key 排序、转置后同 key 跨线程合并 Grenad sorter 本身是有序结构。有序归并让「同一 key 的所有增量」连续出现，一次合成、一次写库——若增量无序，就得为每个 key 随机读数据库再写回，退回随机 I/O。这是「批量导入内存可控且磁盘友好」的核心不变式：从抽取到写库，key 始终有序。

### 五张表的一次合并写回

归并阶段不是只写 `word_docids` 一张表。抽取结束时 `WordDocidsCaches` 收集了五张缓存，`indexer/extract.rs` 里依次对每张调用 `merge_and_send_docids`：先 `word_docids`，再 `exact_word_docids`，接着 `word_fid_docids`、`word_position_docids`、`fid_word_count_docids`。每张表走同一套 `merge_scan_and_send_docids` 框架，只是传入的目标 LMDB 数据库与 `WordDocidsSender` 出口不同。这意味着「同一篇文档的同一个词」会在五张表的同一次批次里被处理五遍——每遍产生不同的 key 与位图，但共享同一个 del/add 增量语义。把它们放在一个批次里提交，保证了五张表在事务上一致：不会出现 `word_docids` 有某个词、`word_fid_docids` 却没有对应字段信息的中间态。

### 从增量到 FST 的一致性窗口

`recompute_word_fst_from_word_docids_database` 在五张表写完后运行。它遍历 `index.word_docids.iter(wtxn)` 的 key（用 `DecodeIgnore` 跳过位图值，只要词），重建词的 FST 字典。因为 FST 的 key 集合来自刚写的倒排表，两者天然一致——不会被查询到一个「字典里有、倒排里没有」的词。这个顺序把「词典与倒排的一致性」从「两边各自保证」变成「单向派生」，是比双写更可靠的设计。代价是 FST 要等全部倒排写完，导入大批量文档时它是最后一步，不能提前供查询使用。

### 分批与快照

一次批量导入可能拆成多个 chunk，每个 chunk 走一遍「抽取 → 归并 → 写库」。Grenad 的 sorter 与 BalancedCaches 的溢出文件都是临时的，写库后即可删除；`sorter_into_reader` 里的 `tempfile::tempfile()` 创建匿名临时文件，进程结束自动清理。之所以能用临时文件而不是持久文件，是因为增量数据只在本次批次内有用——一旦合并进 LMDB 的位图，临时键值就失去价值。这个「临时中间态 + 持久最终态」的分层，让批量导入的磁盘峰值受限于单个批次而非全量语料。

## 关键取舍

**内存桶 vs Grenad 临时文件。** 新路径用 `BalancedCaches`（按线程分桶、按内存溢出），旧路径用 grenad sorter（外部排序到临时文件）。前者减少临时文件 I/O、更贴合多核；后者更成熟、配置旋钮清晰。两者并存是迁移期的现实——两条路径数据流同构，为逐步切换提供了可能。

**DelAdd 增量 vs 直接写最终值。** 增量让「删除 + 新增」用同一套表示，更新不必读旧值再写新值；代价是归并时要处理 del 与 add 的合成。这是「用归并时的计算换抽取时的随机读」——批量导入场景下非常划算。

**位置分桶 vs 精确位置。** `bucketed_position` 控制位置表体积，代价是邻近判断有粒度误差。对「词挨得多近」这种模糊排名，误差可接受；对严格短语匹配则需要更精确的位置——这取决于 word_position 设置。

**倒排先写、词典后建。** 从 `word_docids` 的 key 反推 FST，保证词典与倒排严格一致，代价是词典要等全部倒排写完才能建。这与「词典先行」的方案取舍相反。

## 边界与常见误解

**误解一：以为抽取阶段就在写 `word_docids` 数据库。** 不是。抽取只产增量（内存桶或临时文件），写库在归并阶段。

**误解二：以为更新文档只需 add 新词。** 必须先对旧内容做 del、再对新内容做 add；同一词同时出现在两侧时净效果由 `merge_cbo_bitmaps` 决定。

**误解三：以为位置是精确的。** 位置经 `bucketed_position` 分桶，是量化值，不是原始 token position。

**误解四：以为新路径还在用 Grenad 临时文件。** 新路径用 `BalancedCaches`；Grenad 是旧路径。清单的规划对应旧路径，本页两条都写了。

**误解五：以为词 FST 是抽取时逐个词写的。** 不是。倒排写完后由 `recompute_word_fst_from_word_docids_database` 从 `word_docids` 的 key 重建，保证两者一致。

**误解六：以为 `MAX_COUNTED_WORDS` 是词频上限。** 它是「字段词数」计数是否写入 `fid_word_count_docids` 的阈值，超 Threshold 的计数字段被忽略——不是限制一篇文档最多多少词。

**误解七：以为五张表都是「词在前」的 key。** `word_fid_docids` 与 `word_position_docids` 词在前，`fid_word_count_docids` 是字段号在前、词数在后——编码顺序决定查询方向。照着一张表的 key 格式去猜另一张，会读错归并逻辑。

**误解八：以为词 FST 与倒排可以独立更新。** 不行。FST 由 `word_docids` 的 key 重建，若先写 FST 再写倒排，中途崩溃会让词典含不存在的词；当前「倒排先写、词典后建」的顺序避免了这个中间态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/update/new/extract/searchable/extract_word_docids.rs` | `WordDocidsBalancedCaches` | 五张缓存一次抽取 |
| 同上 | `insert_add_u32` / `insert_del_u32` | 增量写入与 key 编码 |
| 同上 | `flush_fid_word_count` | 换文档时结算字段词数 |
| `crates/milli/src/update/new/merger.rs` | `merge_cbo_bitmaps` | del/add 与旧位图合成 |
| `crates/milli/src/update/new/indexer/extract.rs` | `merge_and_send_docids` | 归并写库 |
| `crates/milli/src/update/index_documents/helpers/grenad_helpers.rs` | `create_sorter` | 旧路径的 Grenad 排序器 |
| `crates/milli/src/index.rs` | `WORD_DOCIDS` | 最终倒排数据库名 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli` 的抽取器与归并器。
- [grenad 库文档](https://docs.rs/grenad/latest/grenad/)：有序键值对的外部排序与归并实现。
- [roaring 位图](https://roaringbitmap.org/)：倒排文档集合的压缩位图表示。

## 与主核 / AI 的关系

主核的索引写入走 WAL + 原地 B-tree 更新；meilisearch 用「增量缓存 + 有序归并 + 位图合成」把批量导入做成顺序 I/O。三条启示：

1. **批量写要聚合成顺序流。** 抽取只产增量、归并按键顺序写库，避免随机写；给 agent 设计大规模导入时，这是最基本的吞吐前提。
2. **一份抽取服务多路索引。** 词、位置、字段词数在同一次分词里同时产出，查询的各排名规则共享这份结果，避免重复解析。
3. **清单的图规划要回源码验证。** 这条规划写的是 Grenad 临时文件，真实新路径已换成 BalancedCaches——不回源码核就会写出一条已被替换的机制。
