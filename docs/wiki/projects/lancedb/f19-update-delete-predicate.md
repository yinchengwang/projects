---
project: lancedb
feature: update-delete-predicate
title: update 与 delete：谓词驱动的行变更
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/update.rs
    symbols: [UpdateResult, UpdateBuilder, execute_update, only_if, column, execute, canonicalize_filter, retries]
  - path: rust/lancedb/src/table/delete.rs
    symbols: [DeleteResult, execute_delete]
  - path: rust/lancedb/src/table.rs
    symbols: [Predicate, update, delete]
  - path: rust/lancedb/src/expr/sql.rs
    symbols: [canonicalize_sql_predicate, PredicateDialect, expr_to_sql_string]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [update, delete]
---

# update 与 delete：谓词驱动的行变更

## 先讲个场景

一批商品数据的价格字段要整体调价：只对 `category = 'book'` 的行把 `price` 乘 1.1，其余行一分不动。另一批是定期清理：把 `last_seen < '2026-01-01'` 的旧记录从表里拿掉。如果只有「读全表—在客户端改—整表覆盖」这一条路，每做一次微调都要把整张表拉回来再写回去，既慢又会让表版本无谓地膨胀，还会把别人在这期间写的新数据覆盖掉。

LanceDB 给这两个需求各配了一个入口：`table.update()` 返回一个 builder，用 `column` 指定要重算的列、用 `only_if` 给出筛选谓词，最后 `execute` 一次提交；`table.delete(谓词)` 则直接接受一个谓词，把命中的行从新版本里移除。两者都是「谓词驱动」——调用方描述的是「哪些行、改成什么样」，而不是「把整张表换成什么」。返回值也不是整表，而是一个小结果：更新给出 `rows_updated` 与 `version`，删除给出 `num_deleted_rows` 与 `version`。

值得注意的是，这两个入口都不做原地修改。删除不是把行从数据文件里抹掉，而是生成一份新的数据集快照、拿到一个新版本号；旧版本仍然能被签出，所以删除可以被时间旅行撤销。更新同样产生新版本。本页只写到 lancedb 自己的谓词规范化、builder 配置、底层调用交接与结果统计，Lance 内核如何重写分片不在本仓、也不在本页范围。

<figure class="wiki-viz" data-viz="lancedb-updel-predicate-fork" data-kind="flow-chart" data-title="谓词命中与未命中两类行在删除里的处理分叉"></figure>

## 一句话职责

`update` 用 builder 收集「列—表达式」与可选 `only_if` 谓词，规范化后交给底层更新构建器生成新数据集；`delete` 把 SQL 字符串或 DataFusion 表达式规范化成谓词交给底层删除，两者都只把命中行的变更提交成一个新版本，并返回影响行数与版本号。

## 机制是什么

### 更新是「列集合 + 谓词」而非整行替换

`Table::update()` 本身几乎不做事，它只调用 `UpdateBuilder::new(self.inner.clone())` 返回一个构建器。真正的能力在构建器上：`column(column_name, update_expr)` 可以重复调用，每调用一次就往 `columns` 里压入一个 `(String, String)` 对——列名与一段 SQL 表达式；`only_if(filter)` 设置一个可选的 `filter`，把更新限定在命中谓词的行，未命中的行保持原样。表达式是针对「旧行的值」求值的，所以 `column("i", "i+1")` 这种自增写法成立，测试里也用 `update().column("i", "i+1")` 把 `i == 0` 的行改成 1。

这与 `merge_insert` 是两条不同路径。文档明确提醒：如果条件形如「某个 id 列等于 7」而要更新很多不同 id 的行，用一次 `merge_insert` 会比反复调用 `update` 更快。原因是 `update` 的谓词是「一次一列表达式作用于一批量」，而按主键逐行给不同新值属于匹配更新，那是 merge 的活。

### 删除接受两种谓词形态

`Predicate` 枚举有两个变体：`String(&str)` 装 SQL 谓词字符串，`Expr(&Expr)` 装一条 DataFusion 逻辑表达式。Rust 侧为 `&str`、`&String`、`&Expr` 都实现了 `From`，所以 `delete("id > 5")` 与 `delete(&expr)` 都能直接传。文档给的例子里既有字符串 `tbl.delete("id > 5")`，也有 `col("id").lt(lit(4))` 构造的表达式。`Predicate` 的注释写明它用于「筛选要删除的行」。

两条形态在表层就分流：字符串谓词先经 `canonicalize_sql_predicate` 规范化再往下传，表达式形态原样交给内层。这样 SQL 方言差异在进入底层之前就被抹平，而已经用表达式 API 构造的调用不必再被重新解析。

### 谓词规范化统一了标识符写法

`canonicalize_sql_predicate` 用 `PredicateDialect` 做分词。这个方言刻意做得很小：它包着 `GenericDialect`，只把标识符识别委托过去，其余方言选项保持默认；特别地，`is_delimited_identifier_start` 同时认双引号和反引号，`supports_lambda_functions` 返回 `true`。`LanceSqlDialect` 是配套的 unparser 方言，它规定 Lance 只认反引号作为带界定符的标识符引号，因此会把需要引用的标识符输成 `` `firstName` `` 而不是 `"firstName"`。需要引用的情形包括：SQL 保留字、含 `[a-zA-Z0-9_]` 之外字符、以数字开头、含大写字母（未引用标识符会被小写化，破坏大小写敏感的 schema）。

删除的表达式形态走到远端时还会再转一次：远端 `delete` 对 `Predicate::Expr` 调 `expr_to_sql_string`，把表达式转成 SQL 字符串后放进请求体。这是因为 HTTP 接口只接受谓词字符串，表达式是客户端的便利。

### 删除与更新都产生新版本而不是原地改

`execute_delete` 在字符串分支里克隆当前数据集、调 `dataset.delete(&predicate)`，从结果里取 `num_deleted_rows` 和新数据集的 `version`，再把句柄换成新数据集；表达式分支用 `DeleteBuilder::from_expr(...).execute()` 达到同样效果。更新路径 `execute_update` 则构造底层的 `LanceUpdateBuilder`，依次 `update_where`、`set`、`build`、`execute`，拿到 `new_dataset` 后把句柄换成它。

两条路径的共同点是：当前数据集句柄只被整体替换，从不就地改动。这正是时间旅行能撤销删除的原因——旧版本的数据集对象仍然存在于版本历史里，`checkout` 可以把它重新签出。测试也覆盖了这一点：删除后 `count_rows` 变化，但表的 schema 不变，已有向量、标量、全文索引仍在且仍有索引行数统计。

<figure class="wiki-viz" data-viz="lancedb-updel-row-collection-state" data-kind="collection-state" data-title="一次删除后命中行集合与旧版本仍可签出的状态"></figure>

## 数据结构长什么样

### UpdateBuilder 的三个字段

`UpdateBuilder` 只有三个业务字段：`filter: Option<String>`、`columns: Vec<(String, String)>`、`retries: Option<u8>`，外加一个 `parent: Arc<dyn BaseTable>` 指向目标表。`new` 把三者设为「无谓词、无列、无重试覆盖」。`retries` 的语义是「覆盖本次调用的远端重试预算」：`0` 关闭重试；模糊的写结果永不重放；对嵌入式表这个字段被忽略。更新与删除在这个预算上不对称——远端 `update` 调 `send_write_request` 时会传入 `update.retries`，而远端 `delete` 传的是 `None`，也就是永远用默认重试预算。

### UpdateResult 与 DeleteResult

`UpdateResult` 有两个字段：`rows_updated: u64` 与 `version: u64`。前者带 `#[serde(default, alias = "updated_rows")]`，说明服务端历史上可能用 `updated_rows` 这个名字，反序列化时两者都能接受。`DeleteResult` 有 `num_deleted_rows: u64` 与 `version: u64`，其中版本的注释特别说明：`0` 表示兼容不返回提交版本的旧服务端。远端实现里，如果响应体是空字符串，会返回一个全零结果作为向后兼容分支，并记下 `track_write_version`。这两个结果结构都派生了 `Serialize`、`Deserialize`、`Default`，因此同一形状既能做 Rust 返回值也能做 HTTP 响应体。

### Predicate 的从属形态

`Predicate<'a>` 是个带生命周期的枚举，两个变体分别借用 SQL 字符串与 DataFusion 表达式，不拥有数据。它的 `From` 实现让 `impl Into<Predicate<'_>>` 的表层签名得以成立：`Table::delete` 接 `impl Into<Predicate<'_>>`，内部 `match predicate.into()` 决定走字符串规范化还是表达式透传。底层 trait `BaseTable` 的 `delete` 则只接 `Predicate<'_>`，保证所有实现（本地表、远端表）面对的是同一形态。

### 删除与更新共享的守卫

两条路径在碰数据前都过几道共同的守卫。`execute_delete` 先 `ensure_mutable` 确认句柄可写，再 `ensure_not_a_view` 拒绝在物化视图上删除。`execute_update` 先 `canonicalize_filter`，再 `ensure_mutable`、`ensure_not_a_view`，然后调 `computed_columns::ensure_not_written` 拦下对计算列与赋值列的直接写入——测试里往计算列写 `NULL` 会报「is computed」「cannot be written directly」，并且表版本不变。更新还额外调 `materialized_view::ensure_not_a_view`，与删除的 `ensure_not_a_view` 是同一意图的两种调用形态。

### 谓词方言的两张方言表

理解谓词为什么先规范化，要看两张分工不同的方言表。`PredicateDialect` 是 tokenizer 侧的方言：它包着 `GenericDialect`，把 `dialect()`、`is_identifier_start`、`is_identifier_part` 三个方法都委托给内层，只改写两处——`is_delimited_identifier_start` 同时接受双引号和反引号，`supports_lambda_functions` 返回真。这意味着 Lance 的 SQL 解析器在词法阶段既能吃标准双引号，也能吃自己惯用的反引号，但其他一切语法规格都和通用方言一致。`LanceSqlDialect` 则是 unparser 侧的方言：它实现 `identifier_quote_style`，决定什么时候给标识符加引号、加什么引号。两处配合，才让「用户写双引号、底层只认反引号」这件事在谓词进入底层之前被悄悄抹平。

### 表达式形态为何要转成 SQL 字符串

`Predicate::Expr` 在本地表路径上原样透传给底层的 `DeleteBuilder::from_expr`，保留了 DataFusion 表达式的类型信息；但在远端路径上没有这条通道——HTTP 请求体只能装 JSON，远端 `delete` 对表达式分支调 `expr_to_sql_string`，把它降级成谓词字符串再放进 `"predicate"` 字段。这是一处有意的「客户端便利、服务端统一」折中：本地方便用 `col`/`lit` 构造类型安全表达式，服务端只维护一套字符串谓词解析逻辑。代价是表达式里的某些类型信息在转换中可能丢失，所以远端表达式谓词的行为边界要以服务端解析结果为准，不能假定与本地逐字等价。

### 远端请求体长什么样

远端 `update` 把每个 `(column, expression)` 拆成一个两元素数组塞进 `"updates"`，谓词放 `"predicate"`，再叠上分支信息与新鲜度请求头；`delete` 只带 `"predicate"` 与分支信息。两个请求都经过 `send_write_request` 带上重试预算，响应体为空字符串时按旧服务端兼容返回全零结果，否则反序列化成 `UpdateResult` / `DeleteResult`。这套形状与本页开头描述的小结果结构一致——返回值里没有数据，只有行数和版本。

<figure class="wiki-viz" data-viz="lancedb-updel-column-state-diff" data-kind="state-diff" data-title="更新前后被赋值列与沿用列的差异"></figure>

## 怎么实现的

### 第一步：表层入口只做分流

`Table::delete` 收到的是一个 `impl Into<Predicate<'_>>`。它立刻 `match`：字符串分支先调 `crate::expr::canonicalize_sql_predicate(predicate)?`，再用规范化后的字符串构造 `Predicate::String` 交给 `self.inner.delete`；表达式分支直接构造 `Predicate::Expr` 下传。`Table::update` 更简单，只返回 `UpdateBuilder::new(self.inner.clone())`，把配置权完全交给调用方。

### 第二步：更新 builder 收集配置并做最终校验

调用方链式调 `only_if(...)` 与若干次 `column(...)`，builder 只是往字段里写值，不做语义校验。`execute(self)` 才是收口：若 `columns` 为空，直接返回 `InvalidInput`（「at least one column must be specified in an update operation」）；否则先 `canonicalize_filter()` 把谓词里的标识符写法规范化，再调 `parent.clone().update(self).await`。`canonicalize_filter` 用 `filter.take()` 取出旧值再 `map(...).transpose()?`，任何分词错误在这里变成错误，builder 不会被转交。

### 第三步：execute_update 构造底层更新

`NativeTable` 的 `update` 实现转入 `execute_update`。它再做一次 `canonicalize_filter()`（因为底层入口也可能被别的调用方直达），然后 `ensure_mutable`、取当前数据集快照、查计算列守卫。接着构造 `LanceUpdateBuilder::new(dataset)`，若谓词存在就 `update_where(&predicate)`，再逐个 `set(column, value)`，最后 `build()` 得到 operation 并 `execute().await`。这一步只把参数交给底层，不介入 Lance 内部如何重写分片。

### 第四步：提交后换句柄并保留函数新鲜度

`execute_update` 从结果里取出 `new_dataset`，若有实际更新行（`rows_updated > 0`）就尝试 `preserve_function_freshness`，把 `FunctionWrite::Update { columns: &written_columns }` 传进去，让函数列知道哪些输入列变了、哪些受影响行需要重算。失败只记一条警告日志，不回滚提交。最后用 `new_dataset.version().version` 取版本号，`table.dataset.update(new_dataset)` 把句柄整体换掉，返回 `UpdateResult { rows_updated, version }`。

### 第五步：删除把结果整理成小结构

`execute_delete` 的字符串分支与表达式分支最终都收敛为同一个形状：取 `num_deleted_rows`，取新数据集的 `version`，换句柄，返回 `DeleteResult`。表达式分支里 `delete_result.new_dataset` 是 `Arc<Dataset>`，用 `Arc::try_unwrap(...).unwrap_or_else(|arc| (*arc).clone())` 拿回所有权再交给 `table.dataset.update`。远端实现则把两条形态都归一成谓词字符串，POST 到 `/v1/table/{}/delete/` 或 `/v1/table/{}/update/`，解析响应体成同样的结果结构。

## 一次操作里数据怎么变

### 改一列时其余列按值沿用

更新只把 `column` 指定的列放进 `written_columns`，表达式针对旧行求值；没有被点名的列在新版本里保持原值。这正是「更新不会重建整行存储」的语义依据：调用方表达的是列级赋值，而不是整行替换。测试 `test_update_all_types` 一次性对 int32、float32、string、向量等十几个列各发一个赋值，验证它们都能被正确改写；`test_update_with_predicate` 则验证 `id > 5` 的行被改、其余行的 `name` 保持原来的字母值。

### 删除命中与未命中

删除把命中谓词的行从新版本里排除，未命中的行原样保留。测试 `test_num_deleted_rows` 很直观：`delete("id > 3")` 返回 2、剩 3 行；`delete("id > 100")` 返回 0、仍是 3 行；`delete("true")` 返回 3、表里清零。要注意「返回 0」不等于「没动作」——`test_delete_false_increments_version` 显示 `delete("false")` 没有删掉任何行，但表版本仍然增长。也就是说删除操作总会提交一个新版本，哪怕谓词一行都没命中。

### 索引与时间旅行的连带效应

删除后 schema 保持不变，已有的向量、标量、全文索引仍然在册，且索引统计仍有索引行数——测试 `delete_keeps_vector_scalar_and_fts_indices` 对三类索引都做了断言。删除产生的新版本并不销毁旧版本，所以旧数据仍可通过 `checkout` 回到某个更早的版本看到；这也是「删除可被时间旅行撤销」的由来。远端路径通过 `track_write_version` 把写返回的版本记进句柄的新鲜度状态，让后续读能判断自己是否落后。

### 一行在更新与删除里的两种命运

把「同一行」放进两种操作看，差异更清楚：更新时该行仍在表里，只是被点名的列有了新值，版本号前进一格；删除时该行从新版本里消失，但它的字节并未被从磁盘上抹去，只是新数据集的可见集合不再包含它。因此两者的返回结构也不同——更新报 `rows_updated`，删除报 `num_deleted_rows`，但都带 `version`。理解这一点，才不会把「删除 0 行但版本增长」误判为 bug：提交本身发生了，只是没有行被排除。

### 一次批量操作的完整轨迹

以 `update().only_if("category = 'book'").column("price", "price * 1.1")` 为例：调用方先拿到 builder，链式写入谓词与列表达式；`execute` 规范化谓词并校验至少一列；底层 `execute_update` 取快照、查守卫、构造 `LanceUpdateBuilder`，对命中行逐列 `set`；底层执行后返回新数据集，`preserve_function_freshness` 尝试维护函数列；最后换句柄、取版本、返回 `UpdateResult`。整条链路里 lancedb 自己只负责「收集、规范化、守卫、转交、收尾」，真正的文件重写由不在本仓的 Lance 内核完成。删除轨迹更短：规范化谓词、过守卫、交给底层 delete、收新数据集与行数、换句柄返回。

## 关键取舍

### 谓词语法交给规范化层统一

SQL 字符串入口对用户友好，但方言差异会让同一个谓词在不同路径上解析不一致。`canonicalize_sql_predicate` 与 `PredicateDialect` 把这件事收在一处：字符串入口先规范化，表达式入口原样透传，远端的表达式再转成字符串。代价是谓词写法要遵守 Lance 的标识符规则（大写、保留字等会被加反引号），收益是底层只面对一种方言。

### 小结果而不是整表回传

`UpdateResult` / `DeleteResult` 只带行数与版本，不带数据。这让批量变更的返回开销与表大小无关，也逼调用方用「版本 + 行数」来判断操作结果。但这也意味着调用方不能从返回值里拿到「到底哪几行被改了」——需要行级差异时要走 `TableDelta`，那是另一条路径。

### 可写性守卫前置于数据触碰

计算列、赋值列、物化视图上的写都在构造底层 builder 之前被拒。这让「非法写」不会留下半提交状态：测试里对计算列写 `NULL` 后，表版本与写之前完全相同。代价是这些守卫必须随着新列类型扩展，遗漏一种类型就可能让非法写漏到底层。

## 边界与常见误解

- **「删除 0 行」不等于没提交**：`delete("false")` 或 `delete("id > 100")` 返回 `num_deleted_rows = 0`，但版本仍然增长；把版本当作「本次是否删到东西」的判据是错的，应看行数。
- **更新至少要有一列**：只调 `only_if` 而不调任何 `column` 就 `execute`，会以 `InvalidInput` 失败，报「at least one column must be specified in an update operation」。谓词本身不能构成一次更新。
- **按主键逐行给不同值别用 update**：`update` 是「一个表达式作用一批行」，条件形如「id == 7」而每个 id 的新值不同时，文档建议用一次 `merge_insert`；用 `update` 反复调用会慢得多。
- **计算列与赋值列不能直接写**：`ensure_not_written` 会在提交前拦下；函数输入列可写，但输出列被保护，写它会报错且版本不变。
- **远端旧版本兼容**：`DeleteResult.version = 0` 表示服务端没返回提交版本，空响应体也会得到全零结果；用它做增量同步时要先确认服务端版本。
- **重试预算只属于 update**：`retries` 是 `UpdateBuilder` 的字段，远端 `delete` 不接收调用方覆盖的预算；`0` 关闭重试且模糊写结果永不重放，这一点对两条路径都应心里有数。
- **物化视图上不能写**：`ensure_not_a_view` 在删除和更新两侧都拦；视图是派生数据，必须写它的基表而不是视图本身。
- **远端表达式谓词会降级成字符串**：`Predicate::Expr` 在远端被 `expr_to_sql_string` 转成 SQL 字符串，某些类型信息可能丢失；远端表达式谓词的行为以服务端解析为准，不要假定与本地逐字等价。
- **谓词里的标识符要守 Lance 方言规则**：大写字母、保留字、含特殊字符的列名会被自动加反引号；依赖未引用标识符被小写化的写法在不同 schema 下可能得到不同结果。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/update.rs` | `UpdateBuilder` / `execute_update` / `UpdateResult` | 更新构建器、底层转交与结果 |
| `rust/lancedb/src/table/delete.rs` | `execute_delete` / `DeleteResult` | 两态谓词删除与结果 |
| `rust/lancedb/src/table.rs` | `update` / `delete` / `Predicate` | 表层入口与谓词枚举 |
| `rust/lancedb/src/expr/sql.rs` | `canonicalize_sql_predicate` / `PredicateDialect` / `expr_to_sql_string` | 谓词方言规范化 |
| `rust/lancedb/src/remote/table.rs` | `update` / `delete` | 远端请求体与响应解析 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [LanceDB SQL 过滤文档](https://docs.lancedb.com/guides/sql)

## 与主核 / AI 的关系

谓词更新与删除把「改一批行」压缩成一次提交和一个小结果，这与主核 `engine/db/` 想提供的「按条件更新、返回影响行数」是同一类能力；主核的 `pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE` 这类可查询视图在这里没有对等物，所以「这次更新到底扫了多少行、改了哪些分片」在 LanceDB 侧只能通过结果行数和版本间接推断。

对 AI 工程而言，要点有三：写操作要盯住返回的版本而不是只看行数（删 0 行也会推进版本）；需要知道具体行变化时改走 `TableDelta`；涉及函数列时要接受 `preserve_function_freshness` 失败只记警告这一现实，必要时自己触发一次刷新。把「版本 + 行数 + 必要时差异流」组合起来，agent 才能在写后正确地判断自己看到的是哪个快照。
