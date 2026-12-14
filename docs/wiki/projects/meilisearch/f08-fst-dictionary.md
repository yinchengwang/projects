---
project: meilisearch
feature: fst-dictionary
title: 词项字典与 FST 结构：查词怎么按前缀走状态，查不到为什么几乎免费
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/index.rs
    symbols: [words_fst, put_words_fst, words_prefixes_fst, exact_words, WORDS_FST_KEY]
  - path: crates/milli/src/update/new/word_fst_builder.rs
    symbols: [WordFstBuilder, register_word, build, PrefixFstBuilder, prefix_count_threshold]
  - path: crates/milli/src/update/new/fst_merger_builder.rs
    symbols: [FstMergerBuilder, register, compare_and_insert, drain_stream]
  - path: crates/milli/src/search/fst_utils.rs
    symbols: [StartsWith, Union, Intersection, Complement]
  - path: crates/milli/src/search/new/query_term/compute_derivations.rs
    symbols: [find_one_two_typo_derivations, get_first, StartsWith]
  - path: crates/milli/src/search/new/db_cache.rs
    symbols: [word_docids, get_db_word_docids, get_value, get_db_word_fids]
  - path: crates/milli/src/update/new/indexer/post_processing/mod.rs
    symbols: [recompute_word_fst_from_word_docids_database, compute_prefixes]
---

# 词项字典与 FST 结构：查词怎么按前缀走状态，查不到为什么几乎免费

## 先讲个场景

你在搜索框里敲下 `shir`，还没敲完。系统要立刻回答两件事：字典里有没有以 `shir` 开头的词？如果有，是 `shirt`、`shirts` 还是 `shirting`？这两件事看上去是「在一大堆字符串里做模糊匹配」，如果真把几十万个词一个个取出来比对，输入每个字符都要扫一遍全库，体验会卡在键盘上。meilisearch 的做法是把全部可搜索词编成一份 **FST（有限状态转换器，finite state transducer）**，当作不可变字典放在内存映射里。查词时不是遍历字符串列表，而是从起始状态出发，按查询词的字节一个一个迁移状态——公共前缀 `shir` 只在状态图里存在一份，`shirt` 与 `shirts` 共享前面那一整段路径，只在末尾分叉。这一页就讲这份字典怎么建、怎么查，以及为什么「查一个根本不存在的词」几乎不花钱。

同样关键的是「查到了之后怎么办」。FST 只回答「词在不在、有哪些相近词」，它不存文档列表；真正的倒排位图在 `word_docids` 这张 LMDB 库里，key 是词、value 是条件压缩位图。于是查询被自然拆成两段：先在 FST 上做**词的解析**（含 typo 与前缀派生），再拿解析出的词去 `word_docids` 做一次精确的键值查找。清单把这一段概括为「词项经字典映射成键再取值，精确查词是一次查找」，把「查不到词返回空位图」概括为「不存在查询几乎零成本」——这两句正是本页后几节的落点。一次查询的成本，因此主要取决于词长和倒排位图的大小，而不是词表总共有多少词。

## 一句话职责

把索引里全部可搜索词编成一份不可变的、按字节共享前缀的 FST 字典（`words_fst` / `words_prefixes_fst` / `exact_words`），查询时按字节走状态做存在判断、前缀扫描与 typo 派生；词一旦确定，再用它作 key 去 `word_docids` 等倒排库做一次精确查找取回文档位图，词在 FST 里不存在就直接返回空位图。

## 机制是什么

### FST 是读时零拷贝、查时按字节走状态的字典

`index.rs` 里 `words_fst(rtxn)` 从 `main` 库的 `WORDS_FST_KEY` 读一段字节，用 `fst::Set::new(bytes)` 直接构造 `fst::Set<Cow<[u8]>>`——bytes 是 `Cow::Borrowed`，也就是**零拷贝地借用** mmap 出来的内存。写入侧 `put_words_fst` 把 `fst.as_fst().as_bytes()` 原样写进同一个 key。这份字典不是查询时现算的哈希表，而是构建期一次性排好序、编成有限状态机后落盘的结构；查询期只读、不可变，因此可以被所有读事务共享而不用加锁。`heed_codec/fst_set_codec.rs` 的 `FstSetCodec` 把这个编解码封装成 heed 的 `BytesEncode` / `BytesDecode`：编码时 `item.as_fst().as_bytes()` 交出字节，解码时 `Set::new(bytes)` 复原集合。因为字节序列本身就是完整的状态机，读取不需要反序列化成对象图，这是「零拷贝」能成立的根源。

有限状态转换器的核心性质是**前缀共享**。把排序后的词 `car`、`cat`、`cart` 插进去，状态图不会存三份 `ca`，而是从起始状态读 `c`、再读 `a` 到同一个中间状态，然后分别在 `r`、`t` 上分叉；某个状态还可以被标记为「接受态」，表示从根走到这里恰好构成一个完整的词。于是「词在不在」判断的成本是词长那么多次状态迁移，与字典多大无关；「枚举某个前缀下的全部词」则是从前缀终点状态开始做遍历，只走命中的那一小片子图。这就是第一张图要表达的东西：公共前缀只存一份状态，字典既小又能前缀查。

### 三份字典各管一件事：词、前缀、精确词

`index.rs` 里同时暴露三份 FST 读取口，不是重复而是分工。`words_fst` 是普通词字典，承担最主流的词存在判断与 typo 派生；`words_prefixes_fst` 是前缀字典，服务于前缀查询——它把高频前缀单独收进一张小字典，查询侧先判前缀再决定是否展开，避免对每个前缀都去主字典里扫长路径；`exact_words` 是 exact 属性里的词，携带「这个词该不该被容错」的元信息。

`search/facet/search.rs` 演示了 `exact_words` 的用法：先 `index.exact_words(rtxn)`，再 `fst.contains(query)`——如果查询词在精确词字典里，就走精确匹配路径、不给它加 typo 预算；否则才用 `build_dfa` 加 0/1/2 档 typo 自动机去扫。也就是说，**FST 不只是查词工具，它还把排名策略下沉到了字典层**：一个词是否允许拼错、是否走前缀展开，都在字典选择这一步决定，而不是查询末端的补丁。三份字典的字节都放在 `main` 库的不同 key 下（`WORDS_FST_KEY`、`WORDS_PREFIXES_FST_KEY`、`EXACT_ATTRIBUTES` 相关键），由同一套 `FstSetCodec` 读写。

## 数据结构长什么样

### 状态图：公共前缀只存一份，接受态标记完整词

FST 的字节布局是一台确定性的有限状态机：每个状态有一个指向转移表的偏移，转移表按字节排序，每条转移记录「读入某个字节后去往哪个状态、输出什么」。`Set` 类型只关心匹配不关心输出值，因此这里每条转移的输出可以忽略。从起始状态依次读 `c → a → r` 落在 `car` 的接受态，读 `c → a → t` 落在 `cat` 的接受态，而 `cart` 复用 `car` 的路径再补一个 `t` 转移。接收态与中间态的区分是「这个词是否真的存在」的关键：走到 `ca` 不算命中，因为 `ca` 未必是词；只有落在带接受标记的状态才算。

<figure class="wiki-viz" data-viz="meilisearch-fst-dictionary-tree" data-kind="tree-ops" data-title="FST 里公共前缀共享状态的遍历路径"></figure>

这种结构的直接收益是体积：n 个有公共前缀的词，共享前缀部分只占一份空间；对自然语言词表这种前缀高度重复的集合，压缩比很可观。代价是**不可变**——状态机一旦编好，不能原地插入一个词，只能整体重建。

### 前缀字典：按出现次数达标才收录的短前缀

`word_fst_builder.rs` 的 `PrefixFstBuilder` 解释了 `words_prefixes_fst` 不是主字典的简单前缀投影。`PrefixSettings` 带三个字段：`compute_prefixes`、`max_prefix_length`、`prefix_count_threshold`；`index.rs` 的 `prefix_settings()` 默认给 `max_prefix_length: 4`、`prefix_count_threshold: 100`。`insert_word(bytes, deladd)` 对每个 n（0..max_prefix_length）取词的前 `n+1` 个 UTF-8 字符边界（`word.get(..=n)`，切在字符中间就跳过），用一个滑动的 `current_prefix` / `current_prefix_count` 统计连续词里共享该前缀的数量；计数**恰好达到** `prefix_count_threshold` 时才把该前缀插进对应长度的 `SetBuilder<Vec<u8>>`。`build()` 最后用 `fst::set::OpBuilder::from_iter(prefix_fsts.iter())` 把各长度的前缀集合做 union，写进一张 FST 并 mmap 返回。含义是：只有被足够多词共用的前缀才值得进前缀字典，稀疏前缀不收——这是用「前缀的收益（一次命中省下的扫描）」换「字典体积」。

### 词条到倒排的键布局：分隔符决定查询方向

FST 只存词，文档集合在 LMDB 库族里。`word_docids` 的 key 是词的 UTF-8 字节、value 是 `CboRoaringBitmapCodec` 编码的位图；`word_fid_docids` 的 key 是 `word_bytes + [0] + fid.to_be_bytes()`，`0` 字节是安全分隔符（词经 charabia 分词不含 0），`get_db_word_fids` 正是拿 `word + [0]` 做 `prefix_iter` 反查词出现在哪些字段，再 `remap_key_type::<StrBEU16Codec>()` 解出字段号。还有一张 `field_id_word_count_docids` 的 key 方向相反：字段号在前、词数（`u8`）在后，由 `FieldIdWordCountCodec` 编解码，回答「该字段恰好有 N 个词的文档集合」。三张表的编码方向不同，决定了各自能支持的查询方向——照着一张表的 key 格式去猜另一张会读错逻辑。

<figure class="wiki-viz" data-viz="meilisearch-fst-dictionary-layout" data-kind="struct-layout" data-title="词项经 FST 映射成 word_docids 键再取位图的字段布局"></figure>

## 怎么实现的

### 构建：旧 FST 流与新词的有序归并

FST 不可变，改一个词就得重建一份。`update/new/word_fst_builder.rs` 的 `WordFstBuilder` 把这件事做成**有序归并**：成员 `FstMergerBuilder` 持有一个旧 FST 的 `stream` 和一个写到临时文件的 `SetBuilder<BufWriter<File>>`。`register_word(deladd, right)` 按 `DelAdd` 语义把新词喂进去；`FstMergerBuilder::compare_and_insert` 比较旧流的 `left` 与新词 `right`，`Less` 就把旧词按 `Addition` 插入（保留），`Equal` 就用当前 `deladd` 插入（新增则写入、删除则不写，达到删词效果），`Greater` 就插入新词。`build()` 先 `drain_stream` 把旧流剩余词全部保留，再把临时文件 mmap 成新 FST。这样「删一个词」不必重写整个词表的业务逻辑，只是在归并时把它跳过；代价是每次仍要重写整份 FST 字节——这是不可变结构的必然。

### 一致性：词典从倒排表的 key 单向派生

更根本的一致性来自 `update/new/indexer/post_processing/mod.rs` 的 `recompute_word_fst_from_word_docids_database`：它遍历 `index.word_docids.iter(wtxn)`（用 `DecodeIgnore` 跳过位图值、只取词 key），逐个 `word_fst_builder.register_word(DelAdd::Addition, word.as_ref())`，最后把新 FST 写回 `WORDS_FST_KEY`。**词典是从倒排表的 key 单向派生的**，不是双写。因此不会出现「字典里有词、倒排里却没有」的中间态；上一页 `f07` 讲过这个顺序，这里强调的是它给 FST 带来的语义：FST 是倒排库族的索引视图，而倒排才是事实源。`compute_prefixes` 同步基于前缀 FST 计算前缀到文档的倒排，把「字典前缀」与「前缀倒排」也绑成单向派生。

### 查询：在 FST 上跑自动机并剪枝

`search/fst_utils.rs` 提供了一组 `fst::Automaton` 组合子，专门服务「在 FST 上按条件走状态」：`StartsWith<A>` 把内部自动机一旦匹配就锁死在 `Done` 态（其后任意字节都接受），`Union<A, B>` / `Intersection<A, B>` 分别在两个子状态上做或/与，`Complement<A>` 反转匹配与可匹配判断。`search/new/query_term/compute_derivations.rs` 的 `find_one_two_typo_derivations` 把它们拼起来：以 `get_first(word)`（首字节）构造 `StartsWith`，用 `build_dfa(word, 1, is_prefix)` 生成 1-typo 自动机并与「首字节不同」取 `Intersection`（首字母打错算 2 typo），用 `build_dfa(word, 2, is_prefix)` 与「首字节相同」取 `Intersection`（非首字母打错按距离分档），最后 `Union` 两路，调用 `fst.search_with_state(automaton)` 拿到 `(派生词, 状态)` 流，再用 `second_dfa.distance(state.1.0)` 反推具体 typo 数。整个过程只走 FST 里能匹配的分支，`can_match` 为假的子树直接被剪掉。`search/facet/search.rs` 走更简单的分支：`authorize_typos` 且字段非 exact 时用 `build_dfa(query, 0/1/2, true)` 扫前缀 FST 枚举 facet 值，否则用 `Str::new(query).starts_with()` 做纯前缀自动机。

### 词确定后：一次 LMDB 精确查找取到位图

`search/new/db_cache.rs` 把查询收口成 `word_docids(universe, word)`。`get_db_word_docids` 在无字段限制时用 `DatabaseCache::get_value` 以 `word_interner.get(word).as_str()` 作 key 去 `index.word_docids` 取原始字节；拿到字节后 `get_value` 要么走 `CboRoaringBitmapCodec::intersection_with_serialized(bytes, universe)`（有候选集时直接在序列化字节上求交，不必先反序列化全量），要么 `CboRoaringBitmapCodec::bytes_decode_owned(bytes)` 解成 `RoaringBitmap`。若 `db.get` 返回 `None`，`get_value` 把 `None` 塞进缓存并最终返回 `Ok(None)`。这就是清单第二、三张图的合流点：词经字典解析成 key，key 在 `word_docids` 里一次查找取值；词查不到就走空结果分支。

<figure class="wiki-viz" data-viz="meilisearch-fst-dictionary-miss-flow" data-kind="flow-chart" data-title="查询词在字典与倒排库里的命中与未命中分支"></figure>

## 一次操作里数据怎么变

假设一批文档里新增词 `shirt`，同时删掉旧词 `shirtz`，走一遍完整链路看数据形态怎么变。

**抽取阶段**不碰 FST。`f07` 讲的 `WordDocidsBalancedCaches` 把 `shirt` 对应的 docid 写进 `word_docids` 缓存的 add 侧，`shirtz` 写进 del 侧；字段级与位置级缓存同样记增量。此时磁盘上的 `words_fst` 还是旧字节，字典里既有 `shirt` 也有 `shirtz`，查询看不到任何变化——这是「倒排先写、词典后建」的刻意安排。

**归并写库阶段**把增量合成最终位图。`merge_and_send_docids` 对 `word_docids` 的 key `shirt` 算出新位图并写库，`shirtz` 的位图因删除后为空而被删 key。到此倒排表成为事实源：`word_docids` 的 key 集合已经变成「有新词、无旧词」。

**后处理阶段**重建字典。`recompute_word_fst_from_word_docids_database` 从 `word_docids.iter(wtxn)` 顺序读出所有词 key，喂进 `WordFstBuilder::register_word`。由于词 key 是 LMDB 有序迭代器吐出的，`FstMergerBuilder::compare_and_insert` 面对的是一个已排序的输入流，归并近似线性；`PrefixFstBuilder::insert_word` 同步统计前缀计数，达到 100 的阈值把 `shi`、`shir` 之类的前缀收进前缀字典。最后 `index.main.remap_types::<Str, Bytes>().put(wtxn, WORDS_FST_KEY, &word_fst_mmap)` 一次性替换整份字典。这一步之后，新旧词在 FST 与倒排里同时一致。

**查询阶段**读新字典。用户搜 `shir`，`compute_derivations` 在 `words_fst` 上用 `Union(Intersection(1typo-dfa, ¬StartsWith(first)), Intersection(2typo-dfa, StartsWith(first)))` 扫出 `shirt` 等派生词；`db_cache.word_docids` 拿 `shirt` 去 `word_docids` 做一次 `get`，命中则反序列化位图，未命中则 `None`。`resolve_query_graph.rs` 的 `compute_query_term_subset_docids` 用 `docids |= word_docids` 把命中词的位图并起来，最后若有 `universe` 就 `docids & universe` 收窄到候选集。

整条链路里，字典与倒排始终错开一个阶段：抽取改倒排增量、归并落倒排位图、后处理重建字典、查询只读字典与位图。任一时刻的读事务看到的都是「上一批已一致的字典 + 已提交的倒排」，不会读到半更新的状态。这也是为什么批量导入期间新词要等批次结束才可被搜到——一致性用延迟换取，而不是让查询在中间态上做补偿。

反过来想：如果查询在字典重建前就看到 `shirt` 的倒排位图，而 FST 里还没有这个词，typo 派生与前缀展开就找不到它，用户搜 `shir` 会漏结果；若 FST 先有词、倒排还没写，则派生出 key 后查不到位图，得到空结果。两种中间态都会造成「同一批文档忽隐忽现」。把字典放在倒排之后重建，最坏情况只是新词晚一个批次可见，绝不会出现字典与倒排互相矛盾——这就是这一阶段顺序的实质意义。

## 关键取舍

**共享前缀的紧凑字典 vs 可变的哈希表。** FST 把公共前缀只存一份，支持前缀枚举与自动机搜索，且 mmap 后零拷贝；代价是不可变，改一个词要重写整份结构，构建期要做有序归并。对「建一次、查很多次、期间不断有小批增量」的搜索索引，这个取舍划算；对高频原地改词的场景则不合适，meilisearch 用任务队列把改词攒成批次来匹配这个特性。

**字典从倒排派生 vs 双写。** `recompute_word_fst_from_word_docids_database` 让字典成为倒排 key 的投影，一致性从「两边各自保证」降成「单向派生」；代价是字典要等倒排全部写完才能更新，导入大批量文档时它是最后一步。双写能让字典先可用，但崩溃中间态会让字典含不存在的词——上一页已把这一点列为踩坑项。

**前缀按频次阈值收录 vs 全前缀收录。** `prefix_count_threshold = 100` 与 `max_prefix_length = 4` 让前缀字典保持小体积，只有「被 100 个词共用」的前缀才值得单列；代价是长前缀（>4 字符）与稀疏前缀不享受前缀加速，仍要在主 FST 上走状态路径。这是索引体积换常见查询延迟。

**精确词单独一张 FST vs 在主字典里打标。** `exact_words` 独立成表让 `contains` 判断成为一次状态走查，不必读每条词的属性；代价是多一份字典要同步重建。把元信息塞进主字典值里能省一份结构，但 FST 的 `Set` 只有 key 没有 value，做不到——这是选用 `Set` 而非 `Map` 的直接后果。

**整份重建 vs 增量维护。** 每次重建都把旧 FST 流全部 `drain_stream` 一遍，成本随词表规模线性增长；换来的是结构始终最优、没有任何删除留下的空洞。对「词表增长慢、查询极多」的搜索场景，把成本压在写入侧是划算的；若反过来做高频小批量写，这份线性重建会成为瓶颈。

## 边界与常见误解

**误解一：以为 FST 里存了文档位图。** 不是。`words_fst` 只存词，`word_docids` 等 LMDB 库才存词到文档的位图。FST 回答「词在不在、有哪些近似词」，倒排表回答「哪些文档含这个词」。

**误解二：以为查词是把词和字典里的字符串逐个比。** 不是。`fst.search_with_state(automaton)` 走状态机，`can_match` 为假的整棵子树被剪掉，`can_match` / `will_always_match` 正是为剪枝服务的；精确判断则是 `contains` 的长度次迁移。

**误解三：以为 `words_prefixes_fst` 是主字典的前缀投影。** 不是。它是 `PrefixFstBuilder` 按 `prefix_count_threshold` 与 `max_prefix_length` 过滤后的小字典，只有频次达标的短前缀才收录。

**误解四：以为建 FST 时逐个词写进同一份不可变结构。** 不是。`FstMergerBuilder` 用旧 FST 的 stream 与新词做有序归并，写到临时文件的 `SetBuilder`，最后 mmap；`DelAdd::Deletion` 通过「归并时跳过该词」实现删除。

**误解五：以为 `MAX_WORD_LENGTH` 限制的是位图大小。** 不是。它限制的是词本身的字节长度（`lib.rs` 里 `MAX_WORD_LENGTH = MAX_LMDB_KEY_LENGTH / 2`），作用是给 FST 的 key 与分词输出设上界；位图大小由 `roaring` 与 `CboRoaringBitmapCodec::THRESHOLD` 决定。

**误解六：以为 `word_fid_docids` 的 key 里分隔符是可有可无的。** 不是。`word + [0] + fid.to_be_bytes()` 的 0 字节是 `get_db_word_fids` 做 `prefix_iter` 的边界；没有它，「词 `a` + 字段号」与「词 `ab`」的键空间会互相污染。

**误解七：以为 typo 派生一定会给结果。** 不一定。`compute_derivations.rs` 的 `MAX_ONE_TYPO_COUNT` / `MAX_TWO_TYPOS_COUNT` 会截断候选；`find_one_two_typo_derivations` 在两个上限都到后 `break`，派生集是不完备的近似集。这一不确定性不会被 FST 结构消除。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/index.rs` | `words_fst` / `put_words_fst` / `WORDS_FST_KEY` | 字典的读取与落盘入口 |
| 同上 | `words_prefixes_fst` / `exact_words` | 前缀字典与精确词字典 |
| `crates/milli/src/update/new/word_fst_builder.rs` | `WordFstBuilder` / `register_word` / `PrefixFstBuilder` | 字典构建与前缀频次统计 |
| `crates/milli/src/update/new/fst_merger_builder.rs` | `FstMergerBuilder` / `compare_and_insert` / `drain_stream` | 旧 FST 与新词的有序归并 |
| `crates/milli/src/search/fst_utils.rs` | `StartsWith` / `Union` / `Intersection` / `Complement` | 查词自动机组合子 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `find_one_two_typo_derivations` / `get_first` | 在 FST 上派生 typo 词 |
| `crates/milli/src/search/new/db_cache.rs` | `word_docids` / `get_db_word_docids` / `get_db_word_fids` | 词到位图的一次查找与缺词返回空 |
| `crates/milli/src/update/new/indexer/post_processing/mod.rs` | `recompute_word_fst_from_word_docids_database` | 从倒排 key 重建字典保证一致 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli` 的 FST 构建器与查询派生器。
- [fst crate 文档](https://docs.rs/fst/latest/fst/)：有限状态转换器的集合、映射与自动机搜索接口。
- [RoaringBitmap 官方网站](https://roaringbitmap.org/)：倒排文档集合的压缩位格式。
- [heed：LMDB 的 Rust 封装](https://github.com/meilisearch/heed)：`main` 库里字典字节的存储层。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态用 `FtSegment` 的字典区与倒排区，字典边界由段头字段显式声明；meilisearch 把字典做成一份独立的 FST 字节，靠 `WORDS_FST_KEY` 一个名字定位。三条差异对 agent 系统设计有直接启示。

1. **把可枚举的前缀能力做成数据结构，而不是查询时的补救。** 主核的段头字段能告诉你字典在哪，但要枚举同前缀词仍得扫字典区；meilisearch 用 FST 的 `can_match` 剪枝，把「前缀 + typo」变成一次状态机遍历。给 agent 设计术语表或工具名检索时，若有大量前缀查询，FST 比哈希表更合适。

2. **派生物要有唯一事实源。** 字典从倒排 key 重建，避免双写不一致；同理，agent 的检索索引、摘要缓存若来自同一份原始事件，应由事件单向派生，而不是各自写一份再对账。

3. **缺词返回空要显式。** `db_cache` 里 `db.get` 的 `None` 被一路保留到 `compute_query_term_subset_docids` 的 `if let Some` 跳过，而不是 panic 或退化成全库扫描。给工具调用链设计时，「查不到就返回空集」应该是一条贯通的契约，而不是每层的临时兜底。
