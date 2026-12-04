---
project: bleve
feature: query-searcher
title: 查询类型与 Searcher 执行
page_type: feature
schema_version: 1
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
## 一句话职责

定义「一个查询」如何把自己编译成一棵 Searcher 树，并让这棵树以「文档号递增」的方式推进——每个内部节点负责把子节点的文档号对齐，只有全部对齐才产出一条命中。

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
