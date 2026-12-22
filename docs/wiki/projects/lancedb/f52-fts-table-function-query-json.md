---
project: lancedb
feature: fts-table-function-query-json
title: 全文检索表函数与查询 JSON：SQL 如何成为一个 FTS 扫描请求
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/datafusion/udtf/fts.rs
    symbols: [FtsTableFunction]
  - path: rust/lancedb/src/table/datafusion/udtf/fts.rs
    symbols: [TableResolver, extract_string_literal, parse_fts_query, to_json, from_json, HashMapTableResolver, test_fts_table_udtf, test_fts_udtf_with_join]
  - path: rust/lancedb/src/table/datafusion.rs
    symbols: [BaseTableAdapter, with_fts_query, scan]
  - path: rust/lancedb/src/table/query.rs
    symbols: [configure_scanner, create_plan, filter_to_sql]
---

# 全文检索表函数与查询 JSON：SQL 如何成为一个 FTS 扫描请求

## 先讲个场景

查询报表的人想把关键词筛选放在已经写好的 SQL 中间：先得到正文匹配的记录，再过滤数值条件，或者用原始记录编号连接栏目表。若检索只能走独立接口，就需要另导出一份结果再合并；若只在普通读取结果上补事后过滤，又无法表达“先使用全文检索条件到达扫描器”的意图。用户定义表函数把这两件事分开：查询的形态放在调用参数，结果的投影和关联交给外层 SQL。维护业务报表的人和维护查询引擎的人，各自只需要了解自己那一边的约定。

示例以一张记录动物短句的表开头，正文列与数字列并排存放。表函数接收的是表名与一段结构化查询文字，而不是每个命中的具体记录。下文先展示构建和接线，再给出空 JSON、错误类型与不对应表名分别停在哪里；最后用一个可以逐行复算的小查询展示为何过滤与连接仍然能够接在关键词之后。示例不作为内核执行顺序或得分公式的证明，只用于认清适配边界。

## 一句话职责

`FtsTableFunction` 是一项用户定义表函数。在 SQL 规划时，它读取表名与查询文字两个字符串字面量，前者用于定位表，后者由 JSON 转成 Lance 的 `FtsQuery`。它再经 `TableResolver` 取得带检索条件的 `TableProvider`，由 `BaseTableAdapter::with_fts_query` 与扫描路径承接适配。整个表函数在 DataFusion 看来是一张可扫取的来源表，具体倒排求值仍由 Lance 内核负责，外层 SQL 可以接着做过滤、分组与连接。

界面上只需要写普通的 `FROM fts(...)`，结果的列说明和过滤条件都不会成为另一套类型的 SQL 方言。适配对象返回的是提供者，不是已经物化的整张中间结果；前者说明有哪些列以及如何扫描，后者是执行后才得到的数据。这个区别决定了外层仍然可以自行做选择、改变输出布局与决定怎样使用中间行。

## 机制是什么

这是一个类型转换接口，不是完整的 SQL 搜索语言。函数只认两个位置参数：表名和 JSON 字符串；查询中的 `match`、`must` 等是 JSON 对象结构，不是 SQL 表达式。没有列名位置参数，列选择放在 JSON 里。比如 `MatchQuery::new("catch fish").with_column(Some("text")).with_operator(Operator::And)` 经 `to_json` 输出的字符串要嵌在 SQL 单引号内，用 SQL 的 FROM 调用语义。表对象由来者解析，脱离了这个惰性数据源的表名约定不是另一条协议。

<figure class="wiki-viz" data-viz="lancedb-ftsudtf-sequence" data-kind="sequence-diagram" data-title="从两个 SQL 字面量到带全文扫描的 TableProvider"></figure>

### 参数在调用瞬间锁定

`TableFunctionImpl::call` 返回的是 `TableProvider` 而不是一组结果行；`extract_string_literal` 只接受 `Utf8` 或 `LargeUtf8` 的 `Literal`。对常量字符串而言，JSON 在规划时能验证。Lance 派生出的查询类型决定合法键与形状，本模块不实现一套 SQL 引号或布尔优先级解析。

<figure class="wiki-viz" data-viz="lancedb-ftsudtf-flow" data-kind="flow-chart" data-title="表函数调用与后续扫描的失败分叉"></figure>

### 为什么能与 JOIN 共存

`TableResolver` 的返回类型是通用 `TableProvider`。因此同一 SQL 可以像普通表一样起别名、引用列、按一个数值键与另一张 DataFusion 表连接。例子先用 `"catch fish"` 的 AND 条件筛文本，再要求 `number > 1`；另一条 SQL 用 `JOIN metadata m ON d.id = m.id` 取对应栏目。前者只让扫描处理检索，过滤由 SQL 层完成；后者把关键词部署在 FROM 的派生输入上，再接连接。

<figure class="wiki-viz" data-viz="lancedb-ftsudtf-trace" data-kind="trace-path" data-title="SQL 输入到 Lance 扫描及外层运算的交接路线"></figure>

## 数据结构长什么样

SQL 上下文里最外层是 `Expr` 的两个参数，分别变成拥有的 `String`，第二步被反序列化成 `FtsQuery` 枚举。`parse_fts_query` 再将它包装为 `FullTextSearchQuery::new_query(query)`。这一路径未由函数参数给出额外列列表，也没有把一段文本直接塞进旧式查询字段。`Some(fts_query)` 传给 `TableResolver::resolve_table`，可选参数类型明确保留了不带全文条件的普通解析能力。

<figure class="wiki-viz" data-viz="lancedb-ftsudtf-struct" data-kind="struct-layout" data-title="TableResolver 的绑定对象与新增读字段"></figure>

仓库测试使用 `HashMapTableResolver`，把名称到 `TableProvider` 的映射单独存放。查不到名字会给出 Plan 错误；若名字存在但没有查询，直接返回原对象；若带查询，则尝试向下转型成 `BaseTableAdapter`，失败时是 Internal 错误，有查询时返回由 `with_fts_query` 构造的新对象。这不是 `FtsTableFunction` 自己规定的强制转换规则，而是测试解析器的选择。实际接入哪个 resolver 必须看注册点。

适配器以 `Arc<dyn BaseTable>` 持有表，内部有读用的 `schema`、写入的 `write_schema`、`fts_query` 与 `blob_schema`。`with_fts_query` 先用新增的 `score_field` 构造读 schema：名为 `_score`、`DataType::Float32`、可空；再把新字段放到已有字段末尾。写入 schema 保持原样。它复制的是当前适配器的字段布局，并不改写底层 Lance 表结构。带最后一个字段的这份读布局才是查询返回项目的候选集合：其中原字段既有文本也有数字，分数并不挤掉任何原字段。写入布局与读取布局分开保存，因此一次阅读不会让后续插入多出一个伪列。读模式下 `TableProvider::schema()` 才返回这个读 schema；写模式另有分支，这与下文 SQL 投影相关。

读 schema 里的字段顺序与结果中可引用的名字很关键。表函数先生成一个其外层能够命名的源表，SQL 才可以写 `d.id` 或 `m.extra_info`；若在提供者阶段只给查询文本而不提供能识别的列，关联就无从谈起。又因为分数是带类型的字段，顺带进入读说明之后才可能被词项、别名或排序语句引用。它与记录本身的业务字段并列存在，不会被写回原表。

两条字段路径的生命周期不同。静态输入的字面量在调用阶段被复制成拥有字符串的对象；查询对象从 JSON 生成后进入适配器，适配器又在扫描时把它克隆进要求所有数据拥有自己请求参数的扫描请求。写 schema 的来源是原表，读 schema 除了原表的描述信息外还包含可选择暴露的系统字段和本次关心的分数。它描述的是列名、类型与可空性，不携带任何行的分数值。若有多个字段或数组字段，它们本来就可能在原表读协议里呈现为描述符，不能只凭这两个简单测试认为每个嵌套列都直接返回业务字节。

## 怎么实现的

### 一、注册是入口，也是隔离点

`FtsTableFunction::new` 接收 `Arc<dyn TableResolver>`；`call` 本身没有打开数据库、找数据集、建索引。`SessionContext::register_udtf("fts", Arc::new(fts_udtf))` 是测试中的注册方式。每个测试先创建表和索引，再把表包装成适配器注册进自己的映射。由此可见，全局 SQL 能写 `fts(...)` 的前提是上下文注册了该函数、并且解析器认得这个名字；本文的代码证据不等于任意 SQL 接口默认全带上这个 UDTF。

### 二、类型检查不靠尝试执行 SQL

两个参数不足或多出时是 `plan_err!`，消息明确 `fts()` 的两参数签名。对每个参数比较 `Expr::Literal` 的 `ScalarValue::Utf8(Some(s))` 或 `LargeUtf8(Some(s))`，并克隆内部字符串；空值、列引用、函数调用、算术表达式都不匹配该模式，错误会带着参数名和收到的表达式。这里的字面量限制影响上层是否能写 `fts('docs', dynamic_col)` 或运行时计算的 JSON：不能把这种调用视作会自动下推到 Lance 的常规表达式。

### 三、共享的对象与 JSON 只有一个边界

`from_json(json)` 委托 `serde_json::from_str` 到 `FtsQuery`，改错时返回库的 `InvalidInput`，消息保留反序列化失败细节和 `Input was:` 后的原文。`parse_fts_query` 把这个库错误变成 `DataFusionError::Plan`，并在外层附上期望格式提示。`to_json` 反过来用 `serde_json::to_string`，序列化失败同样转成 `InvalidInput`。这使测试夹具与 SQL 调用复用 Lance 查询树的类型。成功调用 `resolve_table` 后，查询加入适配器；`TableProvider::scan` 将 `self.fts_query.clone()` 填入 `QueryRequest` 的 `full_text_search`，并设置 `disable_scoring_autoprojection`。扫描交给 DataFusion 的路径仍通过 LanceDB 的 `create_plan(&AnyQuery::Query(...))`。

### 四、扫描时究竟交给谁

源码在 `BaseTableAdapter::scan` 里将查询交给 `Arc<dyn BaseTable>` 的 `create_plan`；注释也写了 native 表可获得读取快照。适配器将 Arrow 字段名装进 `Select::Columns`：有显式投影时取对应索引的名字，无投影时取 provider schema 名字。`Select::All` 会排除系统列，所以不能直接拿来代替这个枚举。若上层传了过滤表达式，会把多个表达式组合成一个 `Expr`，再赋给 `QueryFilter::Datafusion`。SQL LIMIT 如果没有下推，适配器为避免底层默认十行会显式将 `limit` 设为 `None`；有下推则写 `Some(limit)`。这些属于原生表的 plan 路径，命名空间下推另有边界。

### 五、只在原生规划路径里看到真正的内核调用

`table/query.rs` 的 `configure_scanner` 接收向量查询结构，但普通查询也能从 base 构造调用。对 FTS，它执行 `scanner.full_text_search(fts.clone())?`；DataFusion 过滤器走另一个分支 `scanner.filter_expr(expr.clone())`。这是 LanceDB 打包的适配请求；`Scanner` 的全文查表、索引遗漏处理、候选打分与最终排序是 Lance 内核职责，不在本仓源码树展开。对命名空间查询，同文件 `filter_to_sql` 能把 `QueryFilter::Datafusion` 转成 SQL 字符串，且普通查询在命名空间路径下会设置 `bypass_vector_index: Some(true)` 并传递 `full_text_query`。因此看到 `fts()` 三个字不能推出永远不离开本进程，也不能把 UDTF 的 JSON 解析当作命名空间的服务端版本检查。`create_plan` 还在交给扫描器之前处理查询规范化和路由：它可以把普通请求转换为向量查询结构，没有显式路由选项时检查表是否带写入规范以决定是否走实时读取，文本查询本身不必有查询向量，因为检索指标由另一条路径承担。

### 八、不可推断的边界与真实结构

源代码证明了字面量会被转成查询对象，而不是每一段任意 SQL 都会得到相同的执行计划。`BaseTableAdapter::scan` 在显式指定投影时会按索引取读字段名；`SELECT *` 则由 DataFusion 展开整张 provider schema。`test_fts_table_udtf` 利用这一行为取到附带的分数列；另一个不要混同的入口是通过输出表达式主动请求它。查询文本的选择与扫描下的列选择是两个独立层次：前者说“哪些行符合词项”，后者说“命中的行输出什么”。把一个结果文本列加进投影不会把它变成另一路搜索条件；把分数剔除也不会让内核因此不比较候选。

如果一个搜索层的适配对象没有真正被绑定到全文查询，它仍可能退化成普通扫描；实际是否绑定取决于解析器和执行路径。分派一个名字时先确认查到了表和预期类型，再确认它绑对了表和查询，最后检查取到的列。对空表或测试未固定条数的情况，不要做过强断言。测试本身还混合了强断言、输出打印与执行成功的断言，阅读结果时要区分观察到了什么、验证了什么。边界之外，反向虚构 SQL 行为同样不属于本仓。保持这种严格对应，才能让后续改写在索引变化时不会成为未说明的语义变更。

### 六、列未建索引不等于 JSON 错误

从本仓源码可以确认的是解析、类型校验与组装查询请求三条防线，不是“某列必须有索引”的预检查清单。索引的 `create_index(&["text"], Index::FTS(Default::default()))` 出现在测试前缀里；JSON 的 `column` 校验不在 `extract_string_literal` 中。若要说明没索引时是扫描、报错或由索引配置决定，需要内核扫描器的策略依据；本仓这些测试不构成这样的全景证据。见 [LanceDB 仓库](https://github.com/lancedb/lancedb) 的已引用实现与 `table/query.rs` 中请求下发代码。

### 七、如何读出测试的检查范围

`test_fts_table_udtf` 的初始表有五行文本和五个数字，索引只建在 `text`。对 AND 关键词 `"catch fish"` 并同时过滤 `number > 1`，断言三条结果、三个 `_score`/正文/数字列；数据可按注释逐行核对为编号 2、3、5。该测试还打印了 `EXPLAIN`、`EXPLAIN ANALYZE`，尝试 GROUP BY 并单独尝试 JOIN。后两者的结果只记录成功或失败、批次与 schema 的形状，没有像前面三条那样固定答案；因此不能说所有优化器形态均已有强断言。

## 一次操作里数据怎么变


假设 `docs` 的十行测试文本已经灌入、并已建 `text` 的 FTS 索引。第一步，Lance 查询对象由结构构造，序列化成一个 JSON 字符串；它接着被第三个 SQL 单引号包裹，形成 `SELECT * FROM fts('docs', '<JSON>') WHERE number > 1`。规划阶段提取出表名，再拆单引号；查询与表从字符串还原为带类型的对象。第二步，测试 resolver 返回一个新的 `BaseTableAdapter`，它在旧 schema 后加一个类型为可空 Float32 的 `_score`，查询是该对象的 `Some(...)`。此时还没有发生行级计算，表内的数据文件、索引和表头都未因构造适配器而重写，不同对象共享的只是对原表及索引的读取引用。

第三步，`scan` 把这个状态映射到 `QueryRequest`：有投影时按适配器字段顺序取所选列的字段名，无投影时按完整读字段顺序取名字。`Datafusion` 表达式与可下推的 limit 分别进入公开枚举，FTS 字段保留查询树。LanceDB 的规划代码再把它们设置到扫描器等内核入口。内核返回批次以后，由 DataFusion 执行其余 SQL。若 `SELECT *`，测试观察到文本、数字与分数三列；若 `SELECT id, text`，断言两列，不因内部有分数字段就自动投影出来。这个列数变化是外层请求对输出的裁剪，行集合仍由前一步的词项条件与内核匹配决定。

第四步是外层运算。`WHERE number > 1` 的测试取到三条；投影测试保留所选列、同时仍是三行。表连接的元数据表只有 `id` 为 1、3、5 的 `first`、`third`、`fifth`；关键词 `puppy` 的三条原始候选再连接后也恰好三条，说明这个测试里检索与 JOIN 都能走通。`COUNT(id)` 对 `puppy` 的计数是 3，聚合结果只有一行。

如果 JSON 不能反序列化，在构造查询对象前就返回错误，没有进入第四步；如果函数名没注册、表名没找到或查到了不可转型的数据提供者，也在各自检查点停住。若是罕见的内部 Scan 错误，不会得到部分成功的结果承诺。只读表函数不改行，变化的是参数形态、查询绑定、结果 schema 与批次。

## 关键取舍

**把类型放在 JSON，把关系交给 SQL。** JSON 可表达树与权重，SQL 擅长大规模投影、分组和关联；用单一规范避免在两边各写一套查询语言。限制是两参数必须字面量，SQL 里无法任意对 JSON 字符串做运行期拼接。

**采用通用 TableProvider 并显式管理分数列。** 外层无需知道倒排索引的存储格式，也能通过 `_score` 把分数当普通字段。读 schema 与写 schema 分开，避免为一次阅读给写路径多加一列。读投影中是否带 `_score` 是另一个问题，不能从“已加进读 schema”差一步推成结果总带它。

**不把依赖内核的承诺写进外层。** 本仓提供适配器，内核改变索引扫描计划或分数公式时不会因 SQL 形状而变成另一条查询规范；因此不靠截图或测试名推断内核能力。

## 边界与常见误解

- **两个参数是表名与查询 JSON，不是列名与查询 JSON。** `call` 用 `extract_string_literal` 拆前两项，列放在 Lance 查询对象，如 `Match` 的 `column`。
- **JSON 的接口共用不作反向同构证明。** `fts()` 最终使用 Lance 的 `FullTextSearchQuery`；不意味着所有 Python 入口、远端接口、命名空间 API 对同一输入给出同样错误。
- **“没建索引仍可能不会报错”是有意留白。** 当前源码证据未覆盖所有列与索引的失败策略，需内核才有确定结论。
- **测试中的静态 resolver 不是通用输入校验。** 它只处理已知 `TableProvider` 和 `BaseTableAdapter`，不能把其向下转型错误外推成所有 SQL 端的固定类型错误。
- **分数存在与分数输出是两回事。** `with_fts_query` 加读 schema，`scan` 对显式投影或 writer 关闭自动投影，测试验证 SELECT 没带 `_score` 时该列不输出。
- **表函数不是另一个打分内核。** 对象接口和 SQL 表函数在入口交换查询，具体匹配、跨片段扫描、评分的计算责任仍在内核。源码中可确定的是参数结构、适配器字段与发出请求，调用顺序不能外推成内核内部的物理算子名称或固定复杂度。
- **SQL 成功并不意味着该表的数据修改。** 检索请求读取索引和字段来生成结果；临时适配器与结果批次不是事务中的新数据。是否读取一个指定版本或实时写入层，由表句柄与当时的规划规则共同决定。
- **默认注册与 SQL 方言不属于函数签名。** 测试通过 `register_udtf` 注册函数，并自己提供名称映射。不同 SQL 外壳是否采用同一命名、如何引用含标点的表名、是否拒绝未知字段，都需要结合接入点及对应版本的规则确认，这一层不宣称覆盖全部方言。

## 源码落点

- [FTS UDTF](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion/udtf/fts.rs)：`FtsTableFunction`、`extract_string_literal`、`parse_fts_query`、`to_json`、`from_json`、`HashMapTableResolver`。
- [适配器](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion.rs)：`BaseTableAdapter`、`with_fts_query`、`scan`、`MetadataEraserExec`。
- [扫描器配置](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/query.rs)：`configure_scanner`、`filter_to_sql`。
- [表函数的集成测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/datafusion/udtf/fts.rs)：`test_fts_table_udtf` 中的 EXPLAIN、GROUP BY、JOIN 观测与 `HashMapTableResolver`。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：本文上列源码。
- [LanceDB 用户文档](https://lancedb.github.io/lancedb/)：SQL 与全文检索的使用说明。
- [全文查询 DSL](f51-fts-query-dsl-boolean-boost.md)：同套 JSON 与列、权重、布尔组合的约束。

## 与主核 / AI 的关系

AI 应用可以把自然语言检索条件固定成可审计的 JSON，再在 SQL 内和业务过滤连接，让 LLM 仅负责意图选择而不改变数据库事务语义。本层并不是安全边界：声明式字面量能挡住动态函数表达式，仍要根据应用输入控制表名、查询规模与权限。SQL 易写，分页也更易审视；但应与底层的全文排序、真实索引使用情况一起观察。
