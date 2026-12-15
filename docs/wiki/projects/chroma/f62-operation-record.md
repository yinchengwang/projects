---
project: chroma
feature: operation-record
title: OperationRecord 操作语义：五种操作、物化折叠与按分支应用
page_type: feature
schema_version: 2
refs:
  - path: idl/chromadb/proto/chroma.proto
    symbols: [Operation, OperationRecord, UpdateMetadata]
  - path: idl/chromadb/proto/logservice.proto
    symbols: [LogRecord, PushLogsRequest]
  - path: rust/types/src/operation.rs
    symbols: [Operation, MaterializedLogOperation, OperationConversionError]
  - path: rust/segment/src/types.rs
    symbols: [materialize_logs, MaterializedLogRecord, MaterializeLogsResult]
  - path: rust/segment/src/blockfile_record.rs
    symbols: [apply_materialized_log_chunk, construct_and_set_data_record]
---

# OperationRecord 操作语义：五种操作、物化折叠与按分支应用

## 先讲个场景

用户调用 `add([...])`、`update([...])`、`upsert([...])` 或 `delete([...])`，看起来是四种不同的客户端动作，但在 chroma 的服务内部，它们都被削平成同一种东西：一条 `OperationRecord`。这条记录只装四样东西——一个用户给的 id、一个可选的向量、一个可选的元数据更新包、一个 `Operation` 枚举值。它外面再套一层 `log_offset`，就成了 `LogRecord`，被 `PushLogsRequest` 批量推给日志服务。

真正有意思的地方在消费端。worker 从日志里拉到一批 `LogRecord` 后，并不会把每条 `OperationRecord` 直接翻译成一次块文件写入。同一个 id 可能在日志里出现好几次：`add` 之后 `update` 两次再 `delete`，或者 `update` 一个根本不存在的 id。如果逐条执行，前面的向量写进去又改、改完又删，全是白费功夫。chroma 的做法是先把整个日志批次"折叠"成每个 id 的最终状态，再由消费方按最终状态决定动作。

这就是为什么"删除一条记录不需要先读出它原来的向量"能成立：删除操作在折叠阶段就把 final_document、final_embedding、metadata 全部置空，下游只需要拿到 id 与 offset_id 去删三个键。这一页讲清楚这条链——从 proto 里的五个枚举值，到物化引擎里的五种最终操作，再到记录段应用的四个分支。理解了它，WAL3 的位点、段的合拢、查询的时效就都有了一个共同的语义锚点。

## 一句话职责

`OperationRecord` 是用户写入意图的线上表示：用 `Operation` 枚举标记 add/update/upsert/delete/backfill 五种动作，随日志推进；消费方把它折叠成 `MaterializedLogOperation` 的最终状态，再按 AddNew、UpdateExisting、OverwriteExisting、DeleteExisting 四个分支决定往记录段写键、改值还是删键。

## 机制是什么

### 两套枚举：线上动作与最终状态

源码里有两个名字相近但职责完全不同的枚举。`rust/types/src/operation.rs` 里的 `Operation` 有五个变体：`Add`、`Update`、`Upsert`、`Delete`、`BackfillFn`。它对应 proto `enum Operation` 的 `ADD=0`、`UPDATE=1`、`UPSERT=2`、`DELETE=3`、`BACKFILL_FN=4`，通过 `TryFrom<chroma_proto::Operation>` 与 `TryFrom<i32>` 转换，非法值落入 `OperationConversionError::InvalidOperation` 或解码错误。这是"用户想做什么"——一条日志的原始意图。

`MaterializedLogOperation` 也是五个变体，但含义是"折叠后该做什么"：`Initial` 是记录从段里刚读出来、尚未被日志触碰的状态；`AddNew` 是段里不存在、日志里第一次遇到；`OverwriteExisting` 是段里存在、日志先删后加；`UpdateExisting` 是段里存在、日志做了更新或 upsert；`DeleteExisting` 是段里存在、日志要求删掉。注释里写得很直白：一个 id 的日志序列若是 `[Update, Update, Delete]`，最终操作就是 Delete；若是 `[Insert, Update, Update]`，最终是 Insert；所有 Upsert 都会被归约成 Insert 或 Update。线上枚举描述过程，物化枚举描述结果——这是理解整条链的第一把钥匙。

### 用户意图如何被削平

`OperationRecord` 的四个字段里，只有 id 是必填字符串；vector 与 metadata 都是 optional。这个 optional 不是随意的：`update` 可以只改元数据不改向量，`delete` 只需要 id。proto 注释写着 "Represents an operation the user submits"——它是提交态，不是执行态。加上 `LogRecord.log_offset` 之后，日志服务就有了全局有序的位点，消费者按位点推进而不必理解每个客户端动作的语义。

<figure class="wiki-viz" data-viz="chroma-opr-state" data-kind="collection-state" data-title="OperationRecord 折叠后的集合状态"></figure>

### 折叠发生在哪里

`rust/segment/src/types.rs` 的 `materialize_logs` 是折叠入口。它先从记录段读取器里加载日志涉及的已有 id（`load_id_to_data`），建起两张映射：`existing_id_to_materialized` 装段里已有的记录，`new_id_to_materialized` 装日志里新出现的 id。随后逐条扫日志，按 `log_record.record.operation` 分派：Add、Delete、Update、Upsert、BackfillFn 各有自己的状态转移规则。产物是 `MaterializeLogsResult`，它持有折叠后的记录集合，`MaterializeLogsResultIter` 再把它逐条吐给下游。

## 数据结构长什么样

### proto 里的四字段记录

`message OperationRecord` 的字段顺序是：`string id = 1`、`optional Vector vector = 2`、`optional UpdateMetadata metadata = 3`、`Operation operation = 4`。`Vector` 本身带 `dimension`、`bytes vector`、`ScalarEncoding encoding` 三个字段；`UpdateMetadata` 是一个 map，值类型 `UpdateMetadataValue` 用 oneof 承载字符串、整数、浮点、布尔及各自的列表。删除一条记录时，客户端只需填 id 与 operation=DELETE，vector 与 metadata 保持 None——这正是后面"删除不必读向量"的数据基础。

### LogRecord 与批量包装

`idl/chromadb/proto/logservice.proto` 里 `message LogRecord` 只有两个字段：`int64 log_offset = 1` 与 `OperationRecord record = 2`。`PushLogsRequest` 用 `repeated OperationRecord records = 2` 装一批写入，另带可选的 `PushLogsCondition condition = 4` 做乐观并发守卫。`PullLogsResponse` 则是 `repeated LogRecord records`——推的时候是裸记录，拉的时候带位点。这个不对称是有意的：写方不需要知道位点（日志服务分配），读方必须知道位点（合拢进度据此推进）。位点不只是序号，它同时是消费进度的锚：合拢器把已应用的最后一条日志位点写进段的配置，崩溃重启后从该位点继续，既不漏也不重。

### 数据形状的层层加宽

把三层容器摆在一起看会更清楚：`OperationRecord` 是四字段的用户意图，`LogRecord` 给它套上 `log_offset`，`MaterializedLogRecord` 再展开成九字段的最终状态。前两层是线上传输格式，字段少、可序列化；最后一层是内存计算格式，字段多、带 `AtomicU32` 与可选下标，只在合拢期存在。这种"越靠近执行越宽"的形状是刻意设计的：线上格式要省字节、便于跨服务传递，执行格式要带足够多的索引信息以便快速分派。读代码时若把三者混成一个概念，就会误以为日志里存了 final_operation——它没有，final_operation 是合拢时算出来的。

### 物化记录的八字段

`MaterializedLogRecord` 比 `OperationRecord` 胖得多。它持有 `offset_id_exists_in_segment`、`offset_id`（`AtomicU32`）、`user_id_at_log_index`、`final_operation`、`operation_log_index`、`metadata_to_be_merged`、`metadata_to_be_deleted`、`final_document_at_log_index`、`final_embedding_at_log_index`。后两个字段是指向下标的可选索引，而非数据本身——物化阶段只记"最终值在日志的第几条"，真正取值要等 `hydrate()` 把日志与段记录合起来。这种"先记位置、后取值"的设计让折叠阶段不拷贝向量与文档。

`from_log_record` 构造新记录时把 `final_operation` 设为 `AddNew`，同时要求 embedding 必须存在（否则返回 `EmbeddingMaterialization` 错误）；`from_segment_offset_id` 构造段里已有记录时设为 `Initial`。两个构造器把"新"与"旧"分得清清楚楚。

<figure class="wiki-viz" data-viz="chroma-opr-diff" data-kind="state-diff" data-title="删除前后记录段键值的逐项差异"></figure>

###  hydrated 视图

`BorrowedMaterializedLogRecord` 与 `HydratedMaterializedLogRecord` 是两层视图：前者持有对 `MaterializedLogRecord` 与 `Chunk<LogRecord>` 的借用，`get_operation()` 可以不 hydrate 直接看最终操作；后者把文档、向量、元数据都取出来，供真正写段的算子使用。`hydrate()` 需要 `RecordSegmentReaderShard` 才能把段里的旧记录补进来——但 `DeleteExisting` 分支在折叠阶段已经把 final_document 与 final_embedding 的下标置为 None，所以删除路径的 hydrate 不会去取向量。

## 怎么实现的

### Add：新加与覆盖的两条路

`Operation::Add` 分支先查 id 是否已在 `existing_id_to_materialized`。若已在且当前状态是 `DeleteExisting`，说明日志里先删后加：代码把旧记录从映射里取出，复用它的 `offset_id`，用 `from_log_record` 造新记录并把 `offset_id_exists_in_segment` 设回 true、`final_operation` 改成 `OverwriteExisting`。若已在但状态是 Initial、OverwriteExisting 或 UpdateExisting，就当作非法重复 add 跳过；若遇到 AddNew 则直接 panic，因为注释认定"已有记录不可能处于 AddNew 状态"。若 id 完全不在两张映射里，用 `next_offset_id.fetch_add(1, SeqCst)` 分配一个新 offset_id，造出 AddNew 记录放进 new 映射。

### Delete：只标记不取值

`Operation::Delete` 分支是"删除不必读向量"的核心。如果 id 在 new 映射里（说明这条记录是本次批次里刚加的、还没落段），直接从 new 映射移除——连段都不用碰。如果 id 在 existing 映射里，只做状态改写：把 `final_operation` 设为 `DeleteExisting`，`operation_log_index` 设为当前位点，然后把 `final_document_at_log_index`、`final_embedding_at_log_index`、`metadata_to_be_merged`、`metadata_to_be_deleted`、`user_id_at_log_index` 全部置为 None。注意这里没有读取任何向量或文档——因为删除的语义只需要 id 与 offset_id，其他字段被显式抹掉，避免下游误用。

### Update 与 Upsert：按字段合并

`Operation::Update` 先定位记录：优先 existing 映射，找不到再查 new 映射，都没有就忽略。定位后，若状态是 DeleteExisting 就跳过（不能更新已删记录）；若状态是 AddNew 则 panic（已有记录不该是这个状态）。随后 `merge_update_metadata` 把新元数据并进 `metadata_to_be_merged` 与 `metadata_to_be_deleted` 两个集合，若日志里 document/embedding 有值就更新对应的 final 下标。最后把 Initial 升级为 UpdateExisting，其他状态保持不变。`Operation::Upsert` 则按 id 是否存在分流到 Add 或 Update 的规则——注释明确写着"所有 Upsert 都被归约成 Insert 或 Update 作为最终操作"。

### BackfillFn：只置标志

`Operation::BackfillFn` 分支只把 `has_backfill` 置为 true 然后 continue，不参与记录折叠。它是附加函数回填的标记，走的是另一条通路。这个细节说明 `Operation` 枚举里的第五个值并不是"记录的最终状态"，而是一个流程开关——把它和四个 MaterializedLogOperation 混为一谈会读错代码。

### 四个应用分支

`rust/segment/src/blockfile_record.rs` 的 `apply_materialized_log_chunk` 对折叠结果做最终落盘，按 `get_operation()` 分四路：

- `AddNew`：往 `user_id_to_id` 写（用户 id → offset_id）、往 `id_to_user_id` 写反向映射、调 `construct_and_set_data_record` 写完整 DataRecord、更新 `max_new_offset_id`、把 id 插入 bloom filter——一共五件事。
- `UpdateExisting | OverwriteExisting`：offset_id 与用户 id 都不变，只改数据。因为 blockfile 没有"读后写"语义，代码先 `id_to_data.delete` 再 `construct_and_set_data_record` 重新插入。
- `DeleteExisting`：删 `user_id_to_id`、`id_to_user_id`、`id_to_data` 三个键，再 `bloom_filter.mark_deleted()`。全程没有调用 `construct_and_set_data_record`，也没有读 DataRecord 的向量字段。
- `Initial`：直接 panic，注释称"物化日志里不该有 Initial 状态"。

<figure class="wiki-viz" data-viz="chroma-opr-relate" data-kind="graph-relate" data-title="从用户操作到记录段应用的指向关系"></figure>

## 一次操作里数据怎么变

以"先 add 一条记录，再 update 元数据，最后 delete"这个批次为例：

1. **推入**：三次客户端调用各自变成一条 `OperationRecord`，operation 分别是 ADD、UPDATE、DELETE；日志服务给它们分配递增的 `log_offset`，包成 `LogRecord` 存进 WAL3 fragment。
2. **拉取与加载**：worker 按位点拉取这批日志，`materialize_logs` 先从记录段读涉及 id 的旧记录（本例中一开始段里没有，后两次的 id 已在 new 映射里），建好两张映射。
3. **折叠**：ADD 让 id 进入 new 映射，状态 AddNew，向量下标指向第一条日志；UPDATE 找到 new 映射里的记录，合并元数据、更新 document/embedding 下标，状态仍是 AddNew；DELETE 发现 id 在 new 映射里，直接把它从 new 映射移除。最终这张 id 不在任何映射里——合拢结果是"什么都不做"。
4. **应用**：`apply_materialized_log_chunk` 收不到这个 id 的记录，三个 blockfile 一个键都没动，bloom filter 也没变。用户看到的效果是：这批写入最终没有产生任何段变更。

再对比"段里已存在的记录被删除"：第 3 步走的是 existing 映射的 DeleteExisting 改写，第 4 步走删除分支，删三个键并标记 bloom。两种删除路径都不涉及向量读取——前者因为记录还没落段，后者因为折叠阶段已经把向量下标抹成 None。

还有两种组合值得单独走一遍。其一是"段里已有、日志先 update 后 delete"：UPDATE 先把状态从 Initial 升级为 UpdateExisting 并合并元数据，DELETE 随后把它改成 DeleteExisting，把刚合并的元数据与两个 final 下标全部抹掉——中间那次 update 的写入完全被消除。其二是"段里已有、日志先 delete 后 add"：DELETE 把状态置为 DeleteExisting，ADD 见到这个状态就复用原 offset_id 造新记录，改成 OverwriteExisting；最终写段时走"先删 id_to_data、再写新 DataRecord"的路，保留 offset_id 但替换整条数据。这两条路径说明折叠不是简单取最后一条操作，而是带状态的转移机——同样的 add 跟在不同前序操作后面，落点完全不同。

一个值得记住的边界：`Operation::Add` 遇到"段里已有且之前已删"会走 OverwriteExisting，复用原 offset_id 而不是分配新的。这意味着 offset_id 是段内稳定标识，删除再新增同一 id 不会让它漂移。

## 关键取舍

**线上五态、折叠五态，但语义不同。** `Operation` 描述用户动作，`MaterializedLogOperation` 描述合拢结果。把两者统一成一个枚举会让"upsert 归约成 insert/update"这类规则无处安放。代价是两个枚举名字相近，读代码时要看清是哪一个。

**先折叠再应用，而不是逐条执行。** 同一 id 的多次操作只留最终状态，省掉中间态的写入与改写。代价是要为整个批次维护两张映射并加载已有记录，批次越大内存占用越高——这也是为什么 worker 按位点分批拉取而不是一次吞下整个日志。

**删除只记 id 与 offset_id。** final_document、final_embedding、metadata 全部置 None，让删除路径不碰向量列。代价是删除后无法从物化记录恢复原值——但反正语义上也不需要。

**offset_id 复用而非重分配。** 先删后加同一 id 保留原 offset_id，让段内标识稳定。代价是 OverwriteExisting 分支要额外处理"段里存在但状态已删"的组合，代码里因此有多处 panic 守卫不变量。

## 边界与常见误解

- **误解：五种 Operation 就是五种最终写段动作。** 不。`BackfillFn` 只置 `has_backfill` 标志走另一条路；Upsert 会被归约成 Insert 或 Update。真正决定写段动作的是 `MaterializedLogOperation` 的四个分支。
- **误解：删除一条记录要先把它原来的向量读出来。** 不。折叠阶段把 `final_embedding_at_log_index` 与 `final_document_at_log_index` 置为 None，应用阶段只删三个 blockfile 的键并标记 bloom，全程不构造 DataRecord。
- **误解：日志里出现一次 delete 就一定会删段里的东西。** 不。如果 id 只存在于 new 映射（本次批次刚加、还没落段），delete 只是把它从 new 映射移除，段里从未有过这条记录。
- **误解：update 一个不存在的 id 会创建它。** 不。`Operation::Update` 在两张映射里都找不到 id 时直接忽略；要创建得用 Add 或 Upsert。
- **误解：先删后加同一 id 会得到新的 offset_id。** 不。这条路径走 OverwriteExisting，复用 `from_segment_offset_id` 阶段保留的原 offset_id，只把 `offset_id_exists_in_segment` 设回 true。
- **误解：`MaterializedLogRecord.final_operation = Initial` 会被应用到段。** 不。`apply_materialized_log_chunk` 遇到 Initial 直接 panic，注释称这是不变量违例——Initial 只是"从段读出尚未处理"的中间态。
- **误解：PullLogs 返回的是裸 OperationRecord。** 不。`PullLogsResponse.records` 是 `repeated LogRecord`，每条带 `log_offset`；只有 `PushLogsRequest.records` 才是 `repeated OperationRecord`。
- **误解：折叠就是把同一 id 的最后一条 OperationRecord 拿来用。** 不。它是带状态的转移：`delete 后 add` 会落到 OverwriteExisting 并复用原 offset_id，而单纯 `add` 会落到 AddNew 并分配新 offset_id；同样以 add 结尾，前序不同结果不同。
- **误解：update 之后紧接 delete，段里会留下被更新的元数据。** 不。DELETE 分支把 `metadata_to_be_merged` 与两个 final 下标全置 None，UpdateExisting 累积的中间状态被整体抹掉，最终只剩 DeleteExisting。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `idl/chromadb/proto/chroma.proto` | `Operation`、`OperationRecord`、`UpdateMetadata` | 五种操作枚举与四字段提交记录 |
| `idl/chromadb/proto/logservice.proto` | `LogRecord`、`PushLogsRequest` | 带位点的日志包装与批量推入契约 |
| `rust/types/src/operation.rs` | `Operation`、`MaterializedLogOperation`、`OperationConversionError` | 线上/最终两套枚举与转换错误 |
| `rust/segment/src/types.rs` | `materialize_logs`、`MaterializedLogRecord`、`MaterializeLogsResult` | 日志折叠引擎与物化记录结构 |
| `rust/segment/src/blockfile_record.rs` | `apply_materialized_log_chunk`、`construct_and_set_data_record` | 四分支落盘与 DataRecord 构造 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Chroma 日志服务 proto 定义](https://github.com/chroma-core/chroma/blob/main/idl/chromadb/proto/logservice.proto)

## 与主核 / AI 的关系

Chroma 用 `OperationRecord` 把"用户动作"与"段内最终状态"解耦，主核里没有完全等价物：主核的多模态算子是直接对页做增删改，写入意图与执行合一。这里的两段式折叠更接近编译器的中间表示——先把源语言削平成少数几个规范形式，再对规范形式做代码生成。对 agent 工程的启示是：当同一实体可能被多次操作、且操作间可抵消时，先折叠再执行比逐条执行更省、也更容易证明正确性；代价是要显式维护"不变量守卫"（那些 panic 分支），它们把"不该发生的状态"变成可定位的错误而不是静默的坏数据。
