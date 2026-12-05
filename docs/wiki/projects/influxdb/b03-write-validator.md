---
project: influxdb
feature: write-validator
title: 行协议校验的类型状态机与 schema-on-write
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_write/src/write_buffer/validator.rs
    symbols: [WriteValidator, Initialized, LinesParsed, CatalogChangesCommitted, ValidatedLines, v1_parse_lines_and_catalog_updates, commit_catalog_changes, convert_lines_to_buffer]
  - path: influxdb3_catalog/src/catalog/versions/v3/transaction.rs
    symbols: [DatabaseCatalogTransaction, TableTransaction, Prompt, table_or_create, column_or_create, finalize]
---
## 一句话职责

把一段原始行协议变成一个「所有列 id 都已对齐目录、所有新表新列都已提交」的写入批次——它是 InfluxDB 3 的 schema-on-write 落点，也是唯一同时摸目录事务与数据行的模块。

## 机制是什么

`validator.rs` 用一个泛型结构 `WriteValidator<State>` 表达三阶段生命周期，`State` 是类型状态的载体，字段本身在三个阶段里都不一样：

- `Initialized` 只持有 `catalog` 与 `txn: DatabaseCatalogTransaction`——此时还没有解析任何一行，但目录事务已经开好了。`initialize(db_name, catalog)` 里 `catalog.begin(...)` 之后立刻检查 `txn.db_schema().deleted`，软删的库直接返回 `Error::DatabaseDeleted`：**写入的第一道门是库是否还活着**，在解析之前就拦住。
- `LinesParsed` 持有 `catalog`、`txn`、`lines: Vec<QualifiedLine>`、`bytes: u64`、`errors: Vec<WriteLineError>`。这个阶段的语义是「行已经解析完、目录变更只落在事务副本里、还没提交」。注释特意强调：「This does not apply the changes to the catalog, it only modifies the database copy that is held on the catalog transaction.」
- `CatalogChangesCommitted` 只剩 `catalog_sequence`、`db_id`、`db_name`、`lines`、`bytes`、`errors`——事务没了，它已经被提交，序列号固定下来了。

三阶段之间的合法迁移只有两条，由 impl 块的结构强制：`v1_parse_lines_and_catalog_updates` 只能从 `Initialized` 出发返回 `LinesParsed`；`commit_catalog_changes` 只能从 `LinesParsed` 出发返回 `CatalogChangesCommitted`。**没有「解析完忘了提交就往下走」的路径**，因为下一阶段的函数根本没在 `LinesParsed` 上实现。

解析阶段逐行走 `parse_lines(lp)`。每行先做两件事：解析失败就构造 `WriteLineError`，其中 `original_line` 是从 `lp_lines.next().unwrap()` 取原文、`line_number` 是 `line_idx + 1`、`error_message` 是解析器给的字符串；解析成功则调 `validate_and_qualify_v1_line`，把 `ParsedLine` 转成 `QualifiedLine`——「qualified」的含义是每个 tag / field 已经换成了 `ColumnId`，时间戳已经按 `precision` 归一化。

`QualifiedLine` 里字段已经不再是字符串名字，而是 `Row { fields: Vec<Field> }` 加上归一化的 `time`。这一步的产物 `Vec<Row>` 就是 WAL 里 `TableChunks` 的内容——也就是说**目录 id 在写入 WAL 之前就已经确定**，WAL 里存的是 id 而不是名字，这让恢复时不依赖「按名字重新解析 schema」。

提交阶段 `commit_catalog_changes` 把事务交给目录，拿回 `Prompt<CatalogSequenceNumber>`。`Prompt` 只有两种结果：`Success(sequence)` 或 `Retry`。Retry 的语义写在 `transaction.rs` 的模块注释里：「On `Prompt::Retry`, the caller rebuilds the transaction against the refreshed catalog state — records accumulated in a transaction may no longer be valid after another writer has advanced the catalog.」**事务对象不能复用**，必须重新开一个再从行协议重放。

最后一步 `convert_lines_to_buffer`（或测试用的 `ignore_catalog_changes_and_convert_lines_to_buffer`）把 `QualifiedLine` 列表转成 `WriteBatch`，赋上 `catalog_sequence`、`database_id`、`database_name`、按 `TableId` 分组的 `TableChunks`，以及整批的 `min_time_ns` / `max_time_ns`。`ValidatedLines` 的 `From` 实现就是这条转换的落点。

目录事务侧的 API 都是「取或建」语义：`table_or_create(name)` 返回 `TableId`，`table_tx_or_create(name)` 返回 `&mut TableTransaction`，`column_or_create(...)` 在表事务里拿列 id。`DatabaseCatalogTransaction` 还带了一批上限参数（表数、每表列数、tag 列数、field family 限制），它们在构造时从 `CatalogLimiter` 取一次快照，`check_write_column_limits` 在提交前校验——**限额检查发生在事务内而不是目录全局**，所以一次写入内部不会自我打架。

## 怎么实现的

关键在于「事务是乐观并发 + 类型状态强制顺序」这两件事的组合。`DatabaseCatalogTransaction::new(...)` 生成时记录 `sequence_at_begin`；`finalize()` 把它折成 `CatalogTransaction { sequence_at_begin, records }`；提交时 `commit_transaction` 在 `write_permit` 互斥锁内比对 `*permit != sequence_at_begin`，不等就返回 `Prompt::Retry(())`。这条判断是整个 schema-on-write 的并发正确性来源：两个写入者同时想建同一张表，只有一个能通过序列号检查，另一个拿 Retry 重来，重来时表已存在，`table_or_create` 直接返回已有 id。

`check_batch_against_committed(records, committed)` 是第二道校验：它把事务里的 records 与「已提交的 feature level」比对。不通过时并不立刻失败，而是先 `catch_up_from(next_seq)` 追平日志，如果追平后序列号变了（说明别人抢先提交了），返回 `Prompt::Retry`；如果序列号没变（说明是本事务自身不合法），返回错误。注释称之为「Same catch-up-then-recheck as `update`, but signal `Prompt::Retry` instead of looping so the caller re-runs its domain logic」——**「重试」与「报错」的分界线是：有没有并发对手**。

错误累积是另一处设计。`accept_partial` 参数决定部分行失败时是否继续：为真则把失败行记进 `errors` 并继续解析后续行，为假则立刻整体失败。`errors` 与 `bytes` 一路带到 `CatalogChangesCommitted`，最终由 `BufferedWriteRequest` 返回给 HTTP 层做响应统计。这意味着「部分成功」是**在目录提交之前**就决定的：只要目录变更提交成功，合法行就一定会被写入；失败行只影响返回值。

`WriteBatch` 的构造要求时间跨度一致：`min_time_ns` / `max_time_ns` 来自所有行的归一化时间戳，它们会被 WAL 用来填 `WalContents` 的时间跨度，再被 `SnapshotTracker` 用来算 `WalPeriod` 的 `min_time` / `max_time`。**一行的时间戳错了，会污染整个期间的水位**，进而影响快照切段——这就是为什么时间戳归一化必须在校验阶段完成、且精度参数必须显式传入而不是猜。

索引结构上还有一处细节：`LinesParsed` 与 `CatalogChangesCommitted` 都实现了 `to_rows()`，注释写「This is useful for testing when you need to use the write validator to parse line protocol and get the raw row data for the WAL」——测试可以直接拿行而不必造出整个 WAL，这让校验逻辑可以被单测覆盖。

## 关键取舍

**源码事实：** `WriteValidator<State>` 的三个状态类型与它们各自的函数 impl 块（`Initialized` → `LinesParsed` → `CatalogChangesCommitted`）；`initialize` 里 `if txn.db_schema().deleted { return Err(Error::DatabaseDeleted(...)) }`；`v1_parse_lines_and_catalog_updates` 的「This does not apply the changes to the catalog, it only modifies the database copy」；`transaction.rs` 模块注释的「On `Prompt::Retry`, the caller rebuilds the transaction against the refreshed catalog state」；`commit_transaction` 里 `if *permit != sequence_at_begin { return Ok(Prompt::Retry(())) }`；`check_batch_against_committed` 的「catch-up-then-recheck」注释；`accept_partial` 与 `errors: Vec<WriteLineError>` 的部分成功语义；`to_rows` 的测试用途注释。

**架构推论：**

- **类型状态机是免费的文档**：三阶段各自的字段不同，编译期就杜绝了「拿未提交的事务去构造写入批次」。用运行时 flag 做同样的事，得靠 code review 保证顺序。
- **schema-on-write 而非 schema-on-read** 是整个存储布局的前提：列 id 在写入时固化，Parquet 文件的 schema 可以直接来自目录，查询侧不需要「把名字映射成位置」的猜测。
- **乐观并发 + 重试而不是加锁**：写入路径上常见的是「多张表、多列同时新建」，用全局写锁会把所有新 schema 的写入串行化；序列号比对的代价是一次失败的解析重放。
- **部分成功必须在目录提交前定稿**：一旦目录写下去，合法行就必然进 WAL，无法在事后撤回。

**而有一处主核明显更强：** 主核 `engine/db/src/catalog/catalog.c` 与 `catalog_write.c` 的 DDL 走的是**带锁的两阶段提交 + 系统表快照**：目录变更本身是事务的一部分，可以和其他表的 DML 在同一个事务里提交或回滚，且目录读取走 MVCC 可见性判断。InfluxDB 3 的目录事务只能包住**目录变更**，一旦提交就与数据写入脱钩——数据批次只是记下 `catalog_sequence`，如果后续 WAL 写入失败，目录里已经存在这张表/这一列，但没有任何行。主核可以用「回滚整个事务」避免这种中间态，InfluxDB 3 只能靠「空表是合法的」来消化。这是对象存储 + 单写者的设计换来的简化：没有分布式事务，就必须允许「目录先于数据」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_write/src/write_buffer/validator.rs` | `WriteValidator` | 以类型状态参数化的三阶段校验器 |
| `influxdb3_write/src/write_buffer/validator.rs` | `Initialized` | 已开目录事务、尚未解析任何行 |
| `influxdb3_write/src/write_buffer/validator.rs` | `LinesParsed` | 行已解析、目录变更只在事务副本里 |
| `influxdb3_write/src/write_buffer/validator.rs` | `CatalogChangesCommitted` | 目录已提交、序列号固定 |
| `influxdb3_write/src/write_buffer/validator.rs` | `ValidatedLines` | 可转成 `WriteBatch` 的最终形态 |
| `influxdb3_write/src/write_buffer/validator.rs` | `v1_parse_lines_and_catalog_updates` | 逐行解析、归一化、登记新表新列 |
| `influxdb3_write/src/write_buffer/validator.rs` | `commit_catalog_changes` | 提交目录事务并拿回 `Prompt` |
| `influxdb3_write/src/write_buffer/validator.rs` | `convert_lines_to_buffer` | 把限定行转成 WAL 可用的 `WriteBatch` |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `DatabaseCatalogTransaction` | 单库视图 + 表事务累加器 |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `TableTransaction` | 单表的列级「取或建」 |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `table_or_create` / `column_or_create` | schema-on-write 的取或建入口 |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `finalize` | 把库事务折成可提交的 `CatalogTransaction` |
| `influxdb3_catalog/src/catalog/versions/v3/transaction.rs` | `Prompt` | `Success(sequence)` 与 `Retry` 两态提交结果 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [InfluxDB 行协议参考](https://docs.influxdata.com/influxdb3/core/reference/syntax/line-protocol/)
- [InfluxDB 3 Core 的 schema 与表管理文档](https://docs.influxdata.com/influxdb3/core/admin/create-database/)
- [Rust 类型状态模式的官方 API 设计建议](https://rust-lang.github.io/api-guidelines/type-safety.html)
- [InfluxDB 3 Core 的写入 API 文档](https://docs.influxdata.com/influxdb3/core/write-data/developer-tools/api/)

## 与主核 / AI 的关系

主核 `engine/db/` 的写入路径是 **parse → plan → execute → 事务提交** 四段，InfluxDB 3 是 **parse+qualify → 目录提交 → 批次入 WAL** 三段。差别不在段数，而在「目录变更与数据变更是否同生共死」。

**其一，目录变更的事务边界。** 主核 `engine/db/src/txn/` 让 DDL 与 DML 共享同一个 xid，提交是原子的、回滚是完整的；InfluxDB 3 的 `commit_catalog_changes` 一旦返回 `Success`，表与列就永久存在，后续 WAL 写入失败只会留下空表。工程含义：**在单写者、对象存储的模型里，「目录先于数据」是可接受的**，因为空表不产生额外成本；在有并发读者与回滚需求的内核里，这种中间态是不可接受的。

**其二，并发冲突的处置。** 主核靠锁与 MVCC 让冲突等待或回滚；InfluxDB 3 靠 `sequence_at_begin` 比对让冲突**重做整个解析**。重做的代价与批次大小成正比，收益是无锁——这个取舍只在「批次不大、冲突不频繁」时成立，而 InfluxDB 的批次正是被 `max_write_buffer_size` 限住的。

**其三，id 何时固化。** InfluxDB 3 在解析阶段就把名字换成 `ColumnId`，WAL 里存 id；主核在执行阶段把元组写进页时才有确定的物理位置。前者让恢复不依赖 schema 名字解析，后者让 schema 变更可以只改元数据不动数据。

**其四，部分成功的语义。** InfluxDB 3 的 `accept_partial` 把失败行收集起来继续，最终在响应里回报；主核的 `db_stmt.c` 通常是「一条语句一个事务」，部分成功要靠应用层拆语句。前者的吞吐更好，后者的语义更简单。

对 agent 工程的启示：**一，用类型状态表达顺序约束**，三个阶段各自的字段不同，比注释里的「必须先 commit 再 convert」可靠得多。**二，把「重试」与「报错」的判别条件写成显式规则**，「有没有并发对手」这一条让 `Prompt::Retry` 与 `Err` 不再靠感觉区分。**三，把校验与提交分成两次网络/IO 往返之前，先想清楚中间态可不可接受**——InfluxDB 3 接受了「空表」，所以它的提交流程可以简单一倍。**四，部分成功必须在一开始就决定**，`accept_partial` 是入口参数而不是返回值推断出来的。**五，测试接口要能绕过重流程**，`to_rows()` 让校验逻辑可以脱离 WAL 与对象存储被单测。
