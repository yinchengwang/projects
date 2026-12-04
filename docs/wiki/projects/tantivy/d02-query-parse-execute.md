---
project: tantivy
feature: query-parse-execute
title: 查询解析到 Weight 与 Scorer 的执行链
page_type: feature
schema_version: 1
refs:
  - path: src/query/query_parser/query_parser.rs
    symbols: [QueryParser, parse_query, build_query_from_user_input_ast, set_conjunction_by_default]
  - path: src/query/query_parser/logical_ast.rs
    symbols: [LogicalAst, LogicalLiteral, simplify]
  - path: src/query/weight.rs
    symbols: [Weight, for_each_pruning, scorer_danger]
  - path: src/query/query.rs
    symbols: [Query, EnableScoring, weight]
  - path: src/core/searcher.rs
    symbols: [Searcher, SearcherGeneration, search_with_executor, doc_freq]
  - path: src/core/executor.rs
    symbols: [Executor, multi_thread, single_thread, spawn_blocking]
---
## 一句话职责

把用户输入的查询字符串降成 AST、再降成「绑定到某次搜索的 Weight」，最后按段扇出成 Scorer 逐文档喂给收集器。

## 机制是什么

**一次搜索要穿过三层对象，`Query` trait 的文档把它讲得最清楚。** 原文：「a `Query` is a recipe to define a set of documents as well the way to score them」；「a [`Weight`] is this recipe tied to a specific [`Searcher`]. It may for instance hold statistics about the different term of the query.」；「a [`Scorer`] is a cursor over the set of matching documents, for a specific [`SegmentReader`].」三层的形状约束是「Query 可跨段复用、Weight 绑一次搜索、Scorer 只服务一个段」——因为 BM25 统计是全局的（idf 要 N 与 n），而倒排是段内的。

**`EnableScoring` 是一个显式的「要不要算分」开关。** `query.rs` 里它是枚举，有四个构造入口：`enabled_from_searcher`、`enabled_from_statistics_provider`、`disabled_from_searcher`、`disabled_from_schema`。`Query::weight` 的注释说明关掉它能提速：「If scoring is not required, setting `scoring_enabled` to `false` can increase performances.」`weight.rs` 的 `Weight::for_each` 也因此在实现里直接传 `boost = 1.0`。

**解析器语法面挺宽，但实现分得很干净。** `QueryParser` 的文档列出了全部语法：`AND`/`OR`（`AND` 优先）、`+`/`-` 前缀、引号短语（配合 `~slop` 与 `*` 前缀）、`field:[a TO c}` 范围（`[]` 含、`{}` 不含）、`IN [a b cd]` 集合、rfc3339 日期、`field:*` 存在查询、纯 `*` 全匹配、`^boost` 提升、字段级 boost 与 fuzzy。注释还给了一个反直觉例子：「`(+x y)` matches the same document set as simply `x`, but `y` will help refining the score.」——`+` 只要求必含，`y` 是「可选但参与打分」。

**AST 只有三种节点。** `LogicalAst` 是 `Clause(Vec<(Occur, LogicalAst)>)` / `Leaf(Box<LogicalLiteral>)` / `Boost(Box<LogicalAst>, Score)`。`LogicalLiteral` 枚举了 `Term`、`Phrase { terms, slop, prefix }`、`Range { lower, upper }`、`Set { elements }`、`All`、`Regex { pattern, field }`、`Exists { field }`。也就是「一切查询都是「布尔子句树 + 七种叶子」」。

**真正的语法解析在外部 crate。** ARCHITECTURE.md：「While the [QueryParser] struct is located in the `query/` directory, the actual parser combinator used to convert user queries into an AST is in an external crate called `query-grammar`. This part was externalized to lighten the work of the compiler.」所以 `query_grammar::parse_query(query)` 出 `UserInputAst`，再由 `QueryParser` 结合 schema 与 tokenizer「解释」成 `LogicalAst`。

**解释阶段才用到 schema 与分词器。** 这就是为什么要有两个 AST：`UserInputAst` 是「纯文本结构」，`LogicalAst` 是「已在某个 schema 下解析过的 Term」。`build_query_from_user_input_ast` 的文档解释了暴露它的原因：「This can be useful if the user input AST parsed using [`query_grammar`] needs to be inspected before the query is re-interpreted w.r.t. index specifics like field names and tokenizers.」

## 怎么实现的

**`parse_query` 是五步流水。** 先 `query_grammar::parse_query` 出 `UserInputAst`（失败映射成 `QueryParserError::SyntaxError`），再 `compute_logical_ast_lenient` 变 `LogicalAst`，然后处理全负查询、`ast.simplify()`、最后 `convert_to_query(&self.fuzzy, logical_ast)`。

**「全负查询」被自动修正而不是拒绝。** `compute_logical_ast_lenient` 里 `if all_negative(&ast)` 就 `err.push(QueryParserError::AllButQueryForbidden)` 并 `make_non_negative(&mut ast)`。`make_non_negative` 的做法很直白：往子句里 `push((Occur::Should, LogicalLiteral::All.into()))`——即把 `-x` 变成 `-x OR *`。`all_negative` 的判定是「叶子不算负；`Boost` 透传；`Clause` 的所有子句都得是 `MustNot` 或本身全负」。

**`simplify` 做的是扁平化与空子句消除。** `LogicalAst::simplify` 先递归简化子节点，然后「If clauses below have the same `Occur`, we can pull them up」——把嵌套的同 `Occur` 子句提平。`write` 侧还有一层 `trim_ast`：`flat_map` 掉 `None` 子节点，若整棵 `Clause` 空了就返回 `None`，最终 `convert_to_query` 拿到 `None` 就返回 `Box::new(EmptyQuery)`。

**`convert_to_query` 是结构同构的递归。** `Clause` 递归后 `Box::new(BooleanQuery::new(occur_subqueries))`，并断言「Should not be empty after trimming」；`Leaf` 走 `convert_literal_to_query`；`Boost(ast, boost)` 递归后包一层 `BoostQuery::new(query, boost)`。

**宽容解析把错误变成「匹配空」。** `parse_query_lenient` 的文档：「This variant parses invalid query on a best effort basis. If some part of the query can't reasonably be executed (range query without field, searching on a non existing field, searching without precising field when no default field is provided...), they may get turned into a 'match-nothing' subquery.」错误以 `Vec<QueryParserError>` 返回，查询本身照常构造。内部用 `try_tuple!` 宏把 `Err` 转成 `(None, vec![e])`，让「局部失败不影响整体」写起来不脏。

**`weight` 之后是「按段扇出」。** `Searcher::search_with_executor` 的流程被文档写成了四步：「setup the collector and informs it that the segment being processed has changed; creates a SegmentCollector ...; creates a `Scorer` object associated for this segment; iterate through the matched documents and push them to the segment collector.」代码只有一句关键：`executor.map(|(segment_ord, segment_reader)| collector.collect_segment(weight.as_ref(), segment_ord as u32, segment_reader), segment_readers.iter().enumerate())`，最后 `collector.merge_fruits(fruits)`。

**`Executor` 两种形态，接口完全一致。** `Executor::SingleThread` 直接 for 循环（注释「Avoid `collect`, since the stacktrace is blown up by it, which makes profiling harder.」）；`ThreadPool` 用 `crossbeam_channel::unbounded()` 收 `(idx, fruit)`，`pool.scope` 内 spawn，外层先建 `Vec<Option<R>>` 占位再按 idx 回填，最后检查 `results.len() != num_fruits` 就报 `InternalError("One of the mapped execution failed.")`。注释还强调：「Regardless of the executor, panics in the task will propagate to the caller.」

**多线程搜索的收益有明确定位。** `search_with_executor` 的文档写得很坦率：「multithreading is by splitting search into as many task as there are segments. It is powerless at making search faster if your index consists in one large segment.」并补一句「multithreading a single query on several threads will not improve your throughput. It can actually hurt it. It will however, decrease the average response time.」

**剪枝通过 `Weight::for_each_pruning` 走专用路径。** 默认实现造 scorer 后交给 `for_each_pruning_scorer`，但注释点明真正的价值：「it makes it possible for scorers to implement important optimization (e.g. BlockWAND for union).」`BooleanWeight` 里 `scorer_union` 会检查「是不是全 `TermScorer` 且都 `ReadFreq`」，是的话返回 `SpecializedScorer::TermUnion`，进而交给 `block_wand`（它先按 `doc()` 排序、再 `find_pivot_doc` 找枢轴、低于阈值的整块跳过）。

**`scorer_danger` 是给交叉初始化用的危险接口。** `Weight::scorer_danger(reader, target, boost)` 的文档打头就是「!!!Dragons ahead!!!」，语义是「用 `seek_danger` 的弱一致语义，先把起点挪到 `target` 附近再找第一个命中」；注释解释动机：「Some scorer types require substantial CPU work to locate their first matching document. During intersection initialization, this hook lets them start near the current candidate instead.」默认实现是「取普通 scorer，比较当前 doc 与 target 后决定 `Found` / `SeekLowerBound` / `seek_danger`」。

**`Requires scoring` 的判定影响收集器构造。** `Collector::requires_scoring` 为 false 时 `EnableScoring::disabled_from_searcher`，于是 `TopDocs` 之外的 `Count`、`DocSetCollector` 根本不进 BM25 路径。

## 关键取舍

**源码事实：** `src/query/query.rs` 里「a `Weight` is this recipe tied to a specific `Searcher`」的三层定义与 `EnableScoring` 的四个构造器；`src/query/query_parser/query_parser.rs` 里 `all_negative` / `make_non_negative` 用 `Occur::Should` + `LogicalLiteral::All` 修补全负查询、`trim_ast` 让空子句退化成 `EmptyQuery`、`try_tuple!` 宏；`src/query/query_parser/logical_ast.rs` 的 `LogicalAst::Boost` 在 `(boost - 1.0).abs() < EPSILON` 时不建节点；`src/query/weight.rs` 的 `scorer_danger` 带「!!!Dragons ahead!!!」警告；`src/core/searcher.rs` 关于「单大段时多线程无用」「提高并发反而伤吞吐」的注释；`src/core/executor.rs` 的「panics propagate」与 `Vec<Option<R>>` 回填。

**架构推论：** 「Query / Weight / Scorer 三层」是为了让「全局统计」与「段内游标」各归其位：Query 无状态可缓存，Weight 绑一次搜索携带 idf，Scorer 只在段内单向推进。

**架构推论：** 宽容解析把「查询写错」的惩罚从「整次请求失败」降到「该子句匹配空」，对开放给用户的搜索框几乎必需；代价是调用方必须真的去读那个 `Vec<QueryParserError>`。

**架构推论：** 按段扇出的并行度上限就是段数，所以「段不要太大也不要太少」在这里有了第二个理由（第一个是合并策略）——搜索并行度直接受段数约束。

**架构推论：** `for_each_pruning` 与 `scorer_danger` 都是「给优化留的逃生口」：默认实现保证正确性，特化实现换性能，接口存在本身就是一种设计声明。

**而有一处主核明显更强：执行计划的可观测性。** 主核 `engine/db/` 有 `EXPLAIN` 与 `EXPLAIN ANALYZE`，能回答「走了哪个索引、每步多少行、耗时多少、为什么没用某个索引」；tantivy 只有单文档的 `Query::explain`（解释某个文档为什么得这个分），没有「这次查询一共扫了多少个块、跳过了多少、Block-WAND 剪掉多少」的运行时统计——`SearcherGeneration` 只标识「这份快照包含哪些段及其 delete opstamp」，不提供任何执行计数。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/query/query_parser/query_parser.rs` | `QueryParser` | 语法面、字段级 boost/fuzzy、宽容模式 |
| `src/query/query_parser/query_parser.rs` | `parse_query` | 字符串 → UserInputAst → LogicalAst → Query |
| `src/query/query_parser/query_parser.rs` | `build_query_from_user_input_ast` | 复用外部 AST 再按本索引解释 |
| `src/query/query_parser/query_parser.rs` | `set_conjunction_by_default` | 默认 OR 改默认 AND |
| `src/query/query_parser/logical_ast.rs` | `LogicalAst` | Clause / Leaf / Boost 三节点 |
| `src/query/query_parser/logical_ast.rs` | `LogicalLiteral` | 七种叶子（词/短语/范围/集合/All/正则/存在） |
| `src/query/query_parser/logical_ast.rs` | `simplify` | 同 Occur 子句提平 + boost≈1 消解 |
| `src/query/query.rs` | `Query` | 可跨段复用的「配方」 |
| `src/query/query.rs` | `EnableScoring` | 要不要算分的显式开关（四个构造器） |
| `src/query/query.rs` | `weight` | 绑定一次搜索的入口 |
| `src/query/weight.rs` | `Weight` | 绑搜索的配方，按段出 scorer |
| `src/query/weight.rs` | `for_each_pruning` | 带阈值的遍历（Block-WAND 的钩子） |
| `src/query/weight.rs` | `scorer_danger` | 交叉初始化用的弱一致 seek |
| `src/core/searcher.rs` | `Searcher` | 段快照 + 搜索入口 |
| `src/core/searcher.rs` | `SearcherGeneration` | 快照身份（段集合 + delete opstamp） |
| `src/core/searcher.rs` | `search_with_executor` | 按段扇出 collect_segment 再 merge |
| `src/core/searcher.rs` | `doc_freq` | 跨段累加词文档频率 |
| `src/core/executor.rs` | `Executor` | 单线程 / rayon 线程池两种执行器 |
| `src/core/executor.rs` | `multi_thread` | 建带命名前缀的 rayon 池 |
| `src/core/executor.rs` | `single_thread` | 调用方线程内顺序执行 |
| `src/core/executor.rs` | `spawn_blocking` | 把 CPU 任务丢进池并返回 future |

## 参考

- [tantivy 源码：src/query/query_parser/query_parser.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/query_parser/query_parser.rs)
- [tantivy 源码：src/query/weight.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/query/weight.rs)
- [tantivy 源码：src/core/searcher.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/core/searcher.rs)
- [tantivy 的 query-grammar crate](https://github.com/quickwit-oss/tantivy/tree/main/query-grammar)
- [Block-Max WAND 论文（Ding 与 Suel）](https://dl.acm.org/doi/10.1145/1835449.1835522)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

tantivy 的 Query/Weight/Scorer 链与主核 `engine/db/` 的「解析 → 计划 → 执行器」是同一条三段式，但一个把计划藏在 trait 对象里、一个把计划做成可打印的树。

**其一，`Query` vs 解析后的语法树。** 主核的分析产物是结构化的 Query 树，可被 rewrite 与打印；tantivy 的 `Box<dyn Query>` 是行为对象，`Debug` 输出有限，改写要靠 `BooleanQuery` 组合。

**其二，`Weight` vs Plan node。** `Weight` 绑一次搜索并携带 idf，类似主核计划节点携带选择率估计；差别是 `Weight` 不暴露代价，无法在构造期比较两个计划。

**其三，按段扇出 vs 并行扫描。** `Executor::map` 按段切任务，粒度由数据决定；主核并行执行器按块/分区切，粒度可配。

**其四，`for_each_pruning` vs 提前终止（LIMIT 下推）。** 两者都是「拿到足够好就停」，但 tantivy 的阈值是收集器给的分数下界，主核的 `LIMIT` 下推是按行数。

**其五，`SearcherGeneration` vs 快照 id。** 两者都标识「这次搜索看见的是哪一版数据」；tantivy 的粒度是「段集合 + 每段 delete opstamp」，主核是事务快照 xmin/xmax。

对 agent 工程的 5 条启示：其一，**把「全局统计」与「段内游标」分层**，才不会为一次 idf 把整个索引读一遍；其二，**宽容解析要返回错误清单**，只降级不上报等于把问题藏起来；其三，**给优化留显式逃生口**（`for_each_pruning`、`scorer_danger`），默认路径保正确、特化路径换性能；其四，**并行度要声明边界**，文档直说「单大段时多线程无用」比让用户自己踩坑厚道；其五，**执行期该有计数器**，只有单文档 `explain` 没有全局统计时，agent 无法判断「这次慢是因为段太多还是剪枝失效」。
