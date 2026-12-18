---
project: meilisearch
feature: proximity-rule-adjacency-position
title: Proximity 规则与邻接位置：词位置距离怎样变成排名桶，索引又怎样让邻近分数一次查出
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/proximity.rs
    symbols: [MAX_DISTANCE, index_proximity, positions_proximity, path_proximity, ProximityPrecision]
  - path: crates/milli/src/search/new/ranking_rule_graph/proximity/mod.rs
    symbols: [ProximityCondition, ProximityGraph, resolve_condition, build_edges, rank_to_score]
  - path: crates/milli/src/search/new/ranking_rule_graph/proximity/build.rs
    symbols: [build_edges, MAX_DISTANCE]
  - path: crates/milli/src/search/new/ranking_rule_graph/proximity/compute_docids.rs
    symbols: [compute_docids, forward_proximity, backward_proximity, compute_prefix_edges, compute_non_prefix_edges, last_words_of_term_derivations, first_word_of_term_iter]
  - path: crates/milli/src/update/new/extract/searchable/extract_word_pair_proximity_docids.rs
    symbols: [WordPairProximityDocidsExtractor]
  - path: crates/milli/src/search/new/db_cache.rs
    symbols: [get_db_word_pair_proximity_docids, get_db_word_prefix_pair_proximity_docids]
---

# Proximity 规则与邻接位置：词位置距离怎样变成排名桶，索引又怎样让邻近分数一次查出

## 先讲个场景

你在给一个文档库做搜索，索引里存着两段文字：一段是「the sun flowers are beautiful」，另一段是「the sun in the winter flowers are beautiful」。用户搜 `sun flowers`。两段文字都命中了这两个词，Words 规则把它们放进同一个桶——命中词数完全一样，Typo 规则也分不出高下——两个词都是精确命中，没有拼错。如果没有 Proximity 规则，这两段文档的相关性看起来一模一样，返回顺序只能靠插入次序或者文档号碰运气。这种「靠碰运气」的顺序在搜索产品里不可接受——用户会误以为引擎根本不懂他的意图。

用户心里的判断却很明确：第一段里 `sun` 和 `flowers` 挨着，明显更贴合查询的语义；第二段里两个词隔着好几个词，很可能只是碰巧各出现一次。这种「碰巧命中」与「真正相邻」的差别，正是用户判断搜索质量的核心依据。Meilisearch 把这种直觉做成了一条独立的排名规则——Proximity。它不看词频、不看字段权重，只问一件事：**查询图里相邻的两个词，在候选文档的正文里是不是真的挨着，隔了多远**。

这条规则牵扯的东西比表面看起来多。第一，位置距离不是简单的下标差——跨字段、跨硬分隔符、反向出现都要有定义，`proximity.rs` 用 `index_proximity` 与 `positions_proximity` 把这件事压成一个 0 到 4 的小整数。第二，距离必须能在查询期直接查出来，不能等命中了再回文档逐篇扫描位置——于是写路径预制了一张「词对 + 距离 → 文档位图」的索引，键的前缀就是距离。第三，Proximity 是图排名规则家族的一员，它不直接给文档打一个绝对分，而是把候选切成按距离递增的有序桶，交给下一条规则继续细分。这三件事合起来，才构成「相邻命中得高分」的完整机制。这一页就把它们从写路径一路拆到查询期的分桶打分。

## 一句话职责

把「查询图里相邻两词在文档中的最小位置距离」编码成查询图边的成本，查询期通过「词对 + 距离」索引一次取出满足该距离的文档位图，按累计距离切出有序桶，并把桶的 rank 折算成 `ScoreDetails::Proximity` 分数。距离越近、桶越靠前，文档在结果里排得越高；距离超限的文档由兜底边收进末桶，只降序不丢召回。

## 机制是什么

### 它解决什么

**第一，让「短语质量」变成可比较的量。** Words 与 Typo 只回答「命中了哪些词、用了几档容错」，不回答「这些词是不是挨在一起」。Proximity 补上这一维：它沿着查询图从起点走到终点，路径上每跨过一条词间边就累加一个距离成本，累计值越小说明查询词在文档里排得越紧凑。总成本相同的路径归进同一个桶，于是「完全相邻」的文档自然排在「隔了三个词」的文档前面。

**第二，把距离计算从查询期搬到写期。** 如果每次查询都回文档逐篇量位置，成本随候选数线性增长。milli 的做法是在索引文档时就把每一对相邻词按距离写进倒排——`word_pair_proximity_docids` 这张库的键是「距离 + 词1 + 词2」，值是满足该距离的文档位图。查询期只要拿词对和距离做一次精确取值，就能拿到整个候选集合，剩下的只有位图求并。

**第三，用「边成本」统一处理漏洞与 ngram。** 当 Words 规则把查询里的某个词删掉（匹配策略 `last` 的典型行为），查询图上会留下一个「洞」：剩下的两个词原本并不相邻。Proximity 在建边时检测到这种情况，直接造一条零成本、无条件通过的边——不为不存在的邻近关系打分。ngram 则相反，一个节点代表多个词，起止位置会占掉若干格，建边时用 `term_ids.len()` 修正成本，避免把组合词当成单词算近。

### 它不解决什么

- **不按整个查询算一个编辑距离式的绝对分。** 它只累加词间距离并把路径分桶；分数是 `Rank` 折算出来的相对次序，不是「距离等于几」的直接读数。
- **不比较任意两词。** 只对查询图里由建边流程连起来的「相邻词对」计算距离；被删词隔开的词对会被跳过。
- **不跨字段拼凑邻近。** `positions_proximity` 在两侧字段号不同时直接返回 `MAX_DISTANCE`，明确表示「不算相邻」。
- **不把距离无限细分。** `MAX_DISTANCE = 4` 是硬上限，间隔超过 4 的命中全部被压进同一档，精确距离信息在写期就丢失了。
- **不替代 Attribute 规则。** 两词挨得多近与命中在哪个字段是两回事；前者归 Proximity，后者归 Attribute（字段名 `attribute`）。

### 上下游是谁

- **上游**：Words 规则先按命中词数切桶，Typo 规则再按容错数细分。Proximity 收到的 universe 已经是这两层收窄后的候选；查询图也可能已经被 Words 删过词、被 Typo 清过派生槽。
- **下游**：Attribute 规则与后续规则继续在 Proximity 切出的桶内细分；分桶打分经 `ScoreDetails::Proximity` 汇入 `Rank::merge`，最终折成 0 到 1 的 ranking score。
- **写侧来源**：`WordPairProximityDocidsExtractor` 在文档入库时沿 token 位置窗口抽取词对，经 grenad 排序后写进 `word_pair_proximity_docids` 及其前缀变体库。
- **邻居**：`Phrase`（短语）与 `Fid`（字段）规则同样操作查询图，但前者查的是整句位置、后者查的是字段覆盖，与 Proximity 的位置距离是正交维度。它们在 Proximity 切出的桶内继续细分，互不覆盖彼此的信号。

把这条规则放回整体链路看，它回答的是排序中间层的一个问题：在已经确定「命中了哪些词、用了几档容错」之后，这些词在正文里排得有多紧凑。这个问题没有唯一正确答案——不同业务对「相邻」的看重程度不同——所以 milli 把它做成默认链里的独立一环，允许通过 `rankingRules` 调序或移除，而不是把距离揉进词频公式里。

<figure class="wiki-viz" data-viz="meilisearch-proximity-position-machine" data-kind="step-machine" data-title="从两个词的位置量出邻近距离：index_proximity 与 positions_proximity 的分步计算"></figure>

## 数据结构长什么样

### 距离的小整数空间：MAX_DISTANCE 与三个函数

`crates/milli/src/proximity.rs` 只有三十几行，却定义了整个规则的距离语义。`MAX_DISTANCE` 是常量 4，所有距离都被钳到 0..=4。`index_proximity(lhs, rhs)` 处理同一字段内的相对位置：当 `lhs <= rhs` 时取 `min(rhs - lhs, 4)`，否则取 `min((lhs - rhs) + 1, 4)`。这个「+1」是关键的对称性修正——词出现在查询顺序的反方向时，隔了同样的词数要多算一格，于是「ab」相邻得 1，反过来「ba」相邻得 2。

`positions_proximity(lhs, rhs)` 接收的是绝对位置 `Position`，用 `relative_from_absolute_position` 拆成「字段序号 + 字段内相对位置」。两侧字段号不同就直接返回 `MAX_DISTANCE`，相同才落到 `index_proximity`。`path_proximity(path)` 把一条位置序列用 `windows(2)` 两两取邻近距离再求和——这是查询期累计成本的原型，不过图规则里实际累加的是边成本，路径只是概念上的对应物。

`ProximityPrecision` 枚举有两个取值 `ByWord` 与 `ByAttribute`，默认 `ByWord`。它决定写期抽取词对时按词还是按属性粒度组织邻近关系；默认按词，才能算出「相邻词」这种细粒度距离。

### 条件的两态：Uninit 与 Term

`ProximityCondition` 是查询结果图边上挂的条件枚举，有两个变体。`Uninit` 携带 `left_term`、`right_term` 两个 `LocatedQueryTermSubset` 加一个 `cost: u8`——它是「真正算邻近」的条件，成本就是距离档。`Term` 只带一个词项子集，表示「无条件走到这个词」，不查任何邻近关系。

命名里的 `Uninit` 指的是「建边时还没算出文档位图」：建边阶段只把词对与成本记进去重 interner，`resolve_condition` 时才真正查库填出位图。两态设计让「有邻近约束」与「无邻近约束」走同一套图框架，差别只在解析条件时调不调 proximity 库。

### 建边时成本的生成规则

`build.rs` 的 `build_edges` 接收可选的 `left_term` 与必填的 `right_term`。它先算 `right_ngram_max = right_term.term_ids.len().saturating_sub(1)`——右节点若是 ngram，占掉多个词位，基准成本相应抬高。没有左节点时只造一条成本为 `right_ngram_max` 的 `Term` 边，表示图从这里起步或此处无前置词。

接着判断左节点的末尾位置加一是否等于右节点的起始位置：`left_term.positions.end() + 1 != *right_term.positions.start()`。不等说明这两词在原查询里并不紧邻，中间那个词被 Words 规则删掉了。代码注释举的例子正是「the sun flowers are beautiful」删掉 `flowers` 后变成「the sun .. are beautiful」，`sun` 与 `are` 之间没有邻近关系可算，于是直接返回一条零邻近成本的 `Term` 边跳过。

相邻时才进入真正的成本循环：`for cost in right_ngram_max..(((MAX_DISTANCE as usize) - 1) + right_ngram_max)`。以普通单词（ngram_max = 0）为例，循环产出成本 0、1、2、3 四条 `Uninit` 边，外加循环后追加的一条成本 4 的 `Term` 边。也就是说，建边阶段把「距离 0 到 3 要认真查库、距离 4 兜底放行」这张表直接铺在图上了。循环里 `cost` 加一后写进 `Uninit.cost`，因为距离档从 1 起算。

<figure class="wiki-viz" data-viz="meilisearch-proximity-pair-key-layout" data-kind="struct-layout" data-title="word_pair_proximity_docids 的键布局：距离档、词1、词2 与位图值"></figure>

### 写期索引：词对与距离的编码

`word_pair_proximity_docids` 在 `crates/milli/src/index.rs` 里声明为 `Database<'static, U8StrStrCodec, CboRoaringBitmapCodec>`——键是「一个 u8 加两个字符串」的复合编码，值是一张条件压缩位图。u8 那一格就是距离档（1 到 3，档 4 不入键，靠兜底边覆盖），两个字符串是按查询顺序排列的词对。同一对词在不同距离档下各有自己的键，值是与该距离对应的文档集合。

`WordPairProximityDocidsExtractor` 是写这条索引的抽取器，位于 `crates/milli/src/update/new/extract/searchable/extract_word_pair_proximity_docids.rs`。它用 `DocumentTokenizer` 沿可搜索字段切词并带位置，在一个长度 `MAX_DISTANCE` 的 `VecDeque` 滑动窗口里维护最近的词；对窗口里的词两两调用 `index_proximity` 算距离，只有 `prox > 0 && prox < MAX_DISTANCE` 的才写进对应的 grenad sorter。词出现跨硬分隔符时，位置会被额外加上 8（`tokenize_document.rs` 里那个同名的局部 `MAX_DISTANCE = 8`），使距离直接跳到上限，等效于「不相邻」。这条索引与 FST 字典、Roaring 位图、字段分布一样，都是在一次批量导入里由独立抽取器产出、再有序归并写库。

### 前缀变体库：词对里有一端是前缀

除了主库，同族还有 `word_prefix_pair_proximity_docids` 与 `prefix_word_pair_proximity_docids` 两张库。前者表示「左词是完整词、右词是前缀」，后者是反过来的「左前缀、右完整词」。它们让前缀查询也能享受邻近打分——用户输 `sun flow` 时，`flow` 作为前缀命中 `flowers`，只要 `sun` 与 `flowers` 的距离够近，照样能进邻近桶。查询期的 `compute_prefix_edges` 会分别用正向与反向两个距离档查这两张库。

### 查询期缓存层

`crates/milli/src/search/new/db_cache.rs` 提供三个取数入口：`get_db_word_pair_proximity_docids` 查普通词对，`get_db_word_prefix_pair_proximity_docids` 查「词 + 前缀」，`get_db_prefix_word_pair_proximity_docids` 查「前缀 + 词」——最后一个内部转发到普通词对取数，只是把前缀端换成枚举出的具体词。它们都接受可选的 universe 参数，在缓存未命中时把读取限制在传入位图内，避免为不在候选集的文档白白解码位图。这一层把「距离 + 词对 → 位图」的取值变成一次带缓存的 LMDB 区间读。

## 怎么实现的

### 第一步：ProximityGraph 挂进图框架

`crates/milli/src/search/new/ranking_rule_graph/proximity/mod.rs` 声明了空枚举 `ProximityGraph`，为它实现 `RankingRuleGraphTrait`。trait 要求三个方法：`resolve_condition` 转发到 `compute_docids::compute_docids`；`build_edges` 转发到 `build::build_edges`；`rank_to_score` 把传入的 `Rank` 包成 `ScoreDetails::Proximity(rank)`。这一层几乎不含逻辑，它的作用是把邻近规则接入与 Words、Typo、Exactness 共用的 `GraphBasedRankingRule` 框架——建图、 cheapest-path 枚举、死端缓存、分桶都由框架统一处理，规则自己只提供「条件怎么解析、边怎么建、rank 怎么解释」。

`mod.rs` 里三个方法都带 `#[tracing::instrument(target = "search::proximity")]` 注解，用独立的目标标签打 trace span，排障时可以只打开这一路的日志看邻近条件的解析开销。

### 第二步：建边时把距离档铺成一组候选边

`build.rs` 的 `build_edges` 是邻近语义落地的关键。如前所述，它先算右节点的 ngram 基准 `right_ngram_max`，再检查左右位置是否连续。连续时进入 `for cost in right_ngram_max..(MAX_DISTANCE - 1 + right_ngram_max)`，每一档造一条 `Uninit` 边，边上挂的成本是 `cost as u32`，条件里的 `cost` 字段写的是 `cost + 1`——因为成本档从 0 开始编号，而距离档从 1 开始。循环结束后再补一条成本为 `MAX_DISTANCE - 1 + right_ngram_max` 的 `Term` 边，作为「距离已经远到不必再查」的兜底。

这组边的排列有一个重要含义：框架按成本从低到高枚举路径，所以距离近的路径先被产出、先成桶。`Uninit` 边每一档都会真正查库，`Term` 边无条件放行。换句话说，「距离 4 及以上」并没有被排除，而是被归进最后那一档——Proximity 不会因为两词隔得远就把文档筛掉，只把它排到后面。这是排名规则而非过滤规则的分寸。

### 第三步：条件解析的前置分支

`compute_docids.rs` 的 `compute_docids` 先对条件做模式匹配。若是 `Term`，直接调 `compute_query_term_subset_docids(ctx, Some(universe), &term.term_subset)` 取出该词子集的位图并封进 `ComputedCondition`，`start_term_subset` 为 `None`、`end_term_subset` 是这个词——这就是「无邻近约束，走过就算」的分支。只有 `Uninit` 才进入距离计算。

### 第四步：把边成本换算成正向与反向距离

`Uninit` 分支里第一件事是算两个距离：

```rust
let forward_proximity = 1 + cost - right_term_ngram_len;
let backward_proximity = cost - right_term_ngram_len;
```

`right_term_ngram_len = right_term.term_ids.len() as u8`。代码注释专门举例：单词对 `sun .. flower`，成本 5 时正向距离是 5、反向是 4；2gram `the sunflower`，同样是成本 5，正向变 4、反向变 3。原因是一个 ngram 词元已经占了多个词位，把这些位置从「间隔」里扣掉，才是对真实间隙的度量。`forward_proximity` 比 `backward_proximity` 恒大一，正好对应 `index_proximity` 里反向多算一格的对称性修正。

### 第五步：左右词形的派生展开

邻近是「词对」之间的关系，而查询词经过 Typo 与前缀派生后可能有多个词形，短语节点还带整句。函数用两个辅助方法把词子集摊平成可配对的集合。`last_words_of_term_derivations` 收集左子集的「最后一个词」——单个词派生直接收 `(None, w)`，短语派生则取 `phrase.words.last()` 里的词并带上短语 id；返回 `BTreeSet<(Option<Interned<Phrase>>, Word)>`，用有序集合去重。`first_word_of_term_iter` 对称地收右子集的「第一个词」，返回 `(Interned<String>, Option<Interned<Phrase>>)`。取头尾是正确的：一条邻近边连接的是左词的末尾与右词的开头，中间的词早已被 ngram 或短语吸收。

### 第六步：剪枝——先验证左侧不与 universe 相离

在配对循环里，若右侧派生多于一个词形，代码会先看左词或左短语与 universe 是否相离：`universe.is_disjoint(ctx.get_phrase_docids(left_phrase)?)` 或 `ctx.word_docids(Some(universe), left_word)?` 为空就 `continue`。注释说这是为了避免「过多配对」的优化——右侧派生多时，每个左词都要配很多次，先证明左词在这个桶里一条都不命中，就能整批跳过。这一步不改变结果，只省掉注定为空的库查询。

### 第七步：前缀边的双向查询

若右子集的 `use_prefix_db(ctx)` 返回一个前缀，`compute_docids` 先走 `compute_prefix_edges`。该函数把传入 universe 与左短语位图求交（如果有短语），然后做两次取数：一次用 `get_db_word_prefix_pair_proximity_docids` 查「左词 → 右前缀」的正向距离，一次用 `get_db_prefix_word_pair_proximity_docids` 查「右前缀 → 左词」的反向距离。两次结果都并进 `docids`。代码注释强调「短语与词之间不做交换」——`if left_phrase.is_none()` 才查反向，因为短语有固定词序，换个方向语义就变了。函数里还维护三个 `BTreeSet`（`used_left_words`、`used_left_phrases`、`used_right_prefix`），把实际贡献过位图的词与前缀登记下来，用于后续查询图的路径标注。

### 第八步：非前缀边的双向查询

`compute_non_prefix_edges` 处理普通词对。它先把 universe 与所有涉及的短语句图求交，为空就提前返回。然后同样做两次取数：`get_db_word_pair_proximity_docids(universe, word1, word2, forward_proximity)` 查正向；若 `backward_proximity >= 1` 且两侧都不是短语，再查 `get_db_word_pair_proximity_docids(universe, word2, word1, backward_proximity)`。反向查询的额外条件是防止短语被颠倒后仍算邻近。两次结果用 `*docids |= new_docids` 并进同一张位图——这意味着同一篇文档可能同时满足正向与反向距离，位图并集天然去重。

### 第九步：封装成 ComputedCondition 交回框架

两条路径最后都返回 `ComputedCondition { docids, universe_len: universe.len(), start_term_subset, end_term_subset }`。`universe_len` 记录父桶大小，框架据此判断这一桶占比；`start_term_subset` 与 `end_term_subset` 记下这条边连接的两端，供后续规则知道「这一桶保留了哪些查询词」。对 `Term` 分支起点是 `None`（没有前置词），对 `Uninit` 分支起点是左词、终点是右词。有了这两个端点，框架就能在路径上继续下钻，把邻近约束层层传递下去。

### 第十步：分桶与 rank 折算

图框架 `GraphBasedRankingRule` 按边成本从低到高枚举从起点到终点的路径。一条完整路径的总成本就是这条路径上所有邻近边成本之和，成本相同的路径合成一桶：`next_bucket` 返回 `RankingRuleOutput`，`query` 只保留这条路径实际用到的词（交给子规则），`candidates` 是这些路径条件的位图并集。桶产出时调用 `rank_to_score(rank)` 得到 `ScoreDetails::Proximity(rank)`，其中 rank 由框架按「成本越低 rank 越高」折算。于是「所有词都紧挨着」的路径成本最低、rank 最高、最先出桶。

框架的 `dead_ends_cache` 在这里同样生效：某个词对在指定距离档下位图为空，对应边被标记死端，后续更高成本档不再重复查库。对多词查询，路径数随词数增长，这个剪枝是邻近规则在长查询上仍可用的前提。

### 第十一步：读路径与写路径的距离口径对齐

写期抽取用 `index_proximity` 算距离、只写 1 到 3 档；查期建边用 `cost` 生成 0 到 3 档 `Uninit` 边加一档兜底。两处的 `MAX_DISTANCE` 是同一个常量 4（注意 `tokenize_document.rs` 里另有一个值为 8 的局部常量，只用于跨硬分隔符的额外位置偏移，不是距离上限）。读 `word_pair_proximity_docids` 时传入的距离必须是 1 到 3 的小整数，所以 `forward_proximity` 与 `backward_proximity` 都落在有效范围内。若口径错位——比如写期把档 4 也入键——查询期就永远查不到那一档，邻近信息会静默丢失。这种「读写共用常量」的纪律是这条索引能自洽的基础。

### 第十二步：ByWord 与 ByAttribute 两种精度口径

`get_db_word_pair_proximity_docids` 开头读 `index.proximity_precision(txn)`，按 `ProximityPrecision` 分两条完全不同的路。`ByWord`（默认）直接对 `word_pair_proximity_docids` 做按键取值，距离档原样传入。`ByAttribute` 则把传入的 `proximity` 强制改成 0——注释解释：按属性精度只有两种距离，同属性里的词在库里存成 `(0, word1, word2)`，不同属性根本没有键。它改为遍历所有可搜索字段，对每个字段把 `get_db_word_fid_docids(word1, fid)` 与 `get_db_word_fid_docids(word2, fid)` 求交再并进一张位图，最后编码塞进缓存。也就是说，同样的「邻近查询」在两种精度下走的是两张不同的数据源：一个读预制词对距离库，一个现场按字段交集算。建边时生成的成本档在 `ByAttribute` 下被折叠——所有非零距离都不再区分，这是精度设置对规则行为的直接影响。

### 第十三步：短语查询也复用这张库

`word_pair_proximity_docids` 不只服务排名规则，`compute_phrase_docids` 在解析短语节点时也用它。它取短语的词序列，用 `winsize = words.len().min(3)` 做滑动窗口，对窗口里每一对词调用 `get_db_word_pair_proximity_docids`：相邻对（`dist == 0`）查距离 1，隔开的对则把距离 1 到 `dist+1` 的位图全部并起来。任一对查不到就返回空位图——短语不可能匹配。所有配对位图按长度排序后逐个与候选求交，先做小的交集以提前剪枝。这里复用的是同一张「词对 + 距离 → 位图」索引，说明邻近数据同时支撑「短语是否成立」与「短语排得多近」两件事；写期那一路抽取器的价值因此被放大。

### 第十四步：ngram 切分靠邻近频次选点

`split_best_frequency` 处理把长词拆成两个词的任务：它枚举原词所有切分点，对每个 `(left, right)` 调 `get_db_word_pair_proximity_docids_len(None, left, right, 1)`，取距离 1 的文档频次最高的那个切法。换句话说，「哪两个词在语料里挨得最紧」这件事被反过来用于决定 ngram 怎么拆。这条路径让邻近索引不只在查询期被读，在查询解析期也参与决策——一个词该不该拆、拆在哪，靠的是写期统计出的邻近频次。这也解释了为什么邻近边成本要为 ngram 叠加 `base_cost`：既然 ngram 来自拆词，它天然带着一层「相当于几个词」的语义，成本换算必须把这层扣掉才与实际间隙对齐。

### 第十五步：配对前的 universe 相离剪枝

`compute_docids` 在真正的配对循环里还有一道优化。对每个左词形，它先取右子集的派生集合 `right_derivs = first_word_of_term_iter(...)`；只有当派生多于一个词形时，才回头验证左端是否与 universe 相离——左短语用 `universe.is_disjoint(ctx.get_phrase_docids(left_phrase)?)`，左词用 `ctx.word_docids(Some(universe), left_word)?` 是否为空。相离就 `continue`，整批跳过这个左词的所有配对。源码注释说明这是为了避免「过多配对」：右侧派生多时，每个左词要配很多次，先在缓存里证明左词在当前桶里一条都不命中，就能省掉后面所有注定为空的库查询。它不改变结果，只是把「注定白跑」的分支提前砍掉——与死端缓存一个思路，一个作用于路径级，一个作用于词形配对级。

### 第十六步：死端缓存与长查询的边界

图框架的 `cheapest_paths` 与 `dead_ends_cache` 决定邻近规则在长查询上是否可用。每枚举一条路径，框架先查这条路径前缀是否已被标记为死端；某个词对在指定距离档位图为空时，对应的 `Uninit` 边被记进缓存，后续更高成本档不再为它查库。路径总成本相同时合成一个桶，桶产出后框架把「已返回文档」从 universe 里扣掉再进下一桶，保证一篇文档不会被多条路径重复吐出。代价是：查询词越多，路径组合越多，即使有剪枝，成本档的笛卡尔积仍是邻近规则的主要开销来源——这也是 `MAX_DISTANCE = 4` 不能随意调大的另一个理由：档数每增加一档，路径分支数就多一层。

<figure class="wiki-viz" data-viz="meilisearch-proximity-ranking-diff" data-kind="state-diff" data-title="两段文档在 Words、Typo 同档时经 Proximity 分桶后的顺序差异"></figure>

## 一次操作里数据怎么变

拿开头那段例子走一遍。索引里有两篇文档：

- 文档 A：`the sun flowers are beautiful`，`sun` 在位置 1、`flowers` 在位置 2。
- 文档 B：`the sun in the winter flowers are beautiful`，`sun` 在位置 1、`flowers` 在位置 5。

查询 `sun flowers`，默认规则顺序是 Words、Typo、Proximity、Attribute……，没有拼错、没有删词、没有前缀。

**写期。** 抽取器扫文档 A 时，`sun`(1) 与 `flowers`(2) 的 `index_proximity(1, 2) = min(2-1, 4) = 1`，于是在键 `(1, "sun", "flowers")` 的位图里置上 A。扫文档 B 时，`index_proximity(1, 5) = min(5-1, 4) = 4`，到达上限，抽取器只在 `prox < MAX_DISTANCE` 时写库，所以 B 不进任何词对距离键——它的两个词太远，写期就放弃了精确距离。

**Words 切桶。** 两篇文档都精确命中两个词，进同一个最高桶，顺序未定。Typo 也分不出高下，桶原样下传。

**Proximity 建边。** 查询图起点 `sun`、终点 `flowers`，位置连续（1 + 1 = 2），建边循环产出成本 0 到 3 的 `Uninit` 边与成本 4 的 `Term` 边。ngram 基准为 0，所以 `forward_proximity = 1 + cost`、`backward_proximity = cost`。

**路径枚举。** 成本 0 的 `Uninit` 边要求 `forward_proximity = 1`，查 `get_db_word_pair_proximity_docids(A, sun→flowers, 1)` 得到位图 `{A}`——文档 A 进第一桶，rank 最高。成本 1 到 3 的边分别查距离 2、3、4，都为空（B 没写任何距离键）。成本 4 的 `Term` 边无条件放行，把剩下的 `{B}` 收进最后一桶，rank 最低。

**结果。** 用户看到 A 排在 B 前面，虽然两者 Words 与 Typo 完全相同。分数里 A 的 `ScoreDetails::Proximity` 是最高 rank，B 是最低 rank；`Rank::merge` 折进总排名分后，差距就体现在最终顺序上。

**换成反向查询。** 若查询改成 `flowers sun`，正向距离按 `index_proximity` 的反向规则多算一格：原本相邻的 A 这时正向距离变 2、反向距离变 1。Proximity 会同时查正向与反向两个方向，A 仍能被收进邻近桶——这也是 `compute_non_prefix_edges` 双向查询的意义。若只有单向查询，反过来搜就会丢失本该相邻的文档。反向多算一格的设计让「顺序正确」的命中比「顺序颠倒」的命中排得略高，查询词的先后因而被纳入相关性判断。

**换成前缀查询。** 若用户输的是 `sun flow`，右词变成前缀。`compute_docids` 检测到 `use_prefix_db` 返回前缀后走 `compute_prefix_edges`：一次查 `word_prefix_pair_proximity_docids` 的正向距离，一次查 `prefix_word_pair_proximity_docids` 的反向距离，两次结果并进同一张位图。文档 A 里 `sun` 紧挨着 `flowers`，而 `flowers` 以 `flow` 开头，于是照样进邻近桶——前缀匹配并没有牺牲短语质量判断。

**换成删词策略。** 若用 `last` 策略删掉 `sun`，查询图只剩 `flowers`，Proximity 没有词对可连，整个规则退化为无约束，结果顺序交回后续规则。这与上面的「洞」分支不同：洞是两个词都还在、但中间少了一个词，此时建边跳过邻近打分而不是整条规则失效。

## 关键取舍

### 距离上限 4：精度与索引体积的平衡

`MAX_DISTANCE = 4` 意味着每个词对最多三档有效距离键（1、2、3），再加一档兜底。上限越小，词对索引越省——候选窗口只需 `VecDeque` 长度 4，键的数量也有限；代价是「隔了 4 个词」与「隔了 40 个词」在这条规则眼里一样远。对短语质量判断来说，4 格之内已经足够区分「紧挨」与「碰巧」，继续细分收益很小而索引膨胀明显。这是典型的「用有损量化换常数级索引」选择。

### 反向多算一格：对称性 vs 直觉

`index_proximity` 对反向命中加一，使「ab」与「ba」获得不同距离。好处是查询词序被尊重——正序相邻比倒序相邻更贴合用户意图；代价是「倒序紧挨」也被判为距离 2，稍微降档。写期与查期共用同一个函数，所以这个偏移是两端一致的，不会出现「写进去是 1、查出来按 2」的错配。

### 无邻近即兜底放行，而非过滤

`Term` 边的存在让 Proximity 不影响召回：距离再远、甚至被删词隔开，文档仍会进某个桶，只是排在后面。这让 Proximity 可以安全地插在默认规则链里而不改变「哪些文档会被返回」。如果把它做成过滤器，一旦用户查询的词在文档里分布得散，结果就会凭空变少——那是搜索产品不能接受的。

### 写期预算与查期缓存

词对索引在写期就按距离分键，查询期只需一次 LMDB 取值加 `db_cache` 缓存；代价是文档入库多一路抽取、索引体积随词对数增长。对搜索这种「写少读多」的负载，把成本推到写侧是正确的取舍。缓存层进一步让同一查询图上的多条路径共享已解码的位图，避免重复读盘。

### 图框架复用 vs 专用实现

Proximity 只有几十行自己的代码，绝大部分逻辑（建图、路径枚举、死端剪枝、分桶）都由 `GraphBasedRankingRule` 提供。收益是 Words、Typo、Exactness、Attribute、Proximity 共用一套正确性保证；代价是排障时要跨越规则文件与框架文件两层，单看 `proximity/mod.rs` 几乎看不出完整行为。

## 边界与常见误解

**误解一：以为 Proximity 给每篇文档算一个「距离分数」。** 它不是逐文档打分，而是沿查询图的路径累加边成本，把成本相同的路径合成桶，再用 `Rank` 折算成相对分数。分数表达的是次序，不是可读的距离读数。

**误解二：以为距离就是两个词下标的差。** 不是。`index_proximity` 对反序命中多算一格，`positions_proximity` 对跨字段直接返回上限 4，跨硬分隔符在写期被额外加 8 推到上限。下标差只是同字段正序时的特例。

**误解三：以为隔得远的文档会被 Proximity 过滤掉。** 不会。建边循环末尾的 `Term` 边无条件放行，把距离超限的文档收进最后一个桶，只是排得靠后。

**误解四：以为单词对的成本档是 1、2、3、4。** 建边成本从 0 起（成本 0 到 3 是 `Uninit` 边，成本 4 是 `Term` 边），而写进索引的距离档从 1 起。两者相差一，代码里用 `cost + 1` 与 `forward_proximity = 1 + cost` 做换算。

**误解五：以为 ngram 和单词用同一套成本。** ngram 节点占多个词元，`right_ngram_max = len - 1` 抬高基准成本，`right_term_ngram_len` 又把占掉的词位从距离里扣掉。直接套单词公式会把组合词的邻近度算错。

**误解六：以为被删词隔开的词仍然会算邻近。** 不会。`build_edges` 检测左右位置不连续时，直接造 `Term` 边跳过邻近打分——语义上「洞」两侧没有邻近关系可量。

**误解七：以为短语节点也查反向。** 不查。`compute_prefix_edges` 与 `compute_non_prefix_edges` 都只在两侧都不是短语时才查反向，因为短语有固定词序，翻转后不是同一个短语。

**误解八：以为 `MAX_DISTANCE` 在所有文件里都是 4。** `proximity.rs` 与 `build.rs` 里是 4（距离上限），但 `tokenize_document.rs` 里另有一个值为 8 的同名局部常量，用于跨硬分隔符的额外位置偏移。两者用途不同，不要混为一谈。

**误解九：以为 Proximity 排在其他规则之前。** 默认链里它排第三，在 Words 与 Typo 之后、Attribute 之前。它收到的 universe 已经是前两条规则切出的桶，不负责全局召回。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/proximity.rs` | `MAX_DISTANCE` / `index_proximity` / `positions_proximity` / `path_proximity` / `ProximityPrecision` | 距离上限、正反向距离、跨字段判定与路径距离求和 |
| `crates/milli/src/search/new/ranking_rule_graph/proximity/mod.rs` | `ProximityCondition` / `ProximityGraph` / `resolve_condition` / `build_edges` / `rank_to_score` | 条件两态、图规则 trait 的三个入口与 rank 折算 |
| `crates/milli/src/search/new/ranking_rule_graph/proximity/build.rs` | `build_edges` / `MAX_DISTANCE` | 洞检测、ngram 基准与逐档成本边生成 |
| `crates/milli/src/search/new/ranking_rule_graph/proximity/compute_docids.rs` | `compute_docids` / `forward_proximity` / `backward_proximity` / `compute_prefix_edges` / `compute_non_prefix_edges` | 距离换算、词形展开、前缀与词对的双向查库 |
| `crates/milli/src/update/new/extract/searchable/extract_word_pair_proximity_docids.rs` | `WordPairProximityDocidsExtractor` | 写期沿 token 位置窗口抽取词对距离并归并写库 |
| `crates/milli/src/search/new/db_cache.rs` | `get_db_word_pair_proximity_docids` / `get_db_word_prefix_pair_proximity_docids` | 查询期带 universe 的邻近位图取值与缓存 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/proximity.rs` 与 `crates/milli/src/search/new/ranking_rule_graph/proximity` 是本页所有符号的出处。
- [Meilisearch 官方文档：排名规则](https://www.meilisearch.com/docs/reference/api/settings#ranking-rules)：Proximity 在默认规则链中的位置与调序对结果的影响。
- [RoaringBitmap 官方文档](https://github.com/RoaringBitmap/roaring)：词对距离值所用位图的交并运算与压缩表示。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文检索按 BM25 单公式打分，词项位置与短语质量没有独立的排名维度；meilisearch 把邻近做成一条可开关、可调序的图规则，并把距离预算压进写期索引。三点对 agent 工程尤其值得借用。

1. **把「语义质量」量化成可解释的小整数。** 邻近距离被压成 0..4 的整数，既能直接编码进索引键，又能在分数里解释成 rank。agent 做相关性排序时，也应把「挨得多近」「覆盖多全」这类模糊判断变成有界、可解释的量，而不是堆进一个黑箱向量。

2. **读写两侧共用同一套口径常量。** `index_proximity` 与 `MAX_DISTANCE` 在抽取器和查询器里是同一份定义，保证写进去的档查得出来。agent 生成「写时算一遍、读时再算一遍」的代码时，最容易出的错就是两侧口径漂移——把口径抽成单一常量与单一函数是最小防线。

3. **有界量化换可控成本。** 距离封顶 4、词对索引只写三档，是有意的信息损失，换来的是常数级索引与一次取值。agent 在检索链路里同样应为每一维信号设上限，并明确「超限即降级放行」而不是无限细分或静默丢弃。
