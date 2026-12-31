---
project: bleve
feature: scoring-ranking
title: 打分、排序与分页
page_type: feature
schema_version: 2
refs:
  - path: search/scorer/scorer_term.go
    symbols: [TermQueryScorer, computeIDF, docScore, Score, SetQueryNorm]
  - path: search/util.go
    symbols: [BM25_k1, BM25_b, BM25Stats, RecordSearchCost]
  - path: search/sort.go
    symbols: [SortOrder, ParseSortOrderStrings, SortField, SortScore, CompareScoreDescending, RequiresScore]
  - path: search/collector/topn.go
    symbols: [TopNCollector, Collect, NewTopNCollectorAfter, SetEarlyStop, FilterHitsBySearchAfter]
  - path: ./search.go
    symbols: [SearchRequest, Validate, SetSearchAfter, IsScoreFusionRequested, NewSearchRequestOptions, validatePagination]
---

<figure class="wiki-viz" data-viz="bleve-e02-scoring-ranking" data-kind="flow-chart" data-title="Bleve 打分、排序与分页：BM25 或 tf-idf，TopN 与游标"></figure>

## 一句话职责
把一条命中算成一个分数（BM25 或 tf-idf）、按多个排序键定出先后、并只保留前 N 条 —— 同时用「游标分页」而不是深 offset 来支持翻页。

场景一：按分数降序 —— TopNCollector 用堆保留前 N 条。

场景二：按字段排序（如 price asc）—— SortField 与 SortScore 可组合。

场景三：翻页 —— SearchAfter 游标。

这一页讲三件事：打分公式（机制）、排序与 TopN（实现）、以及游标分页的边界（取舍）。

## 先讲个场景
### 两种打分模型

BM25：idf 乘以 (tf 乘 (k1+1)) 除以 (tf + k1 乘 (1 - b + b 乘 文档长度/平均长度)) —— 通过 k1、b 控制饱和度与长度惩罚。tf-idf：idf 乘 tf。由 ScoringModel 选择（BM25 是默认较新的版本）。

### 排序键可以多个

Sort 是一组 SortField/SortScore —— 多键比较时按下标顺序（第一键相同再比第二键）。降序用 SortOrder.Desc。

### 场景四：用 SortField 排价格

Sort 用 number 类型的 price 字段降序 —— SortField 按数值比较；docValues 让这不需要读原始文档。

### 场景五：SearchAfter 翻到第二页

第一次的结果里最后一条带 SortValue；把它填回 SearchAfter，第二次查询只取严格在其之后的命中。

### 场景六：size 为 0 只要总数

只要 Total 与统计、不要结果 —— TopNCollector 的 size 为 0 时只计总数。

### 场景七：融合排序（RRF）

多路查询的分数按名次融合 —— IsScoreFusionRequested 为真时走融合路径。

### 场景八：按字段排价格但字段缺失

Missing=MissingLast 让没有 price 的文档排在最后 —— missing 策略决定缺失值排哪。

### 场景九：Explain 看打分因子

Explain=true 时每个命中带 Explain 对象 —— idf、tf、norm、boost 的分解，用来解释「为什么这条排第一」。

## 数据结构长什么样
TermQueryScorer：computeIDF、docScore、Score、SetQueryNorm —— 给一个词项的命中打分。

BM25 参数（search/util.go）：BM25_k1、BM25_b、BM25Stats —— k1 控词频饱和、b 控长度归一。

SortOrder：asc/desc；ParseSortOrderStrings 解析排序字符串（-field 表示降序）。SortField（字段）、SortScore（分数）、RequiresScore。

### TermQueryScorer 的字段

TermQueryScorer：sum（queryNorm）、idf（computeIDF）、nodeStats（文档数/字段文档数）、termFreq、fieldNorm —— 打分时全依赖它。

### BM25 的三个参数

BM25_k1（默认 1.2）、BM25_b（默认 0.75）、BM25Stats —— search/util.go 里的常量（版本相关）。BM25Stats 提供 k1/b 与平均文档长度。

### SortOrder 与 ParseSortOrderStrings

SortOrder：Asc（true）、Desc（false）—— 解析字符串时以 - 开头表示降序，返回 (SortOrder, field)。

### SortField 与 SortScore

SortField：By（number/string）、Field（字段名）、SortOrder、Missing（缺失值策略）—— 跳过 missing 或排最后。SortScore：按分数。

### TopNCollector 的字段

TopNCollector：size（N）、heap（命中堆）、comparator（排序比较器）、total（总命中数）、took（耗时）、searchAfterFilter。

### SearchRequest 的字段

SearchRequest：Query、Size、From、Sort、Highlight、Facets、Explain、SearchAfter、Fields —— 参数齐全的请求对象。

### SortField 的 By 枚举

SortField.By：SortFieldAuto / SortFieldNumber / SortFieldString —— 自动是按字段类型推断（number 用数值比较）。

### ScoreFusion 的分数

IsScoreFusionRequested：多个查询的分数按 RRF（Reciprocal Rank Fusion）之类合成 —— 排序输入变成一个融合分。

### nodeStats 的真实字段

nodeStats：total（文档总数）、docCount（含该字段的文档数）、sumTotalTermFreq（总词频）、sumDocFreq（总文档频度）、length（字段长度）—— idf 与 norm 的来源。

### scoring 的模型选择

ScoringModel 可以是 bm25 / tf-idf —— 由映射配置；默认 BM25。两者共用 idf，只在 tf 归一化上不同。

### SortField 的 missing 策略

Missing 可以是 MissingFirst / MissingLast —— 决定没有该字段的文档排哪。

### 排序与聚合的索引

排序字段通常要 DocValues（列存）—— 不用读文档即可取排序值。

### SearchResult 的结构

SearchResult：Status、Request、Hits（[]*search.DocumentMatch）、Total、Took、Cost、MaxScore、Facets —— 查询的最终产物。

### DocumentMatch 的字段

DocumentMatch：ID、Score、Expl、Locations（字段位置，给高亮）、Sort（排序键值）—— 收集器堆里的元素。

### comparator 的接口

Sort 实现 Compare/SortValue/Reverse/RequiresScore —— 每个排序键都实现它，TopN 用它的比较结果。

### 分数是 float64

Score 是 float64 —— 排序比较用大于/小于。

### 命中的 Locations 与高亮

DocumentMatch.Locations：每个字段里的命中位置（来自 termVector）—— 高亮器据此插标签。

### 排序键值 SortValue

SortValue 是这一条命中的排序键值 —— SearchAfter 游标就是存它。

### 排序方向的表示

SortOrder.Asc = true，Desc = false —— Compare 时按 Reverse() 取反。

### SortField 的 By 默认值

默认 SortFieldAuto：看映射里字段类型（number → 数值比较、string → 字典序）。

### SortScore 的 Asc

按分数排序默认是降序（Desc）—— 高分在前。

### TopN 的排序键要求

TopN 只在某个排序键下有意义 —— 没有 Sort 时按分数降序。

### Comparer 共享

多个排序键组成 SortChain：Compare 逐个比较，直到分出胜负。

### MaxScore 估算

MaxScore 可以由字典给出上界，用于提前终止。

### SearchRequest.SearchAfter 的类型

SearchAfter 是 []interface{}（排序键值的通用容器）—— 反序列化时按排序键类型还原。

### 命中里的 _id

DocumentMatch.ID 是文档的 _id 字段值 —— 从存储字段里取的字符串。

### Normalization 与 Explain

Explain 对象记录分数的分解项（idf、tf、fieldLength、boost）—— 调试排序时最有用的数据结构。

### Collector 接口

Collector{Collect(ctx, docMatch)、SetSize} —— TopN 只是它的一个实现。

### DocValues 与 SortField

SortField 读的是 DocValues 里的值 —— 不需要读原始文档。

## 一次操作里数据怎么变
TopNCollector：维护一个大小为 N 的堆，每条命中插入后按比较器淘汰最差的；Collect(ctx, id, index, score) 是入口。

SetEarlyStop / EarlyStop：取够 N 条后可以停止推进。FilterHitsBySearchAfter：游标之后的结果。

CompareScoreDescending 是分数比较器；多排序键时按优先级字典序比。

### 一次 TermQueryScorer.Score 的流程

拿 docFreq 算 idf → 拿 termFreq 与 fieldNorm 代入公式（BM25 或 tf-idf）→ 乘 sum（归一化）→ 返回分数。

### 一次 TopNCollector.Collect

每个命中进来：若堆未满 → 加入；满了 → 与堆顶（最差的）比较，若更好的则替换并 sift。

### 一次 SetEarlyStop 的提前收尾

收集够 N 条后返回 EarlyStop —— 上层停止遍历 Searcher；结果依然是已见全集中前 N 名（靠堆的比较器保证）。

### 一次 FilterHitsBySearchAfter

对游标之后的命中做过滤：比较每条命中的排序键与游标值，只留严格更大的（或降序时更小的）。

### 一次 Search 的尾流程

SearchRequest 交给 SearchInContext → 构建 Searcher 树 → TopNCollector 收集 → SearchResult（Hits + Total + Took）→ 过滤与高亮。

### 一次 Explain 的输出

Explain=true 时，每条命中带打分解释（idf、tf、norm 等）—— 调试用。

### 一次 Multi-Search 的分数

两次查询的分数归一化后可以合（score fusion）—— 归一化因子就是 queryNorm。

### 一次分数洗牌问题

相同分数的并列：比较器要有确定次序（docID 做最终 tie-break）—— 否则游标分页会漏或重。

### 一次 RRF 融合公式

RRF：score = sum(1 / (k + rank_i)) —— 把多路结果按名次合成分数（k 是常数，通常 60）。

### 一次 TopN 的内存

堆里存的是命中（ID + score + 排序值）—— 不是文档内容；取结果时再按文档 ID 读字段。

### 一次排序的 tie-break

比较器先比第一键，相同再比第二键……都不分高下时按 docID —— 保证全序。

### 一次 Size=0 的查询

只要 Total/统计、不要结果 —— TopNCollector 的 size 为 0 时只计总数。

### 一次 Size 很大的查询

Size 超过阈值会告警 —— 深翻页应该改用 SearchAfter。

### 一次 From 与 SearchAfter 互斥

Validate 检查：设置了 SearchAfter 时 From 必须为 0 —— 两种分页不能混用。

### 一次 Facet 与 TopN 并存

FacetCollector 与 TopNCollector 可以并行收集（不同的 Collector），结果合并成 SearchResult。

### 一次 EarlyStop 的精度

提前停止只能保证「已见的前 N」；若后续还有更高分 —— 必须有阈值判断（如 MaxScore）才能安全停。

### 一次 sort 为 nil

请求没指定 Sort 时默认按分数 —— 这时 ScoreNeeded 为 true。

## 边界与常见误解
分页用游标：SearchRequest.SetSearchAfter(vals) 设游标（上次最后一条的排序键值），下次只取严格在其之后的命中；validatePagination 校验分页参数。

深 offset 要跳过 N 条 —— 游标直接定位，代价不随页数增长。

游标值必须与排序键一致（Sort 与 SearchAfter 配对）。

SearchRequest.Validate 检查请求合法性；IsScoreFusionRequested 是融合排序（多个查询分数合成）。

- 分数未归一化

Searcher/Scorer 返回的是原始分（idf 乘 tf）；queryNorm 是融合多个查询时才做。

- 排序决定要不要算分

排序只按字段（不按分数）时 ScoreNeeded=false —— 跳过打分更省。

- 深分页的两种方式

offset 要跳过前 N 条；SearchAfter 游标直接定位。但游标要求稳定的排序键 —— 若排序不稳定（并列），会漏或重。

- 分数与排序的稳定性：相同分数时必须用额外键（docID）保证全序。
- Highlights、Facets 需要额外遍历，不能只靠 TopN 的堆。

- 分数在未归一化时不可跨查询比较（不同查询的 queryNorm 不同）。
- MaxScore（最高分）与总命中数来自统计估算，未必精确。

- Size 上限与 From 上限由 Validate 检查 —— 太深会被拒。
- 分数不是概率 —— 只用于相对排序。

- 分数与排序是完全解耦的函数：SortScore 才用到 Score，SortField 不用。

## 机制是什么
这一层由三块拼起来：**打分器**（`TermQueryScorer`，把词频、文档频率、字段长度折成一个 float64）、**排序键**（`SortOrder`，一串 `SearchSort`，每个能把自己需要的信息编码成一个字符串）、**收集器**（`TopNCollector`，维护 size + skip 条候选的小顶堆或有序切片）。

打分的关键设计是**两条公式共存于同一个打分器**。`TermQueryScorer` 的字段里有 `avgDocLength`，`docScore` 用它分流：`avgDocLength > 0` 说明索引开了 BM25，走

```
score = idf * (tf * k1) / (tf + k1 * (1 - b + b * fieldLength / avgDocLength))
```

其中 `k1` 与 `b` 是包级变量 `search.BM25_k1 = 1.2`、`search.BM25_b = 0.75`（注释明说默认值照 Elasticsearch）。`avgDocLength == 0` 则走经典 tf-idf：`score = tf * norm * idf`。

IDF 也分两支，都在 `computeIDF` 里：BM25 用 `log(1 + (docTotal - docTerm + 0.5) / (docTerm + 0.5))`，tf-idf 用 `1 + log(docTotal / (docTerm + 1))`。注意**判据依然是 `avgDocLength > 0`**，不是看配置项——这是个隐式开关。

`SortOrder` 是一个可比较键的列表，比较逻辑在 `Compare`：按顺序逐个比，先看该位置是否「用 Score 排序」（`cachedScoring[x]`，由 `CacheIsScore` 预算好），是则比 `i.Score`/`j.Score`，否则比预先编码进 `i.Sort[x]`/`j.Sort[x]` 的字符串；发现差异就按 `cachedDesc[x]` 决定是否取反并立即返回。全部相等时用 `HitNumber`（命中序号）做最终 tie-break，保证结果稳定。

`SortField` 负责把「字段值」变成一个可比较字符串：`UpdateVisitor(field, term)` 在遍历文档值时收集候选 term，`filterTermsByType` 处理数值/日期的前缀编码（只保留 shift 为 0 的那一档），`filterTermsByMode` 在多值字段上用 `SortFieldMin`/`SortFieldMax` 选一个，缺失值则按 `SortFieldMissing` 与 `Desc` 返回 `HighTerm` 或 `LowTerm`。`HighTerm` 是 `utf8.MaxRune` 重复三次，`LowTerm` 是单个 `0x00` 字节——两个哨兵值。

## 怎么实现的
打分路径从 `newTermSearcherFromReader` 开始。它先 `search.RecordTermSearcher(ctx)`（这是全查询的 term searcher 总数限制的计数点），再从 ctx 里取 `GetScoringModelCallbackKey` 对应的回调问「当前该用哪个打分模型」。返回 `index.BM25Scoring` 就走 `bm25ScoreMetrics`：读 `BM25Stats`（若 ctx 里有预搜数据就用它，否则现算 `DocCount` + `FieldCardinality(field)`），然后 `avgDocLength = math.Ceil(FieldCardinality / DocCount)`。返回 tf-idf 或未知则 `tfIDFScoreMetrics` 只取 `DocCount`，`avgDocLength` 留 0。最后 `scorer.NewTermQueryScorer(term, field, boost, count, reader.Count(), avgDocLength, options)`。

注意 `docTerm` 来自 `reader.Count()`——这正是 upsidedown 从词典行直接读出计数、scorch 从段内词典读的那个数，所以**「文档频率」是一次 O(1) 查询而不是扫描**。

`TermQueryScorer.Score` 是逐命中的计算。它先 `ctx.DocumentMatchPool.Get()` 取一条可复用的 `DocumentMatch`；只有 `includeScore` 或 `Explain` 为真才真的算分。`tf` 取 `SqrtCache[int(termMatch.Freq)]`（词频的平方根有查表缓存，`MaxSqrtCache` 以内直接查，超出才 `math.Sqrt`）——这就是 tf-idf 里那个 `sqrt(tf)`。然后 `docScore(tf, termMatch.Norm)` 得到分数与模型名，`Explain` 打开时还会构造一棵完整的解释树（tf / saturation / idf 三支，BM25 模式下的 `saturationExplanation` 里还嵌了 `fieldNorm` 子节点）。若 `queryWeight != 1.0` 就再乘一次并追加一层解释。最后把词向量位置信息摊进 `FieldTermLocations` 供高亮使用。

排序路径由 `TopNCollector` 承担。`getOptimalCollectorCompare` 有一个重要特化：**当排序只有一个键、且该键是 Score、且方向是降序**（即最常见的「按相关度降序」），直接返回 `search.CompareScoreDescending` 这个无闭包的函数，省掉每次比较的间接调用与 `cachedScoring` 数组查找。`CompareScoreDescending` 自己也是「先比分数、分数相同比 HitNumber」。

`getOptimalCollectorStore` 按规模选容器：`size + skip > 10` 用堆（`newStoreHeap`），否则用有序切片（`newStoreSlice`）。小规模时插入排序的常数因子比堆的维护成本低，这是个经验分界。

`Collect` 的主体是一个拉取循环：`searcher.Next(searchContext)` 取一条，`totalDocs % searchContext.CheckDoneEvery`（1024）时检查 `ctx.Done()` 支持取消；非嵌套模式下 `basicPrepare` 后若 `fastPrepare`（只需分数排序、不加载字段）就直接 `next.Sort = sortByScoreOpt`（固定 `[]string{"_score"}`），否则走完整的 `prepareDocumentMatch` 加载字段与排序值；再交给 `dmHandler` 收入 store。`hc.earlyStopN > 0 && hc.total >= uint64(hc.earlyStopN)` 时提前终止并置 `earlyStopped`。

`SetEarlyStop` 的启用条件写在 `SearchIndex` 的调用方（`index_impl.go` 的 `SearchInContext`）里，是一串合取：`Score == "none"` 且 `Size > 0` 且没有 facets 且不是 KNN 请求 且没有 `SearchAfter` 且不是反向执行 且排序只有一个键且该键 `RequiresScoring()` 且不是嵌套模式。**这条长条件是「提前停」正确性的完整前提，缺一不可**——因为少返回的命中会影响分面计数、KNN 合并、游标位置与字段排序。

游标分页走 `NewTopNCollectorAfter` + `FilterHitsBySearchAfter`。前者用 `createSearchAfterDocument(sort, after)` 造一条「假文档」当比较基准：它把用户传回的字符串按每个排序键的类型编码（`encodeSearchAfter`：数值走 `numeric.Float64ToInt64` 再 `MustNewPrefixCodedInt64`，日期走 `UnixNano` 再前缀编码，字符串原样返回），并把需要 docID / score 的位置填进假文档的 `ID` / `Score`。后者在收集完成后遍历命中，只保留 `sort.Compare(hit, searchAfter) > 0` 的那些——**一行原地压缩（`hits[idx] = hit; idx++`）就完成了过滤，没有额外分配**。

`SearchRequest.Validate` 把所有分页约束集中前置：`SearchAfter` 与 `SearchBefore` 互斥、二者都不能与 `From != 0` 同用、长度必须等于 `Sort` 长度；`validatePagination` 逐位按排序键的类型校验游标值能否解析；`IsScoreFusionRequested` 为真时禁止游标且排序必须为空或严格等于 `AllowedFusionSort`（`[{SortScore, Desc: true}]`）。

## 关键取舍
**源码事实：** BM25 与 tf-idf 的分流判据是 `avgDocLength > 0`，而不是读一个显式的「打分模型」布尔。**源码事实：** `BM25_k1` 与 `BM25_b` 是包级可变变量（`1.2` / `0.75`），注释注明默认值照 Elasticsearch 并给了两篇参考。**源码事实：** tf 用的是平方根（`SqrtCache`），不是原始词频。**源码事实：** 比较器在「单键 + Score + 降序」时特化成 `CompareScoreDescending`。**源码事实：** `size + skip > 10` 用堆，否则用有序切片。**源码事实：** 提前停止的启用条件是一串七项合取，其中包含「排序只有一个键且该键需要打分」。**源码事实：** `FilterHitsBySearchAfter` 原地压缩命中切片，不分配新切片。**源码事实：** 游标值会按排序键类型重新前缀编码，`SortFieldAuto` 因为无法推断类型而原样保留字符串。

**架构推论：** 「用一个数值阈值当两个模式的开关」是简洁但脆弱的写法：任何让 `avgDocLength` 意外为 0 的路径都会静默退回 tf-idf，而分数尺度完全不同。

**架构推论：** `BM25_k1`/`BM25_b` 是全局变量而非映射配置项，意味着同一个进程内所有索引共享同一组参数，无法按索引调。

**架构推论：** 排序键被编码成字符串而非结构化值，让比较变成纯字节比较，代价是数值/日期必须先前缀编码，且用户传回的游标必须按同一规则重新编码——**这是 `validatePagination` 存在的根本原因**。

**架构推论：** 提前停止是「用正确性换延迟」的风险点，它的条件之所以如此冗长，是因为每个被排除项都曾经是一个 bug 场景。

**而有一处主核明显更强：统计信息的持久化与代价反馈。** 主核 `engine/db/` 把统计信息（行数、直方图、页数）存进 catalog 并能被 `EXPLAIN` 与优化器直接消费，可以回答「这个谓词选择率多少、该走索引还是顺序扫描」；Bleve 的 BM25 统计（`DocCount`、`FieldCardinality`）要么在每次查询前现算，要么靠跨分片的预搜（`BM25PreSearchDataKey`）拼出来，既不持久化也不参与任何计划决策。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `search/scorer/scorer_term.go` | `TermQueryScorer` | 词项打分器，tf-idf 与 BM25 两套字段并存 |
| `search/scorer/scorer_term.go` | `computeIDF` | IDF 两支：BM25 平滑式 / tf-idf 对数式 |
| `search/scorer/scorer_term.go` | `docScore` | 按 `avgDocLength` 分流两条打分公式 |
| `search/scorer/scorer_term.go` | `Score` | 逐命中算分，Explain 时构造解释树 |
| `search/scorer/scorer_term.go` | `SetQueryNorm` | 写入 queryNorm 并重算 queryWeight |
| `search/util.go` | `BM25_k1` | 词频饱和参数，包级可变，默认 1.2 |
| `search/util.go` | `BM25_b` | 字段长度归一化参数，包级可变，默认 0.75 |
| `search/util.go` | `BM25Stats` | 文档总数 + 每字段基数，跨分片预搜的载体 |
| `search/util.go` | `RecordSearchCost` | IO 成本上报，按查询类型分桶 |
| `search/sort.go` | `SortOrder` | 多键排序，逐键比较 + HitNumber 兜底 |
| `search/sort.go` | `ParseSortOrderStrings` | `field` / `-field` / `_score` / `_id` 简写解析 |
| `search/sort.go` | `SortField` | 字段排序键：类型过滤、多值模式、缺失值哨兵 |
| `search/sort.go` | `SortScore` | 按分数排序的键 |
| `search/sort.go` | `CompareScoreDescending` | 特化的分数降序比较器（分数相同比命中序） |
| `search/sort.go` | `RequiresScore` | 判断排序是否依赖分数（决定是否必须算分） |
| `search/collector/topn.go` | `TopNCollector` | 保留 size+skip 条候选的收集器 |
| `search/collector/topn.go` | `Collect` | 拉取循环 + 取消检查 + fastPrepare + 提前停 |
| `search/collector/topn.go` | `NewTopNCollectorAfter` | 带游标的构造，注入 search_after 假文档 |
| `search/collector/topn.go` | `SetEarlyStop` | 设定提前停阈值（由调用方按条件启用） |
| `search/collector/topn.go` | `FilterHitsBySearchAfter` | 原地过滤出排序键严格大于游标的命中 |
| `search.go` | `SearchRequest` | 查询 + 分页 + 排序 + 分面 + 高亮的请求体 |
| `search.go` | `Validate` | 分页与分数融合的组合约束集中校验 |
| `search.go` | `SetSearchAfter` | 设置游标分页的 after 键 |
| `search.go` | `IsScoreFusionRequested` | 是否需要分数融合（RRF 等） |
| `search.go` | `NewSearchRequestOptions` | 默认 size=10、from=0、explain=false |
| `search.go` | `validatePagination` | 按排序键类型逐位校验游标值 |

## 参考
- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Elasticsearch BM25 参数说明](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-similarity.html)
- [BM25 的 b 与 k1 如何选](https://www.elastic.co/blog/practical-bm25-part-3-considerations-for-picking-b-and-k1-in-elasticsearch)
- [Bleve 文档：排序](https://blevesearch.com/docs/Sorting/)

## 与主核 / AI 的关系
主核 `engine/db/` 的排序是「算子 + 外部排序」，Bleve 的排序是「编码成字符串再逐字节比较 + 前 N 堆」。前者能处理超出内存的大结果集，后者只保留前 N 条候选。

**其一，模式开关不要藏在阈值里。** BM25 与 tf-idf 靠 `avgDocLength > 0` 分流，任何让这个值为 0 的路径都会静默换公式。**agent 里凡是「两种算法共存」的地方，都要有显式枚举开关**，否则分数尺度会在运行中漂移而无人察觉。

**其二，可调参数要落到配置而不是全局变量。** `BM25_k1`/`BM25_b` 是包级变量，同进程所有索引共享。**检索参数、超时、重试次数这类量都必须能按索引/按租户配**，否则多租户无法调优。

**其三，前 N 收集比全排序省得多。** 堆维护 size 个候选，内存与总命中数无关。**agent 的「取最相关 k 条记忆」同样应只维护 k 元堆，而不是全排序再切片。**

**其四，游标分页优于深 offset，但前提要写死。** `search_after` 用「上一页最后一条的排序键」定位，避免 offset 越大越慢；代价是游标必须按排序键类型重新编码，这正是 `validatePagination` 存在的原因。同理，`SetEarlyStop` 的启用条件是七项合取，缺一项就会出错（分面少计、KNN 漏并、游标错位）。**凡是需要稳定翻页的接口都应默认提供游标分页，而任何「提前退出」优化都要把全部前提写成可读的合取条件，并逐项说明为什么必须为真。**

**其五，前 N 收集 + 统计可被计划消费。** 堆只维护 size 个候选，内存与总命中数无关；但 BM25 的 `DocCount`/`FieldCardinality` 只在打分时用，不参与任何计划决策。**agent 的「取最相关 k 条记忆」同样应只维护 k 元堆；若要更进一步做「走关键词还是走向量」的路由，就必须把这层统计持久化并暴露给路由器。**
