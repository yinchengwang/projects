---
project: lancedb
feature: tabledelta-row-diff-stream
title: TableDelta 版本间行级差异流：两个版本之间到底改了哪些行
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/delta.rs
    symbols: [DeltaRef, TableDelta, from_visible_snapshot, begin_version, end_version, inserted_rows, updated_rows, upserted_rows, deleted_row_ids, list_transactions, resolve_endpoint, read_range_history, row_change_error, row_change_schema, deleted_row_ids_schema, ensure_stable_row_ids]
  - path: rust/lancedb/src/table.rs
    symbols: [delta, DeltaRef, TableDelta]
  - path: python/python/lancedb/table.py
    symbols: [delta, TableDelta, begin_version, end_version, inserted_rows, updated_rows, upserted_rows, deleted_row_ids, list_transactions]
---

# TableDelta 版本间行级差异流：两个版本之间到底改了哪些行

## 先讲个场景

一个下游数仓每小时要把 LanceDB 表里的新数据同步走。最笨的做法是每次把整张表读出来，跟上一小时的快照在本地逐行比对，找出增删改。表只有几万行时这还能忍，一旦涨到几千万行，每小时全量扫描的代价就不可接受了。另一个场景是审计：合规团队要回答「上周五那次发布到底改了哪些行」，而不是拿到一份「表从 v10 变成 v11」的版本号就完事。

LanceDB 为这两种需求提供的入口是 `Table::delta(from_version, to_version)`。它返回一个 `TableDelta` 对象，把两个版本之间的行级变化按类型拆成四路流：`inserted_rows` 给新增行、`updated_rows` 给更新行（不含新插入的）、`upserted_rows` 给新增加更新两路合并、`deleted_row_ids` 只给被删行的 `_rowid`。此外还有 `list_transactions`，列出区间内提交的事务清单，它不需要稳定行标识就能用。所有读取都是流式的，`TableDelta` 在构造时就把两端版本钉住，之后表的版本再往前走、标签再移动，都不会改变这次 delta 比较的对象。

这一页要把三件事讲透：第一，差异流**为什么不物化全表**——它基于 Lance 的版本清单与事务历史，按变更类型产出流，消费端只处理变化的那部分；第二，行级读取的前提是**两端版本都有稳定行标识**，默认建表没有开启，需要显式设置 `new_table_enable_stable_row_ids`；第三，哪些情况会让行级读取直接拒绝——含 `Restore` 的区间、事务历史缺失、版本 0、跨分支标签、倒序区间。底层 Lance 的 `DatasetDelta` 是 git 依赖不在本仓，本页只写到 lancedb 自己实现的端点解析、区间校验、历史读取与流转发交接处，不编造底层差异算法。

<figure class="wiki-viz" data-viz="lancedb-tabledelta-array" data-kind="array-segments" data-title="差异流按变更类型分段的行布局"></figure>

## 一句话职责

`TableDelta` 把两个已钉住版本之间的行级增删改做成四路流式读取（新增、更新、增删合并、删除行号），并额外提供不依赖稳定行标识的事务清单；它在构造时解析并锁定两端版本，对不满足前提的区间直接拒绝而不是返回残缺结果。

## 机制是什么

### 差异是版本区间，不是两个快照的现场比对

`delta(from_version, to_version)` 的语义是一个左开右闭区间 `(begin_version, end_version]`：`from_version` 不含，`to_version` 含。两者都可以是版本号（从 1 开始）或当前分支上的标签；省略 `to_version` 时以句柄当前可见版本为终点——即使句柄处于时间旅行签出状态，也用那个签出的版本。端点在 `TableDelta` 构造那一刻解析完成，所以后续标签移动、表继续写入都不会影响这次 delta：它持有解析后的 `Dataset` 引用，把两端独立钉住。

### 四路行流各有明确边界

`inserted_rows` 产出区间内新增的行；`updated_rows` 产出被更新的行，明确排除新插入的行；`upserted_rows` 是前两路的并集；`deleted_row_ids` 只产出被删除行的 `_rowid` 列，不重建整行。前三路每个批次都带表原有列，外加 `_rowid`、`_row_created_at_version`、`_row_last_updated_at_version` 三个派生列，数值按终点版本读取。删除之所以只给行号，是因为被删行在终点版本已经不存在，无法从终点版本 reconstruct 出它的列值——这是「读终点版本」这条统一规则的直接后果。

### 稳定行标识是行级读取的硬前提

行级差异靠 `_rowid` 把两端版本的同一行对上。默认建表没有开启稳定行标识，`ensure_stable_row_ids` 会检查 `begin` 与 `end` 两个数据集的 `manifest().uses_stable_row_ids()`，任一端为假就报 `InvalidInput`，错误消息里直接给出建表提示：用 `storage_options={"new_table_enable_stable_row_ids": "true"}`。这意味着「能不能用 inserted_rows」不是运行时碰运气，而是建表时就定下的属性。`list_transactions` 是例外——它只读事务历史，不需要行标识。

### 含 Restore 或历史缺失的区间拒绝行级读取

`read_range_history` 逐版本读取 `(begin, end]` 区间的事务记录，做两件事：检测有没有 `Operation::Restore`，统计有多少版本缺事务记录。任何非空区间里只要出现 Restore，或事务记录有缺口，行级四路流都会被 `row_change_error` 拒绝——因为恢复可能把带旧行版本元数据的行重新带回来，而 delta reader 会漏掉这些行；事务缺口则意味着「无法证明这里没有 Restore」。拒绝时错误消息建议用全量重扫重算 checkpoint 并从终点版本重新初始化，或退回 `list_transactions` 查看可用历史。相等端点不触发这个检查——两端相同意味着区间为空，四路流都返回带正确 schema 的空流。

## 数据结构长什么样

### DeltaRef：端点的两种表示

`DeltaRef` 是枚举，两个变体：`Version(u64)` 表示当前分支上持久化的版本号，`Tag(String)` 表示指向当前分支某版本的标签。它实现了 `From<u64>` 与 `From<&str>` / `From<String>`，所以 `delta(1u64, None)` 与 `delta("baseline", None)` 都能直接传。文档明确：标签在**当前分支**上解析，指向其他分支的标签会被拒绝而不是跟着跳到那条分支。这个设计让端点的分支归属在构造期就固定下来。

### TableDelta 持有的九个字段

`TableDelta` 结构体有九个字段，可以分三组。端点组：`begin: Dataset`、`end: Dataset`（解析后的数据集，用来钉住版本并构造 schema）、`begin_version: u64`、`end_version: u64`。差异组：`delta: DatasetDelta`（底层差异对象）、`transactions: Vec<Transaction>`（区间内事务，构造时一次读完）、`row_change_error: Option<String>`（预计算的行级拒绝原因）。Schema 组：`row_schema: SchemaRef` 与 `deleted_schema: SchemaRef`，分别给行流与删除行号流用，即使流为空也要带着它们。`Debug` 实现只显示两个版本号并 `finish_non_exhaustive`，避免把整份数据集打进日志。

### 两个派生 schema 怎么拼出来

`row_change_schema(end)` 从终点版本的 Arrow schema 出发，把 `_rowid`、`_row_created_at_version`、`_row_last_updated_at_version` 三个字段追加到字段列表末尾，并沿用原 schema 的 metadata。`deleted_row_ids_schema` 只含一个 `_rowid` 字段，类型是 `UInt64`。把 schema 从终点版本构造，是因为所有行值都按终点版本读取——调用方拿到空流时也能从 schema 推断出「本来会返回哪些列」。

### 事务清单与行级结论分离

`transactions` 在构造期由 `read_range_history` 一次性读出，存进 `Vec<Transaction>`；`row_change_error` 也在同一次遍历里算好。这样四个行级 reader 共享同一次 Restore/历史检查，不用各自再扫一遍区间——源码注释明确写了这一点。行级 reader 调用 `ensure_row_changes_allowed`，它先看 `row_change_error`（有就直接报 InvalidInput），再走 `ensure_stable_row_ids`。这个顺序让「区间含 Restore」的错误优先于「没开稳定行标识」：先告诉你这个区间本身不可信，再谈行标识。

### Python 侧的同步与异步包装

`python/python/lancedb/table.py` 里 `TableDelta` 类持有 `_inner` 与一个 `AsyncTableDelta(_inner)`，属性 `begin_version`、`end_version` 与六个方法都转发给内层。`inserted_rows()` 等返回的不是 Rust 流，而是 `pa.RecordBatchReader`；异步版本返回 `AsyncRecordBatchReader`。`Table.delta` 的基类实现直接抛 `NotImplementedError`，具体表类型（LanceTable）才实现真正的构造；远端表同样不支持——底层 `BaseTable::delta` 默认返回 `NotSupported`，消息写着「table.delta is only supported on LanceDB Embedded tables」。

<figure class="wiki-viz" data-viz="lancedb-tabledelta-trace" data-kind="trace-path" data-title="从两个版本号到一段差异流的读取轨迹"></figure>

### Python 文档里的操作示例

`Table.delta` 的 docstring 给了一个完整例子：用 `storage_options={"new_table_enable_stable_row_ids": "true"}` 建表，打一个 `baseline` 标签，追加一行后 `delta("baseline")`，对 `inserted_rows().read_all()` 取 `id` 列得到 `[3]`，再对 `list_transactions()` 取每个事务的 `operation` 得到 `['Append']`。这个例子把两件事放在一处演示：行级 reader 看得见新增的具体行，事务清单看得见这次变更的操作类型。它也说明端点可以是标签字符串——`DeltaRef` 的 `From<&str>` 让 `"baseline"` 直接落成一个 `Tag` 变体。

<figure class="wiki-viz" data-viz="lancedb-tabledelta-flow" data-kind="flow-chart" data-title="版本不可比与分片不重叠时的处理分叉"></figure>

## 怎么实现的

### 第一步：表层 delta 只是转发

`Table::delta(from_version, to_version)` 把 `from_version: impl Into<DeltaRef>` 转成 `DeltaRef`，再把可选的 `to_version` 原样转给 `self.inner.delta(...)`。表层不解析端点、不读历史，只做类型转换与转发。真正的工作全在 `TableDelta::from_visible_snapshot` 里。

### 第二步：从当前可见快照解析两端

`from_visible_snapshot(visible, from_version, to_version)` 先调 `resolve_endpoint(visible, from_version, "from_version")` 得到 begin；`to_version` 为 `Some` 时同样解析，为 `None` 时直接用 `visible.clone()`——包括句柄在时间旅行状态时，用的就是那个签出版本。解析过程不改包装器状态，所以调用 delta 前后表句柄的版本与 checkout 状态完全不变。

### 第三步：端点解析的版本与标签两条路

`resolve_endpoint` 先看当前分支名。对 `Version(v)`：版本号 0 直接报 InvalidInput（版本从 1 开始），否则 `visible.checkout_version(v)`；对 `Tag(t)`：先从 `visible.tags().get(&t)` 拿标签内容，检查它指向的版本不为 0，再把标签的分支经 `normalize_branch`（None 与 `"main"` 归一为 None）与当前分支比较，不同就报「tag belongs to branch X but this table is on branch Y」。版本号不存在、标签不存在、数据集不存在等底层错误经 `endpoint_error` 统一映射成带字段名的 `InvalidInput`，让调用方一眼看出是 from_version 还是 to_version 出了问题。

### 第四步：比较版本号并构造底层差异对象

解析出 `begin_version` 与 `end_version` 后，先判断 `begin_version > end_version`：倒序区间报 InvalidInput，消息说 from_version 必须小于等于 to_version。然后用 `DatasetDeltaBuilder::new(end.clone()).with_begin_version(...).with_end_version(...).build()?` 构造底层 `DatasetDelta`。这一步是 lancedb 与 Lance 内核的交接处——构建器怎么按版本区间生成差异在本仓看不到，本页不展开。

### 第五步：一次读完区间历史并预计算拒绝原因

若 `begin_version == end_version`，`transactions` 为空、`row_change_error` 为 None；否则调 `read_range_history(&end, begin, end)`。它按 `(begin+1)..=end` 逐版本调 `end.read_version_transaction(version)`，这里特意走 Lance 的 lineage-aware、绕过缓存的路径，因为同一 URI 在同一会话里被 drop 后重建时，普通 `read_transaction()` 可能返回旧 incarnation 的事务。读到 `Operation::Restore` 就置 `has_restore`，读不到记录就累加 `missing_transactions`。之后 `row_change_error` 按「相等区间 → Restore → 事务缺口」的优先级生成错误文本。

### 第六步：四路行流的门禁与转发

`inserted_rows`、`updated_rows`、`upserted_rows` 都转 `scan_rows(DeltaRowChange::{Inserted,Updated,Upserted})`；`scan_rows` 先看相等端点，是则返回带 `row_schema` 的空流，否则 `ensure_row_changes_allowed()` 通过后分别调 `delta.get_inserted_rows()` / `get_updated_rows()` / `get_upserted_rows()`。`deleted_row_ids` 结构相同，相等端点返回带 `deleted_schema` 的空流，否则调 `delta.get_deleted_row_ids()`。空流由 `empty_stream(schema)` 构造：一个 `stream::empty()` 包进 `RecordBatchStreamAdapter`，再包成 `DatasetRecordBatchStream`——没有批次，但 schema 正确。

### 第七步：两道行级门禁的顺序

`ensure_row_changes_allowed` 先读 `row_change_error`：有值就把它作为 InvalidInput 抛出。没有才调 `ensure_stable_row_ids`，检查两端 `manifest().uses_stable_row_ids()`，不通过就报带建表提示的 InvalidInput。`list_transactions` 完全不走这两道门——它只 `Ok(self.transactions.clone())`，所以即使区间含 Restore、没开稳定行标识、事务有缺口，事务清单依然可读。

### 第八步：Python 侧的版本属性与 reader 形态

Python 的 `TableDelta.begin_version` / `end_version` 属性返回 int，六个方法把 Rust 流包成 `pa.RecordBatchReader` 或 `AsyncRecordBatchReader`。`Table.delta` 的文档明确端点在调用时固定、签出状态不受影响、远端表抛 `NotImplementedError`。这些包装让上层无需接触 Rust 的流类型，但底层约束（稳定行标识、Restore 拒绝）原样透传到 Python 异常消息里。

## 一次操作里数据怎么变

设一张表建表时开了稳定行标识，版本序列如下：v1 建表写入 id=1、2；v2 追加 id=3；v3 更新 id=2 的 value；v4 删除 id=1；v5 误操作后从 v3 恢复。现在要看 v1 到 v4 之间发生了什么。

| 步 | 操作 | 可见版本 | 产出 | 说明 |
|---|---|---|---|---|
| 0 | `delta(1, Some(4))` | 不变 | `TableDelta` 构造 | 两端解析为 v1/v4，历史一次读完 |
| 1 | `inserted_rows()` | v4 | id=3 | 区间内新增的行 |
| 2 | `updated_rows()` | v4 | id=2（新值） | 更新行，不含新插入 |
| 3 | `upserted_rows()` | v4 | id=2、id=3 | 前两路并集 |
| 4 | `deleted_row_ids()` | v4 | `_rowid`(id=1) | 只给行号，不重建行 |
| 5 | `list_transactions()` | v4 | Append/Update/Delete | 不依赖稳定行标识 |

构造 delta 的整个过程中，表句柄的版本与签出状态都没变——`from_visible_snapshot` 明确「not touched」。这是它能安全用于审计的关键：排查问题的人可以拿一份 delta 反复读，而不会被别人的新写入改变比较基准。增量同步的消费端通常先读 `list_transactions` 判断区间里发生了哪类操作，再按需要挑 `upserted_rows` 与 `deleted_row_ids` 两路：前者把新增和更新的行按 `_rowid` 覆盖进下游状态，后者按行号删掉已消失的记录。因为四路流都按终点版本的 schema 产出批次，消费端不必自己拼列或猜类型，逐批 `read_all` 后按主键写回即可。

### 恢复区间为什么被拒绝

若改用 `delta(2, Some(5))`，区间含 v5 的 Restore 操作。`list_transactions()` 仍返回清单，包含那个 Restore；但四路行级 reader 全部报 InvalidInput，消息里带「Restore」与「full rescan / reinitialize」的建议。原因是恢复后的快照可能保留旧的 `_row_created_at_version` 等元数据，delta reader 按行版本元数据判定变更时会漏掉这些行——宁可拒绝，也不给一份看似正确实则残缺的行流。

### 相等端点与空流

`delta(4, Some(4))` 是合法的：`begin_version == end_version`，跳过历史读取，四路 reader 都返回空流，但 schema 与正常情况一致——行流带表列加三个 `_row*` 列，删除流只带 `_rowid`。这让「没有变化」与「不能比较」在类型上分开：前者给空流，后者给错误。

### 没有稳定行标识时的行为

若建表没开 `new_table_enable_stable_row_ids`，`delta(1, Some(4))` 仍能构造，`list_transactions()` 仍能读；但四路行级 reader 报 InvalidInput，提示用 `storage_options={"new_table_enable_stable_row_ids": "true"}` 建表。这是把「能不能做行级比较」在 reader 调用时才判定，而不是在 delta 构造时——让事务审计这条轻量路径不被行标识门槛挡住。

## 关键取舍

### 取舍一：端点在构造时钉住，而不是每次读时解析

好处是 delta 的比较基准稳定，标签移动或表前进都不会让同一份 delta 的前后两次读取结果不同；代价是调用方想比较新区间必须重建 delta。对审计与增量同步来说，「一次定义、反复消费」比「永远跟随最新」更重要。

### 取舍二：行级读取要求稳定行标识，事务清单不要求

好处是把昂贵前提限定在真正需要行级的路径上，轻量审计仍能工作；代价是默认建表不能直接用行级 reader，用户得先知道这个开关。错误消息里直接写出建表参数，把发现成本降到一次调用。

### 取舍三：宁可拒绝 Restore 区间，也不返回可能残缺的行

好处是不会给出「看起来成功但漏行」的危险结果；代价是恢复后的表要做行级同步得先全量重扫重建 checkpoint。对增量同步这种正确性敏感的场景，fail closed 比 fail open 合适。

### 取舍四：删除只给行号，不给整行

好处是删除流极窄，消费端按 `_rowid` 在自己状态里删记录即可，不必从旧版本 reconstruct 行；代价是消费端需要自己保留行的主键或行号映射。这是「按终点版本读」统一规则的必然结果。

## 边界与常见误解

**误解一：以为 `delta` 会改动表句柄的签出状态。** 不会。`from_visible_snapshot` 用传入的可见快照解析端点，不碰包装器，调用前后版本与 checkout 状态完全一致。

**误解二：以为省略 `to_version` 就是「最新版本」。** 是「句柄当前可见版本」——如果句柄签出在旧版本上，终点就是那个旧版本，不是存储里的最新。

**误解三：以为默认建表就能用 `inserted_rows`。** 不能。行级 reader 要求两端都 `uses_stable_row_ids()`，默认建表没开，需要 `storage_options={"new_table_enable_stable_row_ids": "true"}`。

**误解四：以为 `updated_rows` 包含新插入的行。** 不包含。更新与新增是两条独立流，想要并集用 `upserted_rows`。

**误解五：以为 `deleted_row_ids` 能拿到被删行的列值。** 不能。它只返回一列 `_rowid`（UInt64），被删行在终点版本不存在，不做重建。

**误解六：以为区间含 Restore 时整个 delta 都不可用。** 不是。`list_transactions` 仍可读，只有四路行级 reader 被拒绝；拒绝消息给出全量重扫重建 checkpoint 的补救路径。

**误解七：以为 `delta(4, Some(2))` 会自动交换端点。** 不会。倒序区间直接报 InvalidInput，要求 from_version 小于等于 to_version。

**误解八：以为远端表也能用行级 delta。** 不能。`BaseTable::delta` 默认返回 `NotSupported`，Python 基类 `Table.delta` 抛 `NotImplementedError`；这是 Embedded 专属能力。

**误解九：以为事务清单也要求两端版本有稳定行标识。** 不要求。`list_transactions` 直接返回构造时读好的 `Vec<Transaction>`，不经过 `ensure_row_changes_allowed`，所以哪怕建表没开 `new_table_enable_stable_row_ids`，它依然能列出区间里的 Append、Delete、Restore 等操作，只是四路行 reader 会被拒。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/table/delta.rs` | `DeltaRef` / `TableDelta` | 端点表示与行级差异对象 |
| `rust/lancedb/src/table/delta.rs` | `resolve_endpoint` / `read_range_history` | 端点解析与区间历史读取 |
| `rust/lancedb/src/table/delta.rs` | `inserted_rows` / `updated_rows` / `upserted_rows` / `deleted_row_ids` | 四路行级流 |
| `rust/lancedb/src/table/delta.rs` | `ensure_stable_row_ids` / `row_change_error` | 两道行级门禁 |
| `rust/lancedb/src/table.rs` | `delta` | 表层转发入口 |
| `python/python/lancedb/table.py` | `TableDelta` / `AsyncTableDelta` | 同步与异步 reader 包装 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/table/delta.rs` 与 `table.rs`，本页所有符号的出处。
- [LanceDB 文档：表版本与差异](https://docs.lancedb.com/guides/tables/)：`Table.delta` 的用户侧说明与稳定行标识设置。
- [Lance 数据集差异与事务历史](https://github.com/lancedb/lance)：`DatasetDelta` 与事务记录的背景，内核不在本仓。

## 与主核 / AI 的关系

主核用 WAL 与 MVCC 记录行级变更，LanceDB 把「两版之间改了什么」做成按类型分流的只读对象。三条工程启示：

1. **比较基准要可钉住。** agent 做增量同步时先固定起止版本再反复消费，避免别人的新写入改变对比基准，让一次同步任务结果可复现。
2. **昂贵前提只加在需要的路径上。** 行级读取要求稳定行标识，事务审计不需要；给 agent 设计工具时把前提按能力分级，别让轻量查询背上重门槛。
3. **正确性敏感的场景要 fail closed。** 含 Restore 的区间宁可拒绝并给出重扫建议，也不返回可能漏行的结果；自动化流程应把这类拒绝当作显式信号，而不是悄悄吞掉。
