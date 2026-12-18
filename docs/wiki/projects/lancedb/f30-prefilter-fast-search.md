---
project: lancedb
feature: prefilter-fast-search
title: prefilter 与 fast_search：过滤与检索的先后、索引与实时的取舍
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryBase, postfilter, fast_search, prefilter, refine_factor, QueryRequest]
  - path: rust/lancedb/src/table/query.rs
    symbols: [configure_scanner, requires_local_namespace_execution, create_plan, execute_query]
  - path: rust/lancedb/src/table.rs
    symbols: [optimize, optimize_full, OptimizeAction, OptimizeOptions]
---

# prefilter 与 fast_search：过滤与检索的先后、索引与实时的取舍

## 先讲个场景

同一次向量检索，加上一个「租户等于 acme 且状态是已发布」的过滤，结果可能天差地别：如果表里九成行都属于这个租户，先过滤再检索几乎不影响近邻质量，只是多花一点过滤时间；如果只有千分之一的行满足条件，先检索再过滤就会发现最近的十几个近邻里没几个符合条件，最后凑不满 k 条，甚至一条都不返回。两种执行顺序没有绝对优劣，取决于过滤条件的选择性——这正是 `prefilter` 与 `postfilter` 这对开关要交给调用方决定的原因。另一组独立的问题是「读哪部分数据」：默认查询会同时看索引与尚未收敛进索引的新写，结果最新但慢一点；`fast_search` 只看已索引数据，快但可能漏掉刚开始写入还没优化的那些行。前者决定过滤与检索的先后，后者决定读索引还是读全量。这一页把这两个旋钮放在一起讲，因为它们都在同一个 `QueryRequest` 上、都由 `configure_scanner` 落到同一个扫描器上，却回答两个正交的问题。

<figure class="wiki-viz" data-viz="lancedb-prefilter-fast-search-fork" data-kind="flow-chart" data-title="预过滤开启与关闭时扫描顺序的分叉"></figure>

## 一句话职责

`prefilter`（默认 true，可被 `postfilter()` 关掉）决定过滤发生在向量检索之前还是 refine 阶段，`fast_search`（默认 false）决定查询只读已索引数据还是连未收敛的新写一起读；两者都在 `configure_scanner` 里下推给 Lance 扫描器。

## 机制是什么

### 预过滤是默认，后过滤是显式选择

`QueryRequest::default()` 把 `prefilter` 设为 `true`，docstring 说明默认先过滤再向量搜索——这是大多数人理解过滤的方式。调用 `postfilter()` 会把 `prefilter` 改成 `false`（同时清掉 `prepared_subquery` 缓存）。注意 API 名字不对称：设置默认值的方法是隐式的，`postfilter()` 是唯一的显式开关，没有 `prefilter()` 方法——想要预过滤只要不调后过滤即可。这种命名让「默认安全、关闭需主动」的意图很清楚。

### 后过滤发生在 refine 阶段

docstring 明确写：后过滤不是独立的一步，而是发生在 "refine stage"。`refine_factor` 控制精排前先取多少候选——默认约 1.5 倍 limit，设为 3 就是先取 `limit * 3` 个近邻。后过滤把条件施加在这批放大后的候选上，因此提高 `refine_factor` 能补回一些因过滤而丢失的结果。这解释了为什么后过滤与 `refine_factor` 是一组：前者把过滤挪到候选集上，后者决定候选集多大。若候选集本身就小，过滤一筛就所剩无几。

### 高选择性是后过滤的陷阱

docstring 的警告要逐字读懂：后过滤 "can cause the query to return fewer than `limit` results (or even no results) if none of the nearest results match the filter"。当过滤条件很挑（选择性高），最近的近邻大概率都不满足条件，候选集被清空，返回数远小于 limit。此时预过滤虽然慢，却是唯一能保证返回 k 条的路：它先按过滤缩小数据集，再在缩小后的集合里找近邻。反过来，当过滤条件很宽松（选择性低），预过滤要先扫全表算过滤、几乎没缩小数据集，白付延迟；后过滤直接对 top-k 做一次廉价判定，反而更划算。

### fast_search 读的是「已索引那部分」

`fast_search` 的 docstring 说它 "execute the query only on the indexed data"，是"weak-consistent fast path"。LanceDB 的新写先进实时层，要等 `optimize` 把新数据合并进索引才能被快路径看到。`fast_search` 关掉的是对未索引部分的搜索，因此代价是弱一致性：刚写进去还没 optimize 的行不会被返回。要不要用它取决于场景——推荐系统可以容忍几分钟的数据延迟换低延迟，订单查询就不行。docstring 直接提示用 `optimize` 把新数据合并进索引使快路径可用。

### 两个旋钮正交

`prefilter` 管过滤顺序，`fast_search` 管读哪部分数据，一个作用于"怎么比"，一个作用于"比什么"。它们可以任意组合：既可以先过滤再只搜索引，也可以只搜索引再后过滤。理解这种正交性很重要——把它们混为一谈会导致调参时互相干扰而找不到原因。在 `QueryRequest` 里它们是两个独立的 `bool` 字段，默认值分别是 `true` 与 `false`。

### 下推执行时的额外约束

`requires_local_namespace_execution` 里有一条特殊规则：普通查询若同时开启 `fast_search` 与全文检索，就必须留在本地执行，不能下推到 namespace 服务端。这说明 `fast_search` 与全文索引的组合有本地专有语义，服务端请求无法表达。其他本地专有语义（如 `approx_mode`、`search_effort`、`query_parallelism`）也会强制本地执行。理解这条边界能避免"以为下推了其实没下推"的误判。

<figure class="wiki-viz" data-viz="lancedb-prefilter-fast-search-trace" data-kind="trace-path" data-title="一次高选择性查询在两种顺序下的实际轨迹"></figure>

## 数据结构长什么样

### QueryRequest 里的两个布尔位

`prefilter: bool` 默认 `true`，`fast_search: bool` 默认 `false`，两者都在 `QueryRequest` 结构体里紧邻 `select` 与 `with_row_id` 声明。它们是普通布尔字段，没有 `Option` 包装——不像 `limit`/`offset` 需要区分"未设"与"设为零"，这两个开关的默认值就是完整语义：不想后过滤就不调 `postfilter`，不想要快路径就不调 `fast_search`。`postfilter()` 的实现还顺手把 `prepared_subquery` 清成 `None`，因为过滤时机变了，混合检索两路共享的资格计划缓存随之失效。

### refine_factor 的放大倍数

`refine_factor` 是 `VectorQueryRequest` 上的 `Option<u32>`，默认 `None`（Lance 内核用约 1.5 倍 limit 的自动策略）。宿主在 `refine_factor(factor)` 里把它写成 `Some(factor)`，随后 `configure_scanner` 用 `scanner.refine(refine_factor)` 下推。它不直接决定返回多少行，而是决定 ANN 阶段保留多少候选供后续精排与后过滤。与后过滤搭配时，它实质上是"候选池大小"旋钮：过滤掉的候选越多，放大倍数越要往上调，才能凑够 limit 条结果。

### 与 namespace 请求的字段对应

`convert` 路径里能看到 `prefilter: Some(vq.base.prefilter)`、`fast_search: Some(vq.base.fast_search)`、`refine_factor: vq.refine_factor.map(|r| r as i32)`。三个字段都能翻译成服务端查询参数，下推时语义不变。`u32` 到 `i32` 的窄化在这里是可接受的——实际放大倍数远小于 `i32::MAX`。但上一节提到 `fast_search + full_text_search` 是例外，必须本地执行。这组对应关系说明两个旋钮是查询协议的一等公民，不只是本地执行细节。

### 扫描器上的三个落点

`configure_scanner` 里三行相邻的代码分别处理它们：`scanner.prefilter(query.base.prefilter)` 把过滤时机交给扫描器；`if query.base.fast_search { scanner.fast_search(); }` 打开只查索引路径；`if let Some(refine_factor) = query.refine_factor { scanner.refine(refine_factor); }` 设置候选放大。Lance 内核的实现不在本仓内（git 依赖），这里只到"构建器写请求、计划器下推到扫描器"这个交接处为止——本页不编造扫描器内部如何调度过滤与 ANN 的具体算法。

### 规范化的两处防线

`prefilter` 与 `fast_search` 本身无需规范化，但同为请求字段的过滤会经过两处处理：`add_filter` 里的 `canonicalize_sql_predicate` 与 `create_plan` 里 `canonicalized()` 的兜底。这条管线与两个旋钮的交互点在于——过滤形态（SQL / DataFusion / Substrait）决定 `configure_scanner` 里走 `scanner.filter` / `filter_expr` / `filter_substrait` 哪条路，而 `scanner.prefilter` 决定这条路在 ANN 之前还是之后发生。换句话说，"过滤内容"与"过滤时机"是两个独立维度。

### 下推判定的分支

`requires_local_namespace_execution` 判断一组条件，命中任一就返回 `true` 强制本地执行。与本节相关的是 `fast_search && full_text_search.is_some()` 这一条：它和后过滤无关，纯粹是快路径 + 全文组合没有服务端表示。另有 `approx_mode`、`search_effort`、`query_parallelism` 三个向量专有项。这些条件共同界定了"两个旋钮可以下推的边界"：普通过滤与向量搜索可以下推，快路径加全文不行。

<figure class="wiki-viz" data-viz="lancedb-prefilter-fast-search-curve" data-kind="curve-plot" data-title="过滤选择性上升时两种顺序的耗时交叉"></figure>

## 怎么实现的

### 构建器只写两个布尔位

`fast_search()` 的实现只有一行：`self.mut_query().fast_search = true`，然后返回 `self`。`postfilter()` 写两行：先 `self.mut_query().prepared_subquery = None`，再 `self.mut_query().prefilter = false`。两个方法都不做校验、不读表、不发请求，完全符合"构建器只攒请求"的分层。想恢复默认只能重新造 `Query`——没有 `prefilter(true)` 这样的反向方法，这再次强调后过滤是"一次性切换"而非可来回扭的开关。

### execute 的路由判定

`execute` 进入 `execute_query` 后先判 `can_execute_namespace_query`。它先调 `allows_namespace_query`，里面调用 `requires_local_namespace_execution`；若命中本地专有语义（包括 fast_search + FTS），或表带 RTE 写规格，就不下推，走 `execute_generic_query`。普通查询在支持下推的服务端可以把 `prefilter`、`fast_search`、`refine_factor` 一起翻译过去。路由判定在计划之前，因此两个旋钮的"能不能下推"先被决定，然后才进入本地或服务端的计划路径。

### create_plan 的规范化与交接

本地路径里 `create_plan` 先 `canonicalized()`，再依次 `validate_scan_in_order`、`check_filter`、`validate_search_effort`、`validate_query_parallelism`，然后拿数据集句柄、判 RTE 路由，最后给普通查询套上 `VectorQueryRequest::from_plain_query`。这一步把普通扫描与向量搜索统一成同一种请求形状，后续 `configure_scanner` 不必为两种查询写两套过滤逻辑。两个旋钮在这个包装过程中被原样保留——`from_plain_query` 只是换壳，不改语义。

### configure_scanner 的三行下推

扫描器配置函数把请求字段逐一映射到 Scanner API：`scanner.ordered_results(...)`、`scanner.limit(...)`、`scanner.prefilter(query.base.prefilter)`、`scanner.fast_search()`、`scanner.filter(...)`、`scanner.refine(...)`。顺序上有讲究——`prefilter` 在过滤谓词之前设置，因为扫描器要先知道过滤时机，再接收过滤内容；`fast_search` 在过滤之前设置，让扫描器在构建计划时就知道只查索引。本仓不包含 Lance 内核的实现，这里到方法调用为止；过滤在 ANN 之前还是之后真正执行，由内核按这个标志决定。

### 与 refine 的协同

后过滤把条件施加在 ANN 返回的候选上，而候选数量由 `refine_factor` 决定。`scanner.refine(refine_factor)` 把这个倍数下推；docstring 说默认 1.5 倍 limit，设为 3 就取 30 个候选（limit=10 时）。若后过滤把 30 个候选筛到只剩 8 个，仍凑不满 10 条——这是调用方需要自己放大倍数的场景。预过滤不需要这种补偿，因为它先缩小了被搜索的数据集，ANN 仍从符合条件的数据里取 k 个。

### 与全文检索的组合

`fast_search + full_text_search` 触发本地执行，原因是服务端查询协议无法表达这个组合。本地路径上两个标志仍然独立下推：`scanner.fast_search()` 打开只索引路径，`scanner.full_text_search(fts)` 设置全文条件。在混合检索里，`prefilter` 对向量腿与全文腿分别生效——`create_plan` 里能看到 `base.prefilter != fts.prefilter` 的异构判定，说明两腿的过滤时机可以不同。这是两旋钮与另一过滤维度交叉时的复杂度来源。

## 一次操作里数据怎么变

### 起点：默认请求

新 `Query` 里 `prefilter = true`、`fast_search = false`、`refine_factor = None`。默认语义是"先过滤再检索、读索引加未收敛的新写、候选由内核自动放大"。此时若带 `only_if("tenant='acme'")`，过滤会在 ANN 之前生效，查询能看到刚写进去还没 optimize 的行。

### 打开后过滤

调 `postfilter()` 后 `prefilter` 变 `false`、`prepared_subquery` 被清空。请求本身没有别的改变——过滤条件还在 `filter` 槽里，只是执行时机会变。计划器随后把 `scanner.prefilter(false)` 下推，并因 `prepared_subquery` 已清空而重新计算任何依赖的计划。字段变化只有两处，但行为从"先筛数据再找近邻"翻转为"先找近邻再筛候选"。

### 调整候选池

若担心后过滤凑不满 k 条，调 `refine_factor(4)`。请求里 `VectorQueryRequest.refine_factor` 从 `None` 变成 `Some(4)`，`configure_scanner` 随后调用 `scanner.refine(4)`。ANN 阶段保留 `limit * 4` 个候选，后过滤在更大的池子上筛，命中数上升。代价是评分与精排的计算量放大四倍——这是用延迟换召回的直接交易。

### 打开快路径

调 `fast_search()` 后 `fast_search` 变 `true`，`configure_scanner` 调用 `scanner.fast_search()`。查询只读已索引数据，跳过实时层里未收敛的新写。如果此刻刚写完一批数据还没 optimize，这批数据不会出现在结果里。要让它可见，得先对表调用 `optimize` 把新数据合并进索引——状态变化发生在表上，不在查询上。

### 路由分叉

`execute` 若发现请求是 `fast_search + full_text_search`，`requires_local_namespace_execution` 命中，查询留在本地 DataFusion 执行；否则可能下推到 namespace 服务端，由服务端按同样的字段执行过滤与快路径选择。无论哪条路，两个旋钮的字段值都不变——变的是执行地点。

### 最终结果形态

后过滤且候选不足时，结果批次里行数少于 limit——这是 docstring 明说的合法结果，不是错误。预过滤则通常能凑满 limit（前提是过滤后还有足够数据）。调用方若假定"查询返回的行数恒等于 limit"，在后过滤场景下会踩空；正确做法是按实际返回行数处理，并在需要时用 `refine_factor` 提升命中率。

## 关键取舍

### 预过滤的延迟 vs 后过滤的召回

预过滤先缩小数据集，能保证 k 条、召回稳定，但要为过滤本身付延迟，选择性低时几乎白付。后过滤只对候选判定，延迟低，却可能凑不满 k。分界点是选择性：低选择性用后过滤省延迟，高选择性用预过滤保召回。因为没有运行时自适应，这个选择被显式交给调用方——这是 LanceDB"显式旋钮"哲学的典型体现。

### 候选放大换召回

`refine_factor` 用线性增加的 ANN 与精排成本，换后过滤后的命中数。它不改善过滤本身的准确性，只是把池子扩大让更多符合条件的行有机会进入候选。对高选择性过滤，放大倍数可能要很大才够——此时不如直接换预过滤。把两个旋钮放在一起看，才能找到延迟与召回的平衡点。

### 快路径的弱一致性

`fast_search` 用"看不到未索引数据"换低延迟与稳定查询路径。这个取舍在数据频繁写入的场景要谨慎：刚写进去的行要等 optimize 才可见。它适合读多写少、能容忍数据延迟的分析型负载；对写后即读的正确性要求高的场景应保留默认。与预过滤一样，这里也没有自动策略——一致性等级由调用方显式选择。

### 下推与本地的边界

大多数组合能下推到服务端省网络往返，但 `fast_search + full_text_search` 等组合因协议无法表达只能本地执行。这个边界是保守的：宁可留在本地慢一点，也不静默丢掉一个旋钮的语义。调用方在调优延迟时，要确认请求是否真的下推了——不能只假设设置了字段就生效。

## 边界与常见误解

- **没有 `prefilter()` 方法**：默认就是预过滤，只有 `postfilter()` 这个显式关闭开关；想恢复默认要重建 `Query`。
- **后过滤可能返回少于 limit 行**：docstring 明说可能 "even no results"，这不是错误，调用方要按实际行数处理。
- **后过滤发生在 refine 阶段**：`refine_factor` 决定候选池大小，放大倍数能补回丢失结果，代价是评分计算量线性增加。
- **`fast_search` 看不到未索引的新写**：它是弱一致快路径，写后要让数据可见得先 `optimize` 合并进索引。
- **两个旋钮正交**：`prefilter` 管过滤与检索的先后，`fast_search` 管读索引还是读全量，不要混为一个"快慢"开关。
- **`postfilter()` 会清掉 prepared_subquery**：过滤时机变了，混合检索两路共享的资格计划缓存随之失效。
- **`fast_search + 全文`不下推**：`requires_local_namespace_execution` 命中这条，查询留在本地执行。
- **混合检索两腿的 prefilter 可以不同**：`create_plan` 会检查 `base.prefilter != fts.prefilter` 的异构情况。
- **`refine_factor` 默认不是固定倍数**：`None` 时由 Lance 内核按约 1.5 倍 limit 的自动策略处理。
- **只到交接处为止**：Lance 内核是 git 依赖不在本仓，本页只讲请求字段与扫描器调用，不编造内核内部算法。
- **过滤时机由请求字段显式决定**：`QueryRequest` 默认 `prefilter=true`、`fast_search=false`，两者都是普通布尔位，不做运行时自适应；调用方要按数据分布自己选顺序与候选放大倍数，并在混合检索里分别检查向量腿与全文腿的设置。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query.rs` | `QueryBase` / `postfilter` / `fast_search` | 两个旋钮的构建器入口与默认语义 |
| `rust/lancedb/src/query.rs` | `QueryRequest` / `prefilter` / `refine_factor` | 请求里的布尔位与候选放大倍数 |
| `rust/lancedb/src/table/query.rs` | `configure_scanner` | 把 prefilter / fast_search / refine 下推扫描器 |
| `rust/lancedb/src/table/query.rs` | `requires_local_namespace_execution` / `create_plan` / `execute_query` | 下推判定、计划规范化与执行路由 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [LanceDB 过滤与搜索文档](https://docs.lancedb.com/guides/filtering)

## 与主核 / AI 的关系

这两个旋钮对应主核 `engine/db/` 里"索引扫描 vs 顺序扫描"与"读已提交快照 vs 读最新"的两组选择：都把成本与一致性的取舍交给调用方显式决定。差别在于 LanceDB 把过滤时机与索引可见性做成查询请求上的布尔位，由扫描器在计划期下推；主核更多依赖计划器按代价自动选路。

对 AI 工程有三点要记住：其一，过滤选择性决定先后——高选择性用预过滤保召回，低选择性用后过滤省延迟，误判会导致结果凑不满 k；其二，`refine_factor` 是后过滤的补偿旋钮，用候选放大换命中数，成本线性增长；其三，`fast_search` 是弱一致快路径，写后即读场景不能开，要先 optimize。把"过滤时机、候选池大小、索引可见性"三个维度分开建模，agent 才能预测一次检索的延迟、召回与新鲜度，而不是把它们笼统当成"快慢开关"。
