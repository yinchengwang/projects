---
project: lancedb
feature: queryfilter-and-compose
title: QueryFilter 三态表示与 AND 合成：多次写 conditions 为什么不会互相覆盖
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/query.rs
    symbols: [QueryFilter, and_filters, add_filter, check_filter, QueryRequest, filter_error, only_if, only_if_expr]
  - path: rust/lancedb/src/expr/sql.rs
    symbols: [canonicalize_sql_predicate, expr_to_sql_string, PredicateDialect, LanceSqlDialect]
  - path: rust/lancedb/src/table/query.rs
    symbols: [configure_scanner, filter_to_sql, uses_sql_subquery_filter, PreparedSubquery]
---

# QueryFilter 三态表示与 AND 合成：多次写 conditions 为什么不会互相覆盖

## 先讲个场景

一个检索服务常常要把多个来源的限制叠在同一次查询上：业务层传进来「租户等于某值」，权限层再补一条「状态是已发布」，调用方自己又拼了一条「分数大于阈值」。如果过滤条件用的是普通字段赋值，后写的那条会静默覆盖前两条——结果看似跑通，实则租户隔离被悄悄绕过了，这类 bug 在审计时才发现，代价极高。LanceDB 的选择是把过滤做成「可合成」的结构：每次 `only_if` 或 `only_if_expr` 都往请求里加一条，引擎用 `and_filters` 把它们按 AND 拼起来，而不是替换。但过滤有三种来源形态——SQL 字符串、DataFusion 类型安全的表达式、Substrait 二进制谓词包——拼法不能一概而论：同类直接合并，跨类要把表达式降级成 SQL，二进制包压根无法合并。更微妙的是构建器方法返回的是 `Self` 而不是 `Result`，所以「无法合成」不能在调用当场报错，只能记进请求、等执行前统一抛出。这一页讲清三态如何表示、AND 如何合成、形态在混合写法下如何漂移，以及延迟报错为什么是必要的设计。

<figure class="wiki-viz" data-viz="lancedb-queryfilter-and-compose-matrix" data-kind="matrix-grid" data-title="三种过滤表示两两合成的结果形态矩阵"></figure>

## 一句话职责

把 SQL 串、DataFusion 表达式与 Substrait 包三种过滤表示收拢进 `QueryFilter` 枚举，多次调用 `add_filter` 时按「同类合并、跨类降级到 SQL、Substrait 拒绝」的规则做 AND 合成，无法合成的错误记入 `filter_error` 由 `check_filter` 在执行前统一抛出。

## 机制是什么

### 三种表示各有来源

`QueryFilter` 是枚举，三个变体。`Sql(String)` 来自 `only_if`，是给嵌入式与 Enterprise 都能用的 SQL 谓词串；`Datafusion(Expr)` 来自 `only_if_expr`，是类型安全的 DataFusion 表达式，注释明确说它不支持 LanceDB Enterprise 查询；`Substrait(Arc<[u8]>)` 是 Substrait ExtendedExpression 消息、只含一个表达式，以字节包形式传递。三态并存是为了照顾不同调用方：脚本式的 SQL 最好写，类型安全的表达式能在编译期检查列与类型，二进制包适合跨语言/跨系统传输的谓词。代价是合成逻辑必须处理九种组合。

### 合成规则是一张三乘三的表

`and_filters(existing, new)` 用 `match` 穷举组合。SQL 加 SQL 生成 `Sql(format!("({lhs}) AND ({rhs})"))`——两边各带括号，再 AND；Datafusion 加 Datafusion 生成 `Datafusion(lhs.and(rhs))`，保留类型安全；SQL 加 Datafusion 时把表达式经 `expr_to_sql_string` 降级成 SQL 串，再按 SQL 合并；Datafusion 加 SQL 时把左边的表达式降级，同样落到 SQL。任何一边是 Substrait 都进通配分支 `_`，返回 `InvalidInput`，消息是 "cannot combine a Substrait filter with another filter"。这张表是理解「形态漂移」的核心：只要混合了 SQL 与表达式，结果就降成 SQL 形态，再想拿类型安全就没有了。

### 括号是合成时主动加的

SQL 与 SQL 合成的字符串是 `({lhs}) AND ({rhs})`，两侧都被圆括号包住。这不是装饰：`only_if("a=1 OR b=2")` 再 `only_if("c=3")`，若直接拼成 `a=1 OR b=2 AND c=3`，SQL 的优先级会让 AND 先于 OR 求值，语义变成 `a=1 OR (b=2 AND c=3)`，与用户预期的两条独立约束完全不同。加括号后 `(a=1 OR b=2) AND (c=3)` 才是真正的 AND 合成。表达式分支用 `lhs.and(rhs)` 构造 AST，天然带优先级，不需要字符串层面的括号。

### 降级走的是 Lance 方言序列化

`expr_to_sql_string` 不是简单地把表达式打印成 SQL。它先用 DataFusion 的 unparser 配一套 `LanceSqlDialect`，再针对 Lance 解析器做四处适配：小数文字要显式 cast 保精度与 scale；cast 要用精确的 Arrow 类型名而不是 SQL 别名；空的 IN 列表在 DataFusion 里合法但在 SQL 里非法，先改写成布尔文字；字符串与二进制文字先换成极不可能与用户数据冲突的占位符，unparse 完再换回。这套适配保证降级后的 SQL 能被 Lance 重新解析且语义不变——否则混合写法会在执行期悄悄改义。

### SQL 串先做方言规范化

`only_if` 进 `add_filter` 时，SQL 分支会先过 `canonicalize_sql_predicate`。Lance 的解析器用 `PredicateDialect`，它包着 `GenericDialect`，只额外把双引号 `"` 也认作标识符分隔符。规范化函数用 `with_unescape(false)` 分词，只把 `quote_style == Some('"')` 的 `Token::Word` 重写成反引号包裹的标识符：先解掉双写的双引号，再把标识符里的反引号转义成双反引号，最后拼成 `` `identifier` ``。于是用户写 SQL 标准的 `"PartyAbbrev"` 也能在只认反引号的 Lance 里正确工作。这一步发生在合成之前，保证合成的每一片都已规范化。

### 错误延迟到执行前抛出

`only_if` / `only_if_expr` 的签名返回 `Self`，不能返回 `Result`，否则链式调用要处处写 `?`。`add_filter` 因此把合成失败记进 `QueryRequest::filter_error: Option<String>`：SQL 规范化失败、AND 合成失败都走这条路径，记完就 `return`，不动 `filter`。请求里另外留着 `check_filter()`，任何后端执行前必须调它——有错误就返回 `InvalidInput`。这就是「builder 保持链式、错误延迟抛」的设计：调用点顺畅，错误不丢。

### 加过滤会让下推计划失效

`add_filter` 第一件事是 `self.prepared_subquery = None`。这个字段缓存着混合检索两路共享的「资格计划与快照」，一旦过滤条件变化，缓存的计划就不再对应新条件，必须清掉让下一次执行重算。这个细节容易被忽略——它说明过滤不只是「一个字符串字段」，而是会牵动执行计划缓存的状态变更。

### 落到扫描器时分三路

`configure_scanner` 拿到最终的 `QueryFilter` 后用 `match` 分派：`Sql` 走 `scanner.filter(sql)`（若检测到嵌入式 SQL 子查询谓词，则改走 `PreparedSubquery` 做跨表资格解析，而不是直接下推谓词）；`Substrait` 走 `scanner.filter_substrait(substrait)`；`Datafusion` 走 `scanner.filter_expr(expr.clone())`。服务端查询则是另一套：`filter_to_sql` 把 `Sql` 原样返回、`Datafusion` 降级成 SQL、`Substrait` 直接报 `NotSupported`（"Substrait filters are not supported for server-side queries"）。所以三态不只是合成时的差异，在执行与下推路径上也被分别对待。

### canonicalized 还会再规范一次

`create_plan` 开头的 `query.canonicalized()?` 会再对 `AnyQuery::Query` 里的 `Sql` 过滤调一次 `canonicalize_sql_predicate`。即使调用方通过别的前端路径把 SQL 塞进请求、绕过了 `add_filter`，计划期也会兜底规范化。这与 `check_filter` 形成两道防线：前者保证形态合法，后者保证合成无误，任何一个后端都逃不过。

<figure class="wiki-viz" data-viz="lancedb-queryfilter-and-compose-steps" data-kind="step-machine" data-title="连续两次 only_if 时第二条件先加括号再 AND 的推进"></figure>

## 数据结构长什么样

### QueryFilter 三变体

`Sql(String)` 存规范化后的谓词串；`Substrait(Arc<[u8]>)` 存只读共享的字节包，Arc 让克隆查询时不复制谓词体；`Datafusion(Expr)` 存 DataFusion 表达式节点。枚举派生 `Clone, Debug`，所以 `Query` 可克隆复用。`QueryFilter` 没有 `Default`——没有过滤时 `QueryRequest.filter` 是 `Option::None`，不靠某个「空过滤」变体表示。

### QueryRequest 里的过滤槽

与过滤相关的字段有三个：`filter: Option<QueryFilter>` 存合成结果；`filter_error: Option<String>` 存延迟错误；`prepared_subquery: Option<Arc<PreparedSubquery>>` 存两路共享的资格计划。`add_filter` 同时动这三个：清 `prepared_subquery`、可能写 `filter_error`、成功时替换 `filter`。`Default` 里三者都是 `None`。把「结果、错误、缓存」放在同一请求里，是延迟报错能成立的前提。

### and_filters 的九宫格

九个组合可归为四类：SQL+SQL 与 DF+DF 是同类合并，保持原形态；SQL+DF 与 DF+SQL 是跨类降级，落到 SQL；含 Substrait 的四种（Sub+Sub、Sub+SQL、SQL+Sub、Sub+DF、DF+Sub，实际是五种方向）都进 `_` 分支报错。注意 `match` 的四个具体臂加一个通配臂就覆盖了全部九种——不需要写九个分支。通配臂之所以放在最后，是因为它要兜住所有含 Substrait 的组合。

### filter_error 的文本

`filter_error` 存的是 `err.to_string()`，两条来源：规范化失败时是 `invalid SQL predicate: ...` 前缀的解析错误，合成失败时是 "cannot combine a Substrait filter with another filter"。`check_filter` 把它原样包进 `Error::InvalidInput`，不做二次加工。调用方因此能在执行点拿到与真实失败原因一致的消息，而不是「某处出错了」的空话。

### 规范化的词法结构

`canonicalize_sql_predicate` 依赖 `PredicateDialect` 的三个方法：`is_delimited_identifier_start` 认 `"` 与 `` ` `` 两种起始符；`dialect()`、`is_identifier_start`、`is_identifier_part` 都委托给内部的 `GenericDialect`。`Unparser` 侧另有 `LanceSqlDialect`，它的 `identifier_quote_style` 判断是否需要反引号：标识符是大写、含大写字母、含非字母数字下划线字符，或者是除 `ID` 之外的 SQL 关键字时加反引号。两套 dialect 一个管解析、一个管输出，方向不同但目标一致——让 SQL 串在 Lance 方言里来回不丢义。

### 降级时的占位符

`expr_to_sql_string` 用两组占位符前缀：`__lancedb_binary_placeholder_` 与 `__lancedb_string_placeholder_`。`next_placeholder` 循环生成带自增 id 的占位串，直到它既不在用户字符串集合 `string_literals` 里、也不在已用 bindings 里。`string_literals` 用 `expr.apply` 遍历整棵表达式树收集 Utf8 文字。这套机制避免「用户数据里恰好含占位符字样」导致的替换冲突，是表达式降级能安全往返的关键。

### check_filter 的守门位置

`check_filter` 定义在 `QueryRequest` 上，注释写明"must be called by every backend before executing a query"。它只读 `filter_error`，有值就包成 `InvalidInput` 返回，没有就 `Ok(())`。它不修改请求、不尝试修复过滤，只做「是否已记录失败」的一次判定。把它放在请求层而不是 builder 层，是为了让所有执行后端（本地 DataFusion、namespace 服务端、混合检索）共用同一道关口，谁都不能绕过。

<figure class="wiki-viz" data-viz="lancedb-queryfilter-and-compose-fork" data-kind="flow-chart" data-title="条件无法合成时的错误记录与延迟报错分叉"></figure>

## 怎么实现的

### add_filter 的三步流水线

`add_filter` 的实现可以读成三步。第一步无条件 `self.prepared_subquery = None`，把可能过期的下推计划缓存清掉。第二步对 SQL 形态做规范化：若新条件是 `QueryFilter::Sql(filter)`，先调 `canonicalize_sql_predicate(&filter)`；成功就换成规范化后的 `Sql`，失败就把 `err.to_string()` 写进 `filter_error` 并提前 `return`，不动过滤槽。其他形态（Datafusion、Substrait）原样进入第三步。第三步用 `self.filter.take()` 取出旧条件：`None` 就直接放新条件；`Some(existing)` 就调 `and_filters(existing, new)`，成功把合成结果放回槽，失败同样记 `filter_error` 并 `return`。整条流水线里 `filter` 要么被完整替换，要么原封不动——不会出现半合成状态。

### and_filters 的 match 结构

`and_filters` 用一个 `match (existing, new)` 覆盖九个组合，只需五个分支。`(Sql, Sql)` 用 `format!("({lhs}) AND ({rhs})")` 拼串；`(Datafusion, Datafusion)` 用 `lhs.and(rhs)` 构 AST；`(Sql, Datafusion)` 把右边经 `expr_to_sql_string(&rhs)?` 降级后按 SQL 拼；`(Datafusion, Sql)` 把左边降级后按 SQL 拼；通配 `_` 兜住所有含 Substrait 的组合，返回 `Error::InvalidInput`。注意四个具体分支里有两个方向对称、一个同类表达式、一个同类 SQL，通配分支只负责拒绝。这种「具体臂处理可合成、通配臂拒绝不可合成」的写法，让新增形态时不会漏判——只要它落进通配臂就会被安全拒绝，而不是被静默当作可合成。

### 规范化只重写一种 token

`canonicalize_sql_predicate` 的分词器是 `Tokenizer::new(&dialect, predicate).with_unescape(false)`。`with_unescape(false)` 很关键：它保留双写的双引号，让后续能先 `replace("\"\"", "\"")` 解码、再 `replace('`', "``")` 转义，最后拼成反引号标识符。映射到 token 时只匹配 `Token::Word(word) if word.quote_style == Some('"')`，其余 token 一律 `to_string()` 原样输出。这意味着数字、关键字、单引号字符串、反引号标识符都不被碰，只有 SQL 标准双引号标识符被改写。这种「最小改写」避免了把整个谓词重新拼接可能引入的格式漂移。

### 表达式降级的四次变换

`expr_to_sql_string` 在 unparse 前对表达式树做多轮 `transform`。先把空 `IN` 列表改写成 `Expr::Literal(ScalarValue::Boolean(Some(in_list.negated)))`，消除 DataFusion 合法但 SQL 非法的形态；再收集所有 Utf8 文字成 `string_literals`，为二进制与小数文字生成不冲突的占位符；小数用 `typed_string_literal` 配 `datafusion_arrow_cast` 保精度；最后用 `LanceSqlDialect` 的 `identifier_quote_style` 决定反引号，经 DataFusion unparser 输出 SQL，再把占位符换回原文。每一步都对应注释里列出的一个「Lance 解析器不认」的细节——这套适配是跨类合成能保义的全部保证。

### 执行分派的两条路径

最终 `QueryFilter` 有两条消费路径。本地路径在 `configure_scanner`：SQL 先经 `subquery_filter::predicate` 判断是否嵌入式子查询，是则建 `PreparedSubquery`、否则 `scanner.filter(sql)`；Substrait 走 `filter_substrait`；Datafusion 走 `filter_expr`。远端路径在 `filter_to_sql`：SQL 原样返回、Datafusion 调 `expr_to_sql_string` 降级、Substrait 返回 `NotSupported`。两条路径都在 `check_filter` 之后才被走到——估值、下推、报错的先后次序由这个调用顺序保证，任何后端都不能跳过 `check_filter` 直接分派。

### 两道防线的先后顺序

一次查询的过滤正确性由两道防线保证。`add_filter` 里的规范化与合成是第一道，把合法但方言不同的条件收敛成 Lance 可解析形态；`create_plan` 里的 `canonicalized()` 与 `check_filter()` 是第二道，前者兜底规范化（覆盖绕过 builder 的请求），后者把延迟错误在执行前抛出。两道防线的存在使得「builder 保持链式、错误延迟抛」既顺畅又安全：构造期不打断，执行期不漏错。

## 一次操作里数据怎么变

### 起点：空请求

`QueryRequest::default()` 里 `filter: None`、`filter_error: None`、`prepared_subquery: None`。此时执行是一次无过滤的查询——普通扫描返回全部行，向量查询返回 top-k。加过滤从往这个空槽里放第一个条件开始。

### 第一条条件：直接放入

`only_if("tenant = 'acme'")` 构造 `QueryFilter::Sql` 并调用 `add_filter`。此时 `filter` 是 `None`，`match self.filter.take()` 走 `None => new` 分支，条件直接成为 `filter` 的值。没有合成、没有括号，只有一次 `canonicalize_sql_predicate` 把可能的双引号标识符换成反引号。`prepared_subquery` 被清空（本来也是 None）。

### 第二条同类条件：加括号 AND

再调 `only_if("status = 'published'")`。这次 `filter` 已有值，`and_filters(Sql(tenant), Sql(status))` 命中 SQL+SQL 分支，生成 `Sql("(tenant = 'acme') AND (status = 'published')")`。注意两边都被包了括号——即使原来的条件没有 OR，括号也照加，规则统一。请求的 `filter` 被这个新值替换，旧值已被 `take()` 消费。

### 第三条跨类条件：降级到 SQL

接着调 `only_if_expr(col("score").gt(lit(0.8)))`。新条件是 `Datafusion`，existing 是 `Sql`，命中 `Datafusion` 加 `Sql` 的反向分支：先把左边的表达式经 `expr_to_sql_string` 降级成 `score > 0.8` 形态的串，再生成 `Sql("((tenant = 'acme') AND (status = 'published')) AND (score > 0.8)")`。结果整体仍是 SQL 形态——类型安全在这一刻丢失，后续再叠加表达式也会继续降级。

### 一次 Substrait 条件：记错不抛

如果调用方塞进一个 `Substrait` 包再叠加别的可合成条件，`and_filters` 进通配臂返回 `Err`。`add_filter` 收到错误后写 `filter_error = Some("cannot combine a Substrait filter with another filter")` 并 `return`。此时 `filter` 保持原样（旧条件还在），不会变成半合成状态。`only_if` 照常返回 `Self`，链式调用毫无察觉——这正是延迟报错的意图。

### 执行前 check_filter 抛出

`execute` → `create_plan` → `canonicalized()` → `check_filter()`。若 `filter_error` 有值，`check_filter` 返回 `Err(InvalidInput)`，查询根本不会进到扫描器配置。错误在离调用链最近的「执行点」冒出来，而不是在构造请求时打断链式写法。若没有错误，`configure_scanner` 按最终 `QueryFilter` 的形态分派到 `filter` / `filter_substrait` / `filter_expr`，执行正常进行。

### 应用到扫描器

对 SQL 形态，`configure_scanner` 先检查是不是嵌入式 SQL 子查询谓词（`uses_sql_subquery_filter` → `subquery_filter::parse_predicate`）。是的话构造 `PreparedSubquery` 做跨表资格解析，不是就直接 `scanner.filter(sql)`。对 Datafusion 形态走 `filter_expr`，对 Substrait 形态走 `filter_substrait`。三种路径最终都把谓词交给 Lance 扫描器，在扫描阶段筛掉不匹配的行。对服务端查询，`filter_to_sql` 再把最终形态拍平成 SQL：表达式降级、Substrait 拒绝——本地与远端在这一步分道扬镳，但入口始终是同一个合成好的 `QueryFilter`。

## 关键取舍

### 链式 builder vs 立即报错

返回 `Self` 的 builder 写起来顺手，但没法当场报告合成失败。两种解法：把 `only_if` 改成返回 `Result<Self>`，代价是每个调用点都要 `?`；或者像现在这样延迟报错。LanceDB 选后者，用 `filter_error` 把错误挂到请求上、由 `check_filter` 统一抛。代价是错误离真正写错的那行代码有距离，好处是 API 保持流畅且与「构建器只攒请求」的分层一致。

### 混合写法降级 vs 拒绝

SQL 与 DataFusion 表达式混合时，引擎选择降级到 SQL 而不是报错。这保护了「业务层 SQL + 权限层表达式」这类常见组合能work，代价是类型安全在跨类那一刻丢失，后续只能在字符串层面操作。Substrait 则被直接拒绝，因为它没有可靠的降级路径——二进制谓词包无法无损转成 SQL。这个边界划得很实用：能安全降的降，不能降的明确拒绝。

### 括号统一 vs 最小化

SQL 合成无条件给两边加括号，哪怕操作数是不含 OR 的简单比较。多几个括号对可读性与解析性能几乎无影响，却彻底消除了优先级陷阱。相比之下表达式用 AST 的 `and`，天然无优先级问题。这种「字符串路径保守、AST 路径精炼」的分工，反映了两种表示各自的可靠性边界。

### 三种表示并存 vs 统一成一种

只保留一种过滤表示会简化合成，但会牺牲调用方的自由度：脚本用户想要 SQL，Rust 用户想要类型检查，跨系统场景需要 Substrait。LanceDB 保留三态，把复杂度集中在 `and_filters` 一个函数与执行分派一处，而不是推给每个调用方。这是把复杂度内聚到边界的典型取舍。

## 边界与常见误解

- **多次 only_if 是 AND 不是覆盖**：`add_filter` 把新条件与旧条件用 `and_filters` 合成，第二次调用不会替换第一次。这与 `select` 的整体置换语义恰好相反。
- **混合 SQL 与表达式会降级**：一旦跨类，结果变成 `Sql` 形态，类型安全消失；再叠加表达式仍会继续降级。
- **Substrait 不能与任何条件合成**：含 Substrait 的组合全部进通配臂报 `InvalidInput`，包括 Substrait 加 Substrait。
- **错误在 check_filter 抛不在 only_if 抛**：builder 返回 `Self`，失败记进 `filter_error`，执行前才统一抛；链式调用当场不会报错。
- **括号是主动加的**：`(lhs) AND (rhs)` 的两侧括号是为了防止 OR/AND 优先级改变语义，不是多余的装饰。
- **双引号标识符会改写成反引号**：`canonicalize_sql_predicate` 把 `"Col"` 变成 `` `Col` ``，双写双引号先解、反引号再转义。
- **加过滤会清空 prepared_subquery**：`add_filter` 第一步就清掉下推计划缓存，否则混合检索两路会用过期条件。
- **服务端不支持 Substrait**：`filter_to_sql` 对 Substrait 直接返回 `NotSupported`；`Datafusion` 会降级成 SQL、`Sql` 原样透传。
- **SQL 子查询谓词走资格解析而非直接下推**：`uses_sql_subquery_filter` 命中时构造 `PreparedSubquery`，不是简单的 `scanner.filter`。
- **规范化执行两次也不冲突**：`add_filter` 里一次、`canonicalized()` 里兜底一次，幂等设计保证绕过构建器的请求也被覆盖。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/query.rs` | `QueryFilter` / `QueryRequest` | 三态过滤枚举与请求里的过滤槽 |
| `rust/lancedb/src/query.rs` | `and_filters` | 九种组合的 AND 合成规则与 Substrait 拒绝 |
| `rust/lancedb/src/query.rs` | `add_filter` / `check_filter` | 合成入口、错误记录与执行前抛出 |
| `rust/lancedb/src/query.rs` | `only_if` / `only_if_expr` | 返回 Self 的链式构建器 |
| `rust/lancedb/src/expr/sql.rs` | `canonicalize_sql_predicate` / `PredicateDialect` | SQL 谓词的双引号到反引号规范化 |
| `rust/lancedb/src/expr/sql.rs` | `expr_to_sql_string` / `LanceSqlDialect` | 表达式降级成可重解析的 Lance SQL |
| `rust/lancedb/src/table/query.rs` | `configure_scanner` / `filter_to_sql` / `PreparedSubquery` | 三态分派到扫描器与服务端降级 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Substrait 规范](https://substrait.io/)

## 与主核 / AI 的关系

过滤合成对应主核 `engine/db/` 的谓词下推与 WHERE 合并：多条 WHERE 用 AND 连接、括号保证优先级、不能下推的谓词留在上层过滤。差别在于 LanceDB 把「三种表示 + 延迟报错」显式建模进查询请求，主核的谓词通常是同一种内部 AST。对 AI 工程有三点要记住：其一，多次 `only_if` 是 AND 合成，权限条件与业务条件可以安全叠加，不会被覆盖；其二，混写 SQL 与表达式会让形态降级到 SQL，类型安全只在同类调用里保持；其三，Substrait 不能合成，错误要到执行点才抛——agent 构造查询时应避免把二进制谓词包和其他条件混用，并把 `check_filter` 视为必须执行的校验关口。把「合成规则是一张九宫格、错误延迟到执行前」讲清，agent 才能预测一次多条件查询的真实形态与报错时机。
