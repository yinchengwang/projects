---
project: bleve
feature: query-searcher
title: 查询类型与 Searcher 执行
page_type: feature
schema_version: 2
refs:
  - path: search/query/query.go
    symbols: [Query, ParseQuery, ExtractFields, BoostableQuery, FieldableQuery]
  - path: search/query/boolean.go
    symbols: [BooleanQuery, Searcher, Validate, AddMust, AddShould, AddMustNot]
  - path: search/query/match.go
    symbols: [MatchQuery, MatchQueryOperator, Searcher, SetOperator, SetFuzziness]
  - path: search/searcher/search_term.go
    symbols: [TermSearcher, NewTermSearcher, Next, Advance, Optimize]
  - path: search/searcher/search_conjunction.go
    symbols: [ConjunctionSearcher, NewConjunctionSearcher, Next, Advance, computeQueryNorm]
---

<figure class="wiki-viz" data-viz="bleve-e01-query-searcher" data-kind="flow-chart" data-title="Bleve 查询类型与 Searcher 执行：编译成一棵按文档号对齐的树"></figure>

## 一句话职责
定义「一个查询」如何把自己编译成一棵 Searcher 树，并让这棵树以「文档号递增」的方式推进 —— 每个内部节点负责把子节点的文档号对齐，只有全部对齐才产出一条命中。

场景一：TermQuery —— 一个词项对应一个 TermSearcher，直接产出命中文档。

场景二：BooleanQuery must a、must b —— ConjunctionSearcher 把两个流对齐。

场景三：MatchQuery 文本 —— 先分析成 token，再按 token 建查询。

这一页讲三件事：Query/Searcher 接口（机制）、对齐与推进（实现）、以及排序打分归别处（边界）。

## 先讲个场景
### 为什么文档号必须递增

Searcher 的接口约定：每次 Next 产出的文档号必须比上次大。这样多个 Searcher 才能像归并排序一样对齐 —— 交集（Conjunction）只要两个流同步推进，复杂度线性。若文档号不单调，就退化成哈希集合求交。

### 查询编译：Query 到 Searcher

Query 是一个描述 —— 它知道自己的字段、词项、operator、boost。Searcher() 方法把它翻译成 Searcher 对象（可能是一棵子树）。这一步发生在每次搜索前。

### 场景四：PhraseQuery 要位置

两个 term 的文档号相同还不够 —— 还要它们的 termVector 里位置相邻；phrase searcher 检查这一点。

### 场景五：模糊查询

Fuzziness=auto 把词项展开成编辑距离内的变体 → DisjunctionSearcher 合并多个 TermSearcher 的结果。

### 场景六：两种查询写法编译成同一棵树

MatchQuery 的 a b 与 QueryString 的 a b 最终都变成 TermQuery(a) 与 TermQuery(b) 的布尔组合 —— 殊途同归。

### 场景七：should 的最小满足数

布尔查询里写 should a, should b 时至少一个满足；Min=2 则要两个都满足（等同 conjunction）。

### 场景八：mustNot 排除

must a, mustNot b —— 命中 a 的文档里排除命中 b 的：两个 Searcher 按 docID 对齐求差集。

## 数据结构长什么样
Query 接口：Searcher(ctx, index, options) 返回 Searcher、Validate、Boost 相关（BoostableQuery）与字段相关（FieldableQuery）；search/query/query.go 定义 Query、ParseQuery、ExtractFields。

BooleanQuery：Must / Should / MustNot 子句（AddMust/AddShould/AddMustNot）；search/query/boolean.go 有 Searcher、Validate。

MatchQuery：MatchQueryOperator（and/or）、SetOperator、SetFuzziness；search/query/match.go。

### Query 接口的三组能力

Query（Searcher、Validate、Boost、Dump）；BoostableQuery（SetBoost/Boost）；FieldableQuery（SetField/Field）—— 能力分组、按需实现。

### BooleanQuery 的三个子句列表

Must（必须命中）、Should（至少一个）、MustNot（必须不命中）。AddMust/AddShould/AddMustNot；每个子句还有 boost 系数。

### Searcher 接口

Searcher：Next(ctx) (docID, score)、Advance(ctx, docID)、Close()、Weight()/Cost()、String()/Dump —— 以及 Optimize。

### MatchQuery 的查询态

MatchQuery：Match（文本）、Field、Analyzer、Operator（and/or）、Fuzziness、Prefix、Boost —— 文本在 Searcher() 时先分析。

### Searcher 的代价（cost）

Cost() 估计这个 Searcher 要跳几次（从字典的文档频度推出）—— 用来决定谁先谁后：跳得少的先占位，可以减少 Advance。

### Scorer 与打分

Searcher 产出 score 时经由 Scorer（TermQueryScorer）计算 —— 它从字典拿 docFreq、从词频行拿 tf，套 BM25 或 tf-idf 公式。

### Query 的字段与 boost

Field 指定查哪个字段；Boost 是加权系数（SetBoost）—— 布尔查询里每子句的 boost 累加。

### PhraseQuery 的结构

PhraseQuery 带一组 Term 与 Positions —— 要求这些词按给定相对位置出现，底层用 phrase searcher 检查位置。

### 构造查询的工厂函数

NewTermQuery、NewBooleanQuery、NewMatchQuery、NewPhraseQuery —— 代码里不用手搭结构；ParseQuery 把 JSON 映射成这些对象。

### Searcher 树的生命周期

Searcher 创建后要 Close（释放游标/倒排 reader）—— 一次搜索结束由 collector 统一关闭树。

### 查询的 child 列表

BooleanQuery 有 must/should/mustNot 三个 []Query；QueryStringQuery 解析后也变成布尔组合。

### Score 与 Norm

分数是 float64；最终比较前可能会有 query norm（computeQueryNorm）—— 用归一化。

### DisjunctionSearcher 的结构

包着一组子 Searcher，每个带计数（相同文档号 = 命中几次，用于 Min）；它的 Next 取最小 docID。

### ConjunctionSearcher 的结构

一个子 Searcher 的切片 + queryNorm —— 先选 cost 最小的让它驱动，其它按它的位置 Advance。

### Searcher 的 Weight 与 Cost

Weight 是评分权重；Cost 是估计的推进开销 —— 两者都被 conj/disj 用来选驱动方。

### 存字段与 Searcher

Searcher 产出的命中不含字段值 —— 字段值由 Document 读取（与 StoredRow 有关）。

### 查询选项 Options

Searcher(ctx, index, options)：options 里有 ScoreNeeded（是否要分数）与权重等 —— 决定 Searcher 是否算分（不算分更快）。

### 文档号的空间

docID 是 uint64 的全局文档号（在 IndexSnapshot 里由 offsets 映射到段内本地号）—— Searcher 用全局号做对齐。

### 分析器结果与查询构建

MatchQuery 的文本分析后得到 token 列表 → 每个 token 一个 TermQuery → 按 operator 组成 BooleanQuery。

### Searcher 的 String/Dump

调试时 Dump 打印 Searcher 树的形状（哪些子节点、cost）—— 用于排查。

### Searcher 是接口，类型很多

TermSearcher、PhraseSearcher、NumericRangeSearcher、BooleanSearcher、ConjunctionSearcher、DisjunctionSearcher、BoolSearcher —— 每个包在 search/searcher 下。

### TermSearcher 的字段

TermSearcher：term（字段、词项）、count（字典频度）、scorer（打分器）、reader（倒排 reader）。

### Conjunction 的 queryNorm

computeQueryNorm 把各子查询的 norm 乘起来 —— 归一化因子，用于比较。

### Query 的 JSON 形状

ParseQuery 要求有 type 字段（term/boolean/match/…）并带对应参数 —— 序列化后的查询结构稳定。

### Highlight 与 Searcher

高亮需要命中字段的 term vector 位置 —— 与 Searcher 的命中编号一起交给高亮器。

### TermQuery 的 boost

TermQuery.Boost 是指定权重 —— 查询的最终分数乘上它。

## 一次操作里数据怎么变
Searcher 接口：Next(ctx) 产出递增的文档号；Advance(docID) 跳过小于 docID 的 —— 这是对齐的基础。

TermSearcher（NewTermSearcher）：从倒排取词项的文档号序列；ConjunctionSearcher（NewConjunctionSearcher）把子节点的 Next/Advance 对齐成交集，并算 computeQueryNorm。

DisjunctionSearcher：并集 —— 谁小就先出谁。

### 一次 TermSearcher 的推进

TermSearcher 持倒排（TermFieldReader / DictionaryReader）：Next 从倒排取下一个文档号，用频率算分（通过 scorer）。Advance(docID) 直接跳到大于等于 docID。

### 一次 Conjunction 的对齐

ConjunctionSearcher.Next：取各子节点当前最小文档号 m → 让每个子节点 Advance(m) → 都等于 m 才算命中 → 否则把 m 提升为新的最小值再试。

### 一次 Disjunction 的合并

DisjunctionSearcher 取所有子节点里最小的 docID —— 若相同则合并分数。

### 一次 MustNot 的排除

BooleanQuery 的 MustNot 用布尔查的排除实现：must（或 should）的命中里，去掉 mustNot 命中的文档 —— 去重对齐。

### 一次 PhraseQuery 的匹配

TermSearcher 拿到每个词的文档号；对同一文档再检查 termVector 里各词的位置是否相对一致 —— 不是只比文档号。

### 一次 Fuzzy 查询

Fuzziness 把词项扩展成编辑距离内的变体 → 多个 TermQuery 的 Disjunction。

### 一次 Bool 查询的执行顺序

先构造 must 的 conjunction（或 should 的 disjunction），再与 mustNot 求差 —— 生成命中集。

### 一次 TermSearcher 的 Advance 路径

Advance(docID) 实际调用倒排 reader 的 Advance(docID)，跳过多余文档 —— 这是对齐的速度来源。

### 一次 QueryString 的解析

QueryStringQuery 的字符串在 Searcher() 时由 query_string 解析器转成 Query 树（boolean + term + phrase）。

### 一次时间代价的记录

RecordSearchCost 记录一次搜索的耗时到 stats —— 供调优。

### 一次细粒度：Disjunction 的计数

同文档号命中多个子句时，count 累加；达到 Min 才命中（Boolean 的 should 最小满足数）。

### 一次 TopN 的提前停止

collector 取到 N 条后可以叫停（SetEarlyStop），Searcher 不再推进。

### 一次 Count（全部命中数）

有些查询不需要文档，只要数量 —— Searcher 仍要遍历（除非有估计）。

### 一次 Score 缓存

Searcher 可以带一个 scorer 缓存（每个文档只算一次分数）—— 多子句命中同一文档时复用。

### 一次查询的并发

多段/多 Searcher 可用 goroutine 并行推进 —— 结果合并仍按 docID。

### 一次查询的上下文 ctx

Searcher 的每个方法都带 context.Context —— 可以取消（超时/用户取消）。

### 一次子句的顺序优化

构造 conjunction 时按 cost 从小到大排子句 —— 小（文档少）的先驱动。

## 边界与常见误解
Searcher 只产出命中与分数；排序/分页/collector 是 e02。

查询分析：MatchQuery 文本先过字段分析器（d02）；facet 与高亮是另一个子系统。

分数看 ScoringModel（BM25 或 tf-idf）；Searcher 返回的是未归一化的原始分。

- Searcher 不管排序分页

Searcher 只产出（docID, score）；排序、取前 N、分页是 collector（e02）。

- 查询分析在 Searcher() 里做

MatchQuery 的文本先过字段分析器（d02）切成 token，再生成多个 TermQuery —— 这就是查询端与写入端分析器必须一致的原因。

- facet 与高亮是另一个子系统

它们不改变 Searcher 的命中 —— 只是额外的信息收集。

- 分数不随排序变 —— Searcher 产出分数与它最终排第几无关。
- 一次搜索可能需要多次遍历（需要全部命中时对取前 N）—— 由 collector 决定提前停止。

- 同一个文档在多个 Searcher 里都有 —— disjunction 要按 docID 合并分数。
- Searcher 的 Next 不保证返回合法文档号之后还能重来。

- 排序若只按文档号（不按分数）就跳过计分 —— ScoreNeeded=false。
- Query 是可序列化的描述，Searcher 是运行期对象 —— 前者能持久化，后者不能。

- fuzzy 的代价：编辑距离展开会造出很多 TermQuery —— 慢。

- N 个文档的合并：disjunction 用最小堆（或线性扫）取最小 docID。

- 空查询（EmptyQuery）返回所有文档 —— 它是一个特殊 Searcher。

## 机制是什么
Bleve 的查询层是一个极窄的契约加一堆组合：`Query` 接口只有一个方法 `Searcher(ctx, index.IndexReader, mapping.IndexMapping, options) (search.Searcher, error)`。也就是说**查询对象本身不检索，它的唯一职责是把自己翻译成一个 Searcher**。能力用扩展接口探测：`BoostableQuery`（`SetBoost`/`Boost`）、`FieldableQuery`（`SetField`/`Field`）、`ValidatableQuery`（`Validate`）。

`Searcher` 是执行侧契约，方法有 `Next(*SearchContext)`、`Advance(*SearchContext, index.IndexInternalID)`、`Count()`、`Weight()`、`SetQueryNorm(float64)`、`Close()`、`Min()`、`Size()`、`DocumentMatchPoolSize()`、`Optimize(kind, octx)`。核心只有两个：`Next` 取下一个命中，`Advance` 跳到不小于给定文档号的第一个命中。所有内部节点（conjunction、disjunction、filter、boolean）都是「驱动子节点 + 合并结果」。

查询类型是数据，不是行为：`BooleanQuery` 有 `Must`/`Should`/`MustNot`/`Filter` 四组子查询与 `MinShould`；`MatchQuery` 有 `Match`（原始串）、`FieldVal`、`Analyzer`、`Fuzziness`、`Prefix`、`Operator`（`MatchQueryOperatorOr` / `MatchQueryOperatorAnd`）。这些结构体都可 JSON 序列化，`ParseQuery` 靠**键名嗅探**决定反序列化成哪一个类型——先 `UnmarshalJSON` 到 `map[string]interface{}`，再按 `match`/`match_phrase`/`terms`/`term`/`must`/`conjuncts`/`disjuncts`/`query`/`min`/`max` 等键的存在性逐条判。

`ConjunctionSearcher` 的实现是整个执行模型的缩影。它维护 `searchers []Searcher`、`currs []*DocumentMatch`（每个子节点当前指向的文档）、`maxIDIdx`（当前文档号最大的那个子节点下标）。`Next` 的循环是：取 `maxID = currs[maxIDIdx].IndexInternalID`，然后遍历所有子节点——相等就继续；`maxID < currs[i]` 说明找到了新的最大者，更新 `maxIDIdx` 并把之前所有下标（它们都等于旧 maxID）`advanceChild` 到新 maxID；`maxID > currs[i]` 说明第 i 个落在后面，把它 `advanceChild` 到 maxID 并**不推进 i**（要重新检查刚推进过的那个）。循环正常退出意味着所有子节点都等于同一个文档号，此时 `scorer.Score(ctx, currs)` 产出一条命中，然后把所有子节点一起 `Next` 一次。

`TermSearcher` 是最底层叶子：它持有一个 `index.TermFieldReader` 与一个 `TermQueryScorer`。`Next` 从 reader 取下一个 `TermFieldDoc` 交给 scorer 算分，`Advance` 调 reader 的 `Advance`。`Optimize` 是一个可选的优化入口——某些查询组合（如多个 term 的 OR）可以被底层索引的 `OptimizableContext` 合并成一次扫描（例如合并成一次字典前缀扫描），不被支持时返回 nil 表示「优化不了，走通用路径」。

Searcher 契约里还有几个看起来琐碎但必须实现的方法：`Size()` 报告自身内存占用（用于 `memNeededForSearch` 预估，`index_impl.go` 会据此决定是否放行这次检索）、`DocumentMatchPoolSize()` 报告「一次 `Next` 最多会用掉几个池化 DocumentMatch」（收集器据此决定池的预分配大小）、`Min()` 报告「子节点最少需要几个才能产出一条命中」（conjunction 与 disjunction 不同）。这些方法把「内存预算」这件事从运行时猜测变成编译期契约，是 Searcher 能在受控内存里跑的前提。

## 怎么实现的
`BooleanQuery.Searcher` 是一个「先各自编译、再按组合情形挑最省的执行器」的分派器。它先分别把 `MustNot`、`Must`、`Should`、`Filter` 编译成 Searcher，并把编译结果是 `MatchNoneSearcher` 的那些**归一成 nil**（注释写明「if must not is MatchNone, reset it to nil」）。`Filter` 特殊处理：用一份「关闭评分、关闭词向量、关闭 explain、`Score: "none"`」的 `SearcherOptions` 编译，然后包成一个 `FilterFunc` 闭包——闭包里维护一个 `refDoc` 与 `init` 标志，逻辑是「filter searcher 落后就 Advance、相等则通过、超前则不通过」，即标准的归并过滤，且 `refDoc` 用完立刻 `DocumentMatchPool.Put` 回收。

接下来是四条短路：四个都 nil → `NewMatchNoneSearcher`；只有 `Must` → 直接返回它；只有 `Should` → 直接返回它；只有 `Filter` → 用 `NewMatchAllSearcher` 当骨架再包 `NewFilteringSearcher`；只有 `MustNot` → 从 `MatchAll` 出发做减法。这些短路的意义在于**避免为「只有一个子句」的查询造一层无用的内部节点**，因为每层节点都意味着一次额外的 `Next` 转发与一次 DocumentMatch 池取还。

`MatchQuery.Searcher` 展示了「查询对象 → 词项」的翻译全过程。字段取 `q.FieldVal`，空则 `m.DefaultSearchField()`（默认 `_all`）。分析器名取 `q.Analyzer`，空则 `m.AnalyzerNameForPath(field)`——**这就是为什么映射里给字段配的分析器会直接决定查询行为**。取不到分析器就报「no analyzer named ... registered」。然后 `analyzer.Analyze([]byte(q.Match))` 把查询串切成 token，每个 token 变成一个 `TermQuery`（若有 fuzziness 则变 `FuzzyQuery` 并带上 `Prefix` 与 boost）；最后按 `Operator` 决定把这些 term 包成 `DisjunctionQuery`（`Or`，`SetMin(1)`）还是 `ConjunctionQuery`（`And`）。**token 数为 0 时返回 `MatchNoneQuery`**——空查询串不会意外匹配全库。

`ConjunctionSearcher.Next` 里有一个值得注意的细节：`advanceChild` 在调子节点 `Advance` 之前先把旧的 `currs[i]` 还给 `DocumentMatchPool`。整个执行链都严格遵守「DocumentMatch 是池化对象，用完必须 Put」的纪律，`search/pool.go` 的 `DocumentMatchPool` 提供了 `Get`/`Put` 与一个 `TooSmall` 回调（池不够时按回调现场分配）。这是 Bleve 在查询路径上避免 GC 压力的主要手段。

`computeQueryNorm` 与 `SetQueryNorm` 是 tf-idf 时代的产物：conjunction 与 disjunction 会把自己所有子节点的 `Weight()` 求和后开方，得到一个归一化因子并向下传给每个子节点，使「多个子句的加权和」不会随子句数线性放大。这正是 `TermQueryScorer.SetQueryNorm` 里 `queryWeight = queryBoost * idf * queryNorm` 的来源。

`ParseQuery` 的键嗅探有一个特意安排的顺序：先看 `fuzziness` 与 `match`/`match_phrase`/`terms` 的组合，因为 `fuzziness` 是多个查询共有的字段、不能单凭它判定类型；再看 `terms` 时还带一层回退——先试 `PhraseQuery`，失败再试 `MultiPhraseQuery`。空输入与空 map 都解释成 `MatchNoneQuery`，而不是报错。

## 关键取舍
**源码事实：** `Query` 接口只声明 `Searcher` 一个方法，其余能力（boost / field / validate）都是独立的小接口。**源码事实：** `ParseQuery` 用键名嗅探而非显式类型标签，同一次解析里 `terms` 需要「先 Phrase 后 MultiPhrase」两次尝试。**源码事实：** `BooleanQuery.Searcher` 把编译结果为 `MatchNoneSearcher` 的子句归一成 nil。**源码事实：** filter 子句用 `Score: "none"` 且关闭 term vectors 与 explain 编译。**源码事实：** `MatchQuery` 在 token 数为 0 时返回 `MatchNoneQuery`。**源码事实：** `ConjunctionSearcher.Next` 用 `maxIDIdx` 记录当前最大文档号并在对齐后统一 `Next` 全部子节点。**源码事实：** `advanceChild` 会先把旧 `DocumentMatch` 归还池。

**架构推论：** 「查询即编译成 Searcher」让查询结构完全可序列化、可在网络上传输，也把执行策略的优化空间全部留给 Searcher 层。

**架构推论：** 键名嗅探让 JSON 查询「看起来自然」，代价是没有显式类型标签时**字段名冲突会导致歧义**（例如同时含 `fuzziness` 与 `match`），只能靠固定的判定顺序兜住。

**架构推论：** 短路优化省掉的是一层转发，但更重要的是省掉了「无意义的 scorer 合并」——单子句时 `Weight()` 与 `SetQueryNorm` 都不需要重算。

**架构推论：** 文档号驱动的对齐算法（leapfrog / 归并）要求所有 Searcher 都能 `Advance` 到任意文档号，这反过来约束了索引实现必须支持「按文档号跳跃」，也正是 upsidedown 与 scorch 都提供 `Advance` 的原因。

**而有一处主核明显更强：执行计划的可解释性与代价估计。** 主核 `engine/db/` 有逻辑计划 → 物理计划两阶段，能对同一查询给出多种物理方案并选代价最小者，且 `EXPLAIN` 能看到实际选了哪条路径、谓词下推到哪一层；Bleve 的「计划」就是查询树本身，没有代价模型、没有方案选择，只有若干局部短路与 `Optimize` 的机会主义优化。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `search/query/query.go` | `Query` | 唯一方法 `Searcher`，查询即编译器 |
| `search/query/query.go` | `ParseQuery` | 键名嗅探决定反序列化类型，空输入即 match_none |
| `search/query/query.go` | `ExtractFields` | 遍历查询树收集涉及字段（BM25 统计用） |
| `search/query/query.go` | `BoostableQuery` / `FieldableQuery` | 可选能力用小接口探测 |
| `search/query/boolean.go` | `BooleanQuery` | must / should / must_not / filter 四组子句 |
| `search/query/boolean.go` | `Searcher` | 先各自编译再四条短路挑最省的执行器 |
| `search/query/boolean.go` | `AddMust` / `AddShould` / `AddMustNot` | 构造期追加子句 |
| `search/query/boolean.go` | `Validate` | 校验 min should 等组合合法性 |
| `search/query/match.go` | `MatchQuery` | 原始串 + 字段 + 分析器 + 模糊度 + 操作符 |
| `search/query/match.go` | `Searcher` | 选分析器 → 切 token → 变 Term/Fuzzy 查询 → 包成 and/or |
| `search/query/match.go` | `MatchQueryOperator` | `Or`（析取，min 1）/ `And`（合取） |
| `search/query/match.go` | `SetOperator` / `SetFuzziness` | 运行时调操作符与模糊度 |
| `search/searcher/search_term.go` | `TermSearcher` | 叶子：一个 TermFieldReader + 一个 scorer |
| `search/searcher/search_term.go` | `NewTermSearcher` | 走 `newTermSearcherFromReader`，含 term searcher 计数 |
| `search/searcher/search_term.go` | `Next` / `Advance` | 转发到 reader 并用 scorer 算分 |
| `search/searcher/search_term.go` | `Optimize` | 机会主义优化入口，不支持则返回 nil |
| `search/searcher/search_conjunction.go` | `ConjunctionSearcher` | 文档号对齐（leapfrog） |
| `search/searcher/search_conjunction.go` | `Next` | maxIDIdx 对齐循环，全部相等才产出 |
| `search/searcher/search_conjunction.go` | `Advance` | 逐个推进落后子节点后递归 `Next` |
| `search/searcher/search_conjunction.go` | `computeQueryNorm` | 子句 weight 求和开方，向下传播 |

## 参考
- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Bleve 文档：查询类型](https://blevesearch.com/docs/Query/)
- [Lucene 查询执行模型](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/package-summary.html)
- [bleve_index_api 读取接口](https://github.com/blevesearch/bleve_index_api)

## 与主核 / AI 的关系
主核 `engine/db/` 的查询执行是「逻辑计划 → 物理计划 → 火山模型」，Bleve 的查询执行是「查询树 → Searcher 树 → 文档号对齐」。前者有代价模型、能做方案选择；后者没有，但有极强的组合性与可序列化性。

**其一，把「描述」与「执行」彻底分开。** `Query` 只有 `Searcher` 一个方法，其余全是数据；这让同一份查询 JSON 能在客户端构造、在服务端执行、也能被缓存与重放。**agent 的工具调用描述同样应保持纯数据，执行器另行编译。**

**其二，能力用小接口探测，不要塞进主接口。** `BoostableQuery`/`ValidatableQuery` 让新增能力零侵入，与主核 SPI 抽象同一思路：窄接口 + 可选扩展。**可选的校验、可解释性、限流开关都该走这条路径。**

**其三，文档号驱动是倒排检索的最优执行模型。** 所有节点都能 `Advance` 到任意文档号，于是「求交集」退化成一次归并扫描。**凡是「多个有序候选集求交/并」的场景（包括 agent 的多路召回），都该先做有序化再归并**，而不是用哈希集合。

**其四，短路要按「省掉多少」排序，池化对象要谁取谁还。** 只有 must 时直接返回它，省掉一层转发与一次 queryNorm 重算；`advanceChild` 先 Put 再 Advance。**执行器里每一层包装都是成本，而一旦有一处忘了归还池化对象，池就退化成分配器。**

**其五，查询解析不要靠猜。** `ParseQuery` 的键名嗅探已经出现「先 Phrase 后 MultiPhrase」的两次尝试，这是歧义的代价。**新设计应显式带类型标签**，让解析无歧义、错误可定位、门禁可校验。
