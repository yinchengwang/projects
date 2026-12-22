---
project: lancedb
feature: fts-result-score-column
title: 全文检索结果与分数列：内置相关度字段、输出投影与排序
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryRequest, disable_scoring_autoprojection, ordered_results, candidate_request]
  - path: rust/lancedb/src/table/datafusion.rs
    symbols: [BaseTableAdapter, with_fts_query, scan]
  - path: rust/lancedb/src/table/datafusion/udtf/fts.rs
    symbols: [test_fts_udtf_score_with_select_star, test_fts_udtf_score_explicit_projection, test_fts_udtf_score_not_in_projection, test_fts_udtf_score_order_by]
  - path: rust/lancedb/src/query/hybrid.rs
    symbols: [normalize_scores, rank, query_schemas, empty_fts_schema, empty_vec_schema]
  - path: python/python/lancedb/rerankers/linear_combination.py
    symbols: [merge_results, _combine_score, _invert_score]
---

# 全文检索结果与分数列：内置相关度字段、输出投影与排序

## 先讲个场景

一个页面同时提供「文字相似」和「语义相似」两种结果。用户希望每行既保留原始标题，又能看到检索系统给的分数，以便理解为何某条在前。工程代码还需要先按同一行取回两个分数，再交重排。若分数复用正文列，原列总要被覆写，否则两个引擎就要各自发明一个名字。LanceDB 的读适配器把全文分数追加为 `_score`，向量距离另有 `_distance`，重排层还有 `_relevance_score`。这三个名字不是同一种值的不同别名，也不能仅凭列名猜测排序方向或取值范围。

页面使用者通常只看到前排几条记录，因此「分数出现」与「确实参与决策」很容易被混淆。SQL 查询允许你先决定输出哪一列，再决定是否按另一列排序；专用查询构建器则会把保留底层名次、进行融合、最终截取条数串在一起。本文以一个既有文本又有编号的数据表为例，比较两种查看分数的入口；再借混合模块的字段对齐与名次转换，说明为何不能直接相加减这些值。

## 一句话职责

本文说明默认全文查询返回的分数在适配层如何进入 schema、何时真的输出，以及 SQL 排序与普通查询排序的区别。分数计算仍由 Lance 的内核产生；本仓的适配器决定字段类型与投影开关，混合模块把不同方向的列向来后进行重排。对于数值范围与多命中词的具体得分公式，本文不越过源码可见的边界作推导。

## 机制是什么

全文检索不是只看布尔条件。同一个查询下，满足条件的记录可能有多条，考核「哪几条先取出、查看」需要可比较的质量量。全文列名为下划线开头的 `_score`，是给系统值预留的位置；业务属性仍可叫 `title`、`body`、`price`。`with_fts_query` 把这样的分数描述加到提供者 schema，因此它一开始是字段层索取的信息，不是执行流程结束后才随意补上的标签。

<figure class="wiki-viz" data-viz="lancedb-fts-score-layout" data-kind="struct-layout" data-title="读适配器里的原列、_score 与结果投影"></figure>

### 因果不能倒置

库中字段是否合法、某个文字列是否已建 FTS 索引，与这次有没有返回 `_score` 是两个层面的检查。SQL 测试在建好全文索引后，用 `SELECT *` 和显式 `_score` 分别获得 Float32 分数；没有请求时即使检索成功，分数也可能不在输出列里。因此看到一张表只有业务字段，是印刷前被投影去掉，不能说这次没有算分。

来源层面的分工同样重要。适配器列出分数列名、类型和可空性，检索扫描产生记录与相关值，外层 SQL 负责把可用列投影、排序与做算术。重排器则接收候选与原始信号，用新的相关度表达最终比较标准。同一个展示页可以同时看到原始全文分数和新重排值，但它们的可解释性与身份不同，不能把后者当作另一个引擎的原始得分。

<figure class="wiki-viz" data-viz="lancedb-fts-score-matrix" data-kind="matrix-grid" data-title="距离、原始全文分数和后验相关度不是同一列"></figure>

### 内核对词项的分数与额外重排

LanceDB 将 `SCORE_COL` 引入全文相关代码，把距离常量的生产交给 Lance。仓内可在 `python/python/lancedb/rerankers/linear_combination.py` 看到重排器以较大的全文分数与较小的距离分别映射到相关度，并在某些路径上清掉旧分数。若对常规结果调 `order_by([("_score", "desc")])`，表达的是当前保存下来的数值列的排序；若调用专用查询构建器，它可能默认保留更大的检索引擎相关度。这两条都必须结合请求状态，而不能套用一种方向。

问「某个词多命中一次，分数会高多少」时，这个适配层无法独立回答。要先分清数据来自哪个后端、全文分数是不是内核已经算好的结果，还是外部重排器重新打分；再分清列名指原始信号还是合成值。源码测试可以证明比较器按显式方向执行，却没有把得分算法搬进这一层。

<figure class="wiki-viz" data-viz="lancedb-fts-score-curve" data-kind="curve-plot" data-title="相对得分与列分数的方向对照"></figure>

## 数据结构长什么样

原始查询路径的 `QueryRequest` 有两个独立开关：`disable_scoring_autoprojection` 决定是否可供自动追加分数投影；`ordered_results` 表达是否要求以检索名次交付。后者默认真，但 `AnyQuery::canonicalized` 对某些独立的普通 FTS 查询会推成假；传入自定义重排、有偏移量或 `order_by` 时又保留真。承认这个条件是理解返回顺序的前提。

读适配器的 `_score` 构造为 `Field::new("_score", DataType::Float32, true)`。在 `with_fts_query` 中它经 `score_field` 加到每列读取描述的末尾；原来的文本或数字字段没有删除或改类型。没有选名的 `SELECT *` 或通配投影展开这些读字段时，分数可以与原始列同批出现；明确选列只保留输出清单中的字段。

把字段看成两层并排的说明更准确：查询对象保存这次要匹配的文字和规则，适配器 schema 保存可能被外层引用的列。分数哪怕已经进入 schema，也还要通过投影与值计算才出现在批次里。外层引用 `_score` 的算术或排序是表达式处理；只改选择列表并不会重新调用倒排内核。分数列的表达与源列的风格一致，可空描述并不保证每个查询都能得到值。

```text
查询模式             分数列名称            含义边界
vector distance       _distance             越小通常表示越近；量纲依指标
raw FTS score         _score                适配器与内核的全文相关度列
reranked relevance    _relevance_score      重排后的排序量；不与两路原始列等同
```

字段的可空性也有两层含义。分数说明在构造时被标为可空，这不代表业务列本身有空值，也不保证每个请求都会收到这个字段。它留下一个描述缺失取值的位置，而真正的输出仍由投影与计算决定。读取时若同时需要原始分数字段和运行时距离，要分别以各自列名取用，不能互换，也不要拿只认一个列名的辅助函数去组合这两个字段。重排器则可另行声明 `_relevance_score`，该列与两路原始字段的名字不同，类型和输出数量由契约验证；不要把较早读到的全文相关度和经过转换后的分数混作同一列。

因此，字段说明里要保留三件事：名称、类型与它来自哪一步。名称帮助读取该数值；类型约束哪些运算可以接收它；来源决定它的方向与缺失处理方式。一个客户端若拟自己合并，就应读取其实际返回的 Arrow schema，确认当前路径是否包含预期字段，并选择正常、只一路有结果以及空集合分支。不能仅凭一个列表中的键名而行固定索引取值，因为列会被重排器删除，也可因空结果而用最小 schema 表示结构。

## 怎么实现的

### 一、先让适配器知道分数是一个字段

`BaseTableAdapter::with_fts_query` 是 SQL 路径中可直接核对的构造处。它既不获取行数据，也不计算某一记录得分，只复制原字段集合并追加一个可空的浮点描述。然后将这个新适配器返回给 DataFusion。尽管带查询时一定构造这一字段，从“构造了”到“最终有列”之间仍有投影与输出模式的控制。

### 二、scan 的开关不总是关闭打分投影

适配器调用底层扫描前计算 `disable_scoring = self.fts_query.is_some() && (projection.is_some() || self.blob_schema == BlobSchema::Write)`。单独看这句，有投影或有查询就会关闭自动追加，但只有二者同时成立才真正打开开关。`SELECT *` 分词之后 DataFusion 可能交来完整投影，它要的正是展开过的名称；若完全不提供投影，适配器仍走按自己 schema 列字段名的分支。源码专门做了这个区分，并提到 `Select::All` 排除系统列，不可假设与读 schema 的 `_score` 等价。

### 三、显式选分数仍是 SQL 的输出表达

`test_fts_udtf_score_explicit_projection` 的查询为 `SELECT id, text, _score FROM fts('docs', '<JSON>')`，在 puppy 的三条命中文案中检查结果是三列。另一个测试 `test_fts_udtf_score_not_in_projection` 只写 `id, text`，结果是两列而不含分数。两者同样有命中，区别仅在投影。测试 `test_fts_udtf_score_with_normal_columns` 在分数与源字段并列之外还跨加编号表达式、并设别名 `id_plus_100`；它能证明 SQL 外层把分数作为可组合值处理，不说明分数是另一个索引或新的列名空间。

### 四、用户指定的 SQL 排序需显式写方向

`test_fts_udtf_score_order_by` 查询显式选择分数并写 `ORDER BY _score DESC`，断言三行、含 `_score`，再逐对读取 Float32 的值确认前一项不小于后一项。顺序可能由 DataFusion 的排序层完成；不能从这个 SQL 测例推出在未写 ORDER BY 时，默认计划永远先以 DESC 排。专用查询构建器有 `order_by` 可一步写入排序键；这一字段在 `QueryRequest` 里以 `ColumnOrdering` 列表存在，允许升序或降序，它会改变结果的约定顺序。

### 五、排序不是把两个分数哈希后比较

`src/query.rs` 的 `candidate_request` 在附加的 SDK 重排器存在时，把 `ordered_results` 设为真并清掉请求里的重排器，先让底层保留其状态再交出去。它在 `execute_with_options` 才交给 `SingleSearchRerank`。输出字段验证要求新相关度恰有一个。由此可区分：底层内核对普通全文结果给出原始字段，构建器或重排器在其上产生单独的相关度字段，而不是把 `_distance` 强套进 `_score`。

排序不是把两个分数相加，也不是忽略方向直接做哈希比较。`candidate_request` 保留查询的原始信号供 SDK 重排器使用；融合模块则负责将某个分数列转为名次或映射后相加。若从一个小型 SQL 例子里只得出“数字变大即越好”，把该结论套用到另一条目中的距离列就会反向。

### 六、融合前有显式的名次转换

`query/hybrid.rs` 的 `rank` 用 Arrow 的排名内核将某一 Float32 列换成排名数值，再写回该列位置。`ascending: None` 时实际按 `descending: !ascending.unwrap_or(true)` 取降序，但混合主流程调用 `hybrid::rank(vec_results, DIST_COL, None)` 与 `hybrid::rank(fts_results, SCORE_COL, None)` 时还要留意传入的列与参数。源码证据表明该函数支持方向参数，两路融合直接按 `normalize_scores` 处理前有按配置分支，不能把一条辅助函数的默认值直接当作所有调用点的方向。只确认调用与参数，不从辅助函数的命名推断分数公式。

主流程中名次转换只有在 `NormalizeMethod::Rank` 分支才发生，之后另有对两路调用 `normalize_scores` 的代码。这里的帮助函数会计算 `min` 与 `max`：若极差非零则减去下界并除极差，当 `invert` 为真再取一减结果；全是零时内部处理保持零值。这个计算是在有记录的一个批次上的显式数值转换，不是查询内核的无条件评分标准。仅有空批次时它会提前原样返回。调用者如比较不同类型来源，不能把该函数自带的一减操作误认为所有列天生同一量纲。

### 七、空结果也不等于 schema 消失

融合模块的 `empty_fts_schema` 给出带 `_score` 与 `ROW_ID` 的最小结构；`query_schemas` 会在一路有批次、另一路没有批次时，按已有 schema 把对应 `_distance` 与 `_score` 的字段名对齐。这里证明了字段名称、顺序与类型如何统一，并不代表填充了虚构的分数。空流没有记录要打分；如果它参与后续合并，其结构仍须能与另一路对接。调用端也应根据实际结果是否含字段来决定后续逻辑。

### 八、本仓可见与内核负责的分界

在 LanceDB 中 `_score` 的列名常量、带检索的 Scanner 取值路径、适配器投影字段及重排后验语义都可回源码定位。但分词权重、统计量、词项累积、最终 scoring 的非负值与长文档归一化是 Lance 内核职责。本页把原文的可比较性与用户规格区分：例如 SQL 测例仅逐对检查聚合后的数值不增，不提供词数增加时成倍或单调递增的保证。这也是选择用 schema 与投影矩阵而非伪造分数曲线来讲这一机制的原因。

## 一次操作里数据怎么变

先看 SQL 的一条完整变化。输入为一张至少有文本、数值两个原列且文本建过索引的表；查询对象经 JSON 变成 FTS 条件后放入新适配器。适配器的读 schema 由二维业务字段再加一个可空 Float32 的 `_score`。执行扫描时，这一读结构决定可用列名，投影过滤决定哪些列请求回到结果，原始行数据的列值没有被分数改写。在测例的 `SELECT *` 中，行有全部字段多一个分数；只选 `id` 与 `text` 的三行就不带分数；显式取出分数，则分数随每行数据一起形成新的列数组。

然后是查找语义的变化。如果页面把 SQL 的 `WHERE` 当相关度门槛，要记住 `_score` 是运行时字段，谓词需在适当的作用域使用它；普通源表在没有该列时不能用它作条件。若用内核对全部匹配排序后截取前十条，调整投影不能补回未提供的候选或替代原来的匹配。用户显式 `ORDER BY id` 时改变的是输出后顺序，不能由这一个排序判断底层检索的完整排名。

最后是融合前的两路。向量路与全文路对同一条记录可能各有一套距离与全文分数，重排器在原始信号上另生相关度，然后排序。线性组合实现里，全文集合缺失时距离也有留给它的缺项分数；反向路径则按填充值给缺少全文的行计分。两路齐全时，先按 `_rowid` 对应，再将向量距离转换成较高的相似度，并把有记录的全文分数按权重与它合并，逐行写入 `_relevance_score`。默认返回相关度时可扣掉原始列，返回全部时则保留，缺项可以按代码填成空值。这里展示的是一种后验处理，不是内核生成 `_score` 的证明。弄清这一步，就知道输出中一个原始 `_score` 并不天然表示两个引擎共享的校准概率。

## 关键取舍

- **单一分数列与可预测的投影。** 原文不被覆写，SQL 可按字段名显式取用；代价是新请求需确认读 schema、投影模式与列名，而非假定每次都自动返回。
- **保留原始信号而非先统一归一化。** 内核提供分数与距离、重排器得到控制后验定义的空间；调用者先归一化可能损失原始度量，但因此要处理方向与量纲，不能直接混加。
- **检索顺序和 SQL 输出顺序分开。** 用 `ordered_results` 的约束保留底层名次，而显式排序键允许调用者重排；给排序键时不要把原有名次视为仍不变的上层承诺。

## 边界与常见误解

- **更大不一定更好。** `_distance` 通常越小越好，`_score` 的默认相关度比较方向不同；但 SQL 测试通过显式 DESC 检验降序，不能据此称所有入口默认总有相同方向。重排后的 `_relevance_score` 是另一字段。
- **分数字段存在不代表一定输出。** `disable_scoring_autoprojection` 在显式查询路径可能生效；测试 `test_fts_udtf_score_not_in_projection` 恰好在有检索时只返回两个普通列。
- **长文档自动得到更高分的说法过度。** 来源的证据只证明字段、投影、排序与分数转换；不能从常见检索规律倒推出本内核的绝对范围、惩罚公式或任意查询的单调性。
- **直接读取的 `_score` 不是融合后的概率。** 混合检出默认通过 `RRFReranker` 重排，不能把单路原始列等同为融合后的 `_relevance_score`。
- **不要把混合主流程中的辅助函数默认值外推。** `rank` 的显式 `ascending` 参数、`normalize_scores` 的 `invert` 参数说明方向取决于调用与运算，不能仅看列名便做方向无关的算术。
- **Value 与列是两个层次。** `_score` 的 Float32 字段可以并列输出；排名归一化助手按数值排序再重写同列，而线性组合推演出新的相关度列。不能据此宣称所有重排器都保留原始列，也不能将不存在的字段当输入相加。

## 源码落点

- [查询请求与重排入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query.rs)：`QueryRequest`、`disable_scoring_autoprojection`、`ordered_results`、`candidate_request`。
- [适配器读字段与投影逻辑](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion.rs)：`BaseTableAdapter`、`with_fts_query`、`scan`。
- [SQL 分数与排序测例](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion/udtf/fts.rs)：`test_fts_udtf_score_with_select_star`、`test_fts_udtf_score_explicit_projection`、`test_fts_udtf_score_not_in_projection`、`test_fts_udtf_score_order_by`。
- [分数与空结果字段对齐](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/hybrid.rs)：`normalize_scores`、`rank`、`query_schemas`。
- [线性组合的数值转换](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/rerankers/linear_combination.py)：`merge_results` 处理两路齐全、仅一路非空及返回相关度或全部列的不同路径。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：查询适配器、查询构建器与混合重排。
- [LanceDB 官方文档](https://lancedb.github.io/lancedb/)：检索、列投影与混合排名的公开入口。
- [全文查询 DSL](f51-fts-query-dsl-boolean-boost.md)：权重如何改变查询语义但不改变匹配集合。

## 与主核 / AI 的关系

RAG 的历史消息常由向量召回和关键词召回组成。应用展示一条命中的段落时，既保留原始正文，也用有名称的分数记录来源；先抽样看融合前分数，再决定阈值是否该对每一路施加。要测试呈现的质量，不能只证明一栏列相减总为正；还需验证路由、业务过滤与重排后的来源。数据库给出了信号字段，是否经语言模型解释为「可靠」仍是应用层需要单独评估的任务。
