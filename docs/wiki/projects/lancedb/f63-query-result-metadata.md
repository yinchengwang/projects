---
project: lancedb
feature: query-result-metadata
title: QueryResult 与延迟元数据
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/query_result.py
    symbols: [TotalHits, QueryMetadata, AsyncQueryResult, QueryResult, _track_total_hits, __anext__, __next__, metadata, finish, close]
  - path: python/src/query_result.rs
    symbols: [NativeQueryResult, execute_with_metadata, next_batch, total_hits, close]
  - path: rust/lancedb/src/query.rs
    symbols: [ExecutableQuery, QueryMetadata, TrackTotalHits, MetadataRequest]
  - path: rust/lancedb/src/query/metadata.rs
    symbols: [QueryResult, MetadataHandle, MetadataAccessError, metadata, close, poll_next, finish]
  - path: rust/lancedb/src/query/metadata_reader.rs
    symbols: [QueryResultReader, next, close, metadata]
  - path: python/python/lancedb/query.py
    symbols: [_track_total_hits, _result_tracking, _validate_result_scan, to_result]
  - path: python/python/tests/test_query.py
    symbols: [test_async_query_result_metadata, test_query_result_sync_fts_empty_page, test_query_result_sync_reranked_fts_empty_page, test_query_result_plain_scan_row_address, test_query_result_off_preserves_pull_reader, test_query_result_cap_boundaries]
  - path: python/python/tests/test_remote_db.py
    symbols: [test_query_result_close_interrupts_pending_read, test_query_result_rejects_enterprise_counts_without_requests]
---

# QueryResult 与延迟元数据

## 先讲个场景

分页界面要马上显示第一页十条结果，同时希望页脚在查询完成时给出“共匹配多少行”。如果一开始就取得所有结果，十条的快速展示又和整表汇总绑在一起；如果根据当前页的行数猜测总数，哪怕每条都能显示，页数也会错。`to_result` 采用另一个次序：每次只取一个批次，等读完这次执行，再交出这轮终态。最早的调用方拿到的是结果句柄，不是已经提示的最终页脚。

例如用 `with query.to_result(track_total_hits=True) as result:` 进入同步管理器，从 `result.batches` 或 `result` 一页页取；异步同理，但要 `await query.to_result(...)` 才取得 `AsyncQueryResult`。行已取得、本轮结束、计数就绪各有区别。读到某些行之后，`metadata()` 也只是读当前记录，并不会自动替你把剩余数据消费掉。

若调用者只等待下一批、而不是处理完整结果，最后一页能否在内存或网络上已到达并不代表总数已经向外发布。先得到结果的人应知道这个句柄只有一次执行的生命周期。需要提前结束就显式关闭并处理取消，不要继续用页脚显示的值决定整个任务是否成功。

<figure class="wiki-viz" data-viz="lancedb-result-data-meta-sequence" data-kind="sequence-diagram" data-title="取数据与取元数据：读一页不等于读到本轮结尾"></figure>

## 一句话职责

`QueryResult` 和 `AsyncQueryResult` 分别给同步、异步调用者提供单次执行的结果句柄，兼容批次流以及能单独取得总数的原生结果。读完流后，句柄发布 `QueryMetadata`；`total_hits` 是附带的 `TotalHits` 值及比较关系，而不是另一个用于翻页的 API。`MetadataPending` 表示本轮完成尚未被观察，`MetadataCancelled` 表示提前关闭按取消处理；不应与“执行正常完成但未请求总数”混淆，后者的 `total_hits` 为 `None`。

## 机制是什么

### 结果句柄和数据来源分开

`AsyncQueryResult` 的 `_native` 是绑定，`_legacy` 是可回退到的异步 reader；原生路径通常持有前者，某些不支持同级元数据的路线只保留后者。它用 `_metadata`、`_failure`、`_reading` 记录 Python 可见状态。同步 `QueryResult._result` 可能是 `AsyncQueryResult` 或 Arrow `RecordBatchReader`，自身还有元数据、失败字段。因为内部来源不同，同一页面对象不代表每种路线都已具备原生独立计数。

`track_total_hits` 有三种请求含义：默认 `False` 不跟踪；`True` 要精确值；正整数 `2` 是上限，不是努力程度的任意正整数。计数对应的单位是满足查询条件的可见不同行，且在本轮分页偏移及每批上限之前；不是本批行数，更不是执行过程中的当前已返回行数。上限可以让最终 `relation` 为 `"gte"`，通常在达到门槛后不必再为精确值付出工作。

### `to_result` 返回不代表所有前置准备都可忽略

调用 `to_result` 会校验跟踪值、查询路线和后端。`True` 或正数在远端表会被直接拒绝，原因是远端可能先拉 schema；直接拒绝可保持“不获取计数就别发一个隐性探测”的可预期性。普通与某些排序路线也会在创建结果前拒绝，而不把不可跟踪的请求当作空元数据成功返回。原生 `execute_with_metadata` 若缺少能力仍可返回不支持的错误。自己的 API 应尽早分辨这类拒绝，别延迟告诉调用者总数方案本身不成立。

### 读取是拉驱动，最后的状态并非另一份独立查询

`__anext__` 请求下一批，只有原生 `next_batch` 返回 `None` 才读取 `total_hits()`。不能在最后一批到了就认定结束，还要看下一次拉取返回法定结束。原生 `QueryResultReader` 把 `QueryResult` 放在可中止包装内并持独立 `MetadataHandle`；真实工作进度和最后一条元数据可以通过不同对象看到。Python 只在观察到终态后填入 `_metadata`，因此在最后一次批次与确认 EOF 之间存在正常的待定窗口。

### 取消、正常结束与失败保留自己的结果

`metadata()` 不标 async，也不是会睡一会儿再返回总数的方法。它在没有终态时抛 `MetadataPending`；此前已经记下失败，则重抛该失败，哪怕关闭也可能保留它。若关闭尚未完成的读取，就记 `MetadataCancelled`。`finish()` 才把余下批次真正取完并返回终态。对于没有原生元数据的回退 reader，读取结束仅把 `total_hits` 记成 `None`，并不自动调用表级 `count_rows` 补出一个精确值。列表页需要总数时若返回空元数据，应明确显示未提供，而非把它当零行。

### 这条结果路径既有本地，也有 Python 回退

同步 `LanceQueryBuilder.to_result` 若已判定是混合或有 Python 重排，会在 `track=True` 时早拒绝；不追踪时按对应实现创建 reader 包装。`AsyncQueryBase.to_result` 的混合/重排分支若没给追踪参数，返回 `AsyncQueryResult(None, await self.to_batches())`；并非把从 `to_arrow` 汇总成的表重新包装成真的可取消流。FTS 或重排可能本来就要取得全部候选，不能由接口名字推断网络一直只在逐批流动。`to_result` 不将调用结果统一承诺为原生 `QueryResult`。

## 数据结构长什么样

`TotalHits` 是冻结的 dataclass，有 `value: int` 和 `relation: Literal["eq", "gte"]`。`gte` 不是“至少有人返回了行”，而是计数达到上限的查询承诺。`QueryMetadata` 也是冻结 dataclass，只有 `total_hits: TotalHits | None`。这类不可变结果对象适合把页脚状态传给视图，不会因后续变更构建器而改变旧结论。它不是所有查询计划的全部元数据，也不包含打分明细、i/o 预算或访问历史。

这两个对象属于 Python 返回值，与查询返回的记录批次不同层。它们的字面量很少，只表达本次执行请求附带的终态，不携带结果正文、表快照或运行上下文。知道结果结束时没有请求总数，就返回整体空元数据，不能虚构一个数字。即使读过哪些批、每批有几行已被记录下来，也未改变这一约定；它不改写已经交出的数组，后续页脚不能把展示行数自动反推成查询总数。

`AsyncQueryResult._metadata` 初始为 `None`，这里的 `None` 表示 Python 尚未观察到本轮终止。元数据最终也可以为 `None`，但要在 `_metadata` 被赋予 `QueryMetadata(...)` 后才会发生。`_failure` 保存完成之前的失败或取消标记，`_reading` 挡住并行重入同一批次拉取。`finish()` 返回 `QueryMetadata`，空批不算结束；`close()` 清理来源和取消未完成读取，同时保住已有成功或已有具体失败。

原生 `MetadataHandle` 是 `Arc<OnceLock<Result<QueryMetadata, MetadataAccessError>>>`。第一次填充可以成功、失败或取消；后续观察复用同一个公开结果。`QueryResult` 有可消费 `batches`、输出 `schema`、`completion`、可选 `core_metadata`、`timeout` 与 `deadline`。`QueryResultReader` 有 `stream: Mutex<Option<Abortable<QueryResult>>>`、可发取消的 `abort` 与 `metadata`。因此“持有句柄”和“拥有生产者”分开：原生测试验证保留元数据句柄不会阻止已完成或已中止的执行释放资源；保留方法引用也不必然让扫描器一直活着。

`RecordBatchReader` 回退不另建独立总数：包装的 `_result` 是旧 reader，Python 层另设 `_metadata` 和 `_failure`。它与 AsyncQueryResult 的字段相似，却有不同默认值。后者每步拉原生要从外部等待结果，前者逐批同步取 Arrow；一旦收到停止异常，只把总数填成空结果并立刻关闭 reader。这里的“空”不是数据为零：若读过五批以后才到流尾，已经交出的五批仍存在，标签只表示没有附上计数。

<figure class="wiki-viz" data-viz="lancedb-result-lifecycle-fork" data-kind="flow-chart" data-title="读取、结束与取消：结果句柄的终态"></figure>

还需要分清“读到空批”与“没有任何下一批”。空批仍是一个已被交出的批次，可以按表格结构合并；原生返回空槽位才表示流结束。两层读取器会把前者传出，是否证明总数已经就绪取决于其发布路径，不能单看行数为零。生产者交出的批和描述已结束的完成标记应分别处理，业务只要记住前者不能代替后者，信息就不会在包装过程中丢失。

## 怎么实现的

### 一、入口先检查请求，再决定能否走原生元数据

`query_result.py` 中的 `_track_total_hits` 把布尔与整数区分：布尔 `True` 表示要求精确值，返回 `(True, None)`；`False` 对应不追踪。整数要在 `1` 与 `2**64-1` 之间。`0`、负数、浮点或字符串、等于上界的 `2**64` 等都不能作为有效上限。`_result_tracking` 还检查表是否属于远端，要追踪就抛 `UnsupportedMetadata`。这与“选项拼错后悄悄当默认”不同，前者拒绝，后者不提供所列元数据。

`_validate_result_scan` 检查 Python 结果的形状：带 fragments 或 fragment_ids 选择均抛 `UnsupportedMetadata`；`with_row_address` 只有在普通 Embedded 扫描这类允许的情形用它。测试在无追踪选项时也验证服务器不接受、路由不支持时早拒绝。这里的依据包括原生模型、重排器、企业后端及 namespace 路由，具体方法中先作这些检验，再决定构造原生结果还是 reader 回退。

### 二、Python 的上层包装保留特有的读取顺序

`AsyncQueryBase.to_result` 把正整数的上限传给原生 `execute_with_metadata`。原生路径在 `query_result.rs` 里构造 `MetadataRequest` 并映射三种 `TrackTotalHits` 模式，调用源查询的 `execute_with_metadata`，成功得到 `QueryResultReader`。Python 的 `AsyncQueryResult` 还要等下一次正常 `next_batch` 返回 `None`，然后才把 `total_hits()` 的结果转成其对象。它不通过 Python 层的每批计数累计冒充准确总数，原生层返回哪个关系就接受哪个。

回退分支不会因为存在一个较早的 reader 就提供总数：末尾 `hits = None` 时最终是 `QueryMetadata(None)`。某些请求会调用 `to_batches`，例如混合 Python 重排路线。同步 `LanceQueryBuilder.to_result` 之所以也能返回统一形状在外层的结果，是因为它从已有构建器分配相应实现，再将句柄包到 `QueryResult`。实现存在异步转回同步的环节，但这不是说异步结果类是所有分支同一套算法。

### 三、原生执行包装把读取推进及取消分开

`QueryResultReader` 使用 `tokio::sync::Mutex<Option<Abortable<QueryResult>>>`。`next()` 先拿锁、从槽位取走执行包装，再对 `stream.next()` 等待。若下一批存在，包装放回槽位；没有下一批，包装不再放回。这样 replace-without-return 可以释放已完成的流，锁控制对新批次的重入；Python 的 `_reading` 是额外的调用层防重入。直接取消 Python 层等待未必等同于把执行器的引用都结束，原生这层有自己关闭生产者与取消登记。

`QueryResultReader.close()` 调 `abort.abort()` 再拿锁清槽。`QueryResultReader.metadata()` 不推进流，只看 `metadata` 句柄；这就是为什么只查询是否完成，不能用反方向替代再次拉批次。底层的 `MetadataHandle` 是独立只读视图，一旦 `OnceLock` 写入终态，被读走的结论不会随新读取而倒退。

### 四、底层流用实际 EOF 发布元数据与失败

`QueryResult` 的 `poll_next` 先检查是否已取消；若配置截止时间，则到点会 `fail(Error::Timeout { ... })`。有批次直接交出去，有错误就记录共享的失败再关闭。收到 `None` 时才从句柄读取底层元数据：Embedded 的分支把超时、最大批次等外围配置与底层选项连接起来；普通 `from_batches` 路径没有 `core_metadata`，终态可只有默认元数据而不伪造计数。填充成功后才结束。原生 `finish` 将消费整个结果，未完成的错误不被当作成功后读取元数据。

`MetadataAccessError` 分 `Pending`、`Cancelled`、`Failed(Arc<Error>)`。`QueryResult.close()` 清批次、底层元数据与截止时间，再尝试把 `Cancelled` 写入共享结果；`OnceLock.set` 不覆盖已有成功或具体失败。Python `close()` 同样只是在尚无结束/失败时写 `MetadataCancelled`，然后等待原生关闭、清掉 legacy。因此正常记完结果再关闭，不会把旧成功篡改成取消；中途有关键失败再关闭，也不应把失败改成宽泛的取消。

### 五、`to_result` 与 `to_batches` 有时共享后备，但不是同一种对象

`to_batches` 返回读取器，消费到末尾会足量停止，不保证同时获得命中总数。`to_result` 交出带终态观察的单次结果：调用 `metadata()` 不能催生产者走完；需要最终数可以正向驱动到 EOF 或使用 `finish()`。两者对实际读取都有推进特性。`finish` 会消费所有剩余批次；业务只要总数而不要行时也不能假定数据库不会为确认此项终点继续扫描，标题“过滤后不同的行数”不等于“已经加载所有正文”。

同步 `QueryResult` 会把内部异步结果逐批经 `LOOP.run` 消费，并转换停止异常；纯 `RecordBatchReader` 分支逐批 `next`，停止时才填 `QueryMetadata(None)`。其 `metadata()` 对异步来源直接转发；旧来源则先检查失败、再看是否空，故两个来源的待定状态有共同语义。`close()` 对旧 reader 会提前标记取消再关闭；原生分支交给 AsyncQueryResult。同步上下文管理器退出总调用关闭，不把仍在未完成状态下读到的行数当总算完成。

### 六、部分结果有意义，但元数据可能是代表性错误

`test_remote_db.py` 模拟流的最后八字节丢失：第一页返回正常，下一批再读抛出 `ResponseInterruptedError`，随后 `metadata()` 也抛同一个具体失败，错误还保留请求标识、已读批数与行数。因而不能说读到一部分就可以数它的行数当终态。另一个测试先用独立等待释放人工放慢服务端，再把第一次读取交给线程或任务，第二次读取会被拒绝；关闭之后挂起中的读取和 `metadata()` 都应失败于取消。它描述的是关闭调用对所持读取的路径，不把远端计算本身承诺为立即终止。

### 七、必须理解 `limit`、空页和回退的具体差异

`to_result` 的计数发生在分页之前。测试用 `where("id >= 2")`、`select(["id"])`、稳定行地址、`offset(1).limit(1)` 等组合，返回的实际行是一行，但 `track_total_hits=True` 可得到三行，阈值 `2` 可得到 `"gte"`。求总数的不是 Python 对已收到的批次做 `sum(num_rows)`。浮点等非法选项应报错。测试中某条路径被拒绝，不应自动推论成整个结果接口没有计数。

空页也有两种情况。对普通原生查询 `.limit(0)`，先得到空迭代，但元数据仍待确认；观察到 EOF 才发布符合条件的计数，所以同步迭代后可以立即读取而无需等一个实际数据批。而 FTS 历史终端将 `limit(0)` 当作不清零的设置，测试要求 `to_result` 保留“明确指定零”的空页含义。本地 `to_result` 在 FTS 路径复制短生命对象供执行，不抹掉旧构建器在普通终端上的含义。重排 FTS 的另一测试要求空页候选与最终一次排名处理相符，事后仍可复用旧终端，不通过一切结果 API 共用一个猴子补丁来回避差异。

### 八、将观测与责任分开，而不是包装一个大结果

`QueryResult.finish` 完成之后，公开的只读元数据与普通返回对象可独立使用；内部是否继续持有 producer 不再是页面调用者的调度方法。原生 `MetadataHandle` 的说明把这一影响写得很明确：持有这个句柄不应替扫描器续命。测试通过仍被保留的 reader 对照，验证等待中的读取被关闭、被丢弃后终态是 Cancelled。这一分工让观察者可以可靠读结论，不必为了看页脚而在内部进行第二次扫描或重复保持数据缓冲。

没有对应汇总能力时也不能假装已经检测到全部匹配数。上游路线可在 Python 的 `_result_tracking` 直接拒绝，或在原生 `execute_with_metadata` 返回不支持。两者都在结果入口构造前避免结构性承诺；API 使用方应提前显示该路线“只返回数据、不提供总数”，而不是看到总量待定直到取消后再换一种解释。对于可容纳源流的回退路径，该能力明示为无附加计数，而非伪装总量为零。

## 一次操作里数据怎么变

假设普通表里有四条符合条件的记录，调用者要一页一条并求准确总数。`query.limit(1).to_result(track_total_hits=True)` 成功后，句柄没有交出已收集的列表。首轮消费得到一条后，无论业务继续显示这一行还是暂时停止，都不会自动宣布“总数已经取得”。中间尝试 `metadata()` 收到待定错误；这是因为还没有读到法定流结束，不是总数为零。数据可以被业务逐批消费，但每批的上限与偏置只影响本轮的交付页。

再拉取直到原生最后一次拉取返回“没有下一批”；如果该拉取成功，Python 包装把原生报告里的总数和关系建成冻结对象。此后的 `metadata().total_hits` 可读且不会自动随别人改查询而变。对原结果继续迭代不会再有新批次，也不会重新打开表。某些无原生计数的回退在执行也结束时发布 `QueryMetadata(None)`。要结束而不再逐批处理时可 `finish()`；业务可以忽略返回的 `QueryMetadata`，但不能假定没有实际扫描。
用户看到的总数更新与读取循环结束之间也要核对状态。原生若先交页、后完成计数，界面不能因为最后一批已经渲染就擅自写出精确计数；若正常完成后是下界，界面同样不能把至少这么多改写为恰好这么多。若要一次完成，调用 finish 并消费返回的终态更直接；若要边取边处理，则依结果自然结束。
本轮终止与释放阶段也要区分。正常读取结束时，底层会释放或关闭已经用尽的结果资源，公开终态已经写入，所以再次调用关闭不会让成功修订为取消。服务读出一批后先做模型解码、写文件或更新页面，再回来继续拉取；这段时间其余任务可以使用自己的结果对象，但通常不应当并发抢同一个读取迭代。如果业务提前退出，则余批不会自动解码，部分输出仍可能已被外部系统消费；本页报告的取消不替业务回滚这些下游动作。

取消后，已读出的批不会从浏览器缓存或本地变量中凭空抹去。但本轮已经无法再通过该句柄读取剩余结果或取得正常结束的页脚。若服务先拿到带请求号的中断错误，它应把该具体失败传给调用者，随后关闭不会把它覆盖成通称取消。正常完成时则保留已发布的计数与比较关系；上下文退出只是回收入口。界面若显示范围数字，还需正确标注等于或大于等于，不把可达上限伪装成精确行数。

<figure class="wiki-viz" data-viz="lancedb-result-handles-state" data-kind="collection-state" data-title="结果当前持有：数据批次、生产者和终态各是一格"></figure>

## 数据怎样保持原样或离开

在业务真正收到某批之前，它只是来源流将来可能产出的数组。读出的 `RecordBatch` 先交给调用者，Python 再确认有没有别的批次，并在返回方向分清结束。该页脚不会修改已交出的批，计数也不从调用者的列表推算。后到批次仅被单独返回，不会改写对外已持有的行；取值与合并由业务或结果终端完成。只有原生观察确定无下一批时，总数关系才通过 Python 对象暴露出来，调用者才可据此更新显示和流程状态。退出作用域时若已完成，已有结论保留。若还未完成，流来源、未消费的余批和最终页脚需要一起清理，但不能凭清理标记虚构已收到的行或较早的失败。把元数据同步给外部只能使用已经获得的结果，不能把管理器的退出当作额外等待全量完成的开关。

## 关键取舍

- **先传数据，再传终态。** `metadata()` 读已有状态而不推进工作，消费者保留控制权；同步和异步都应驱动到流结束才有本轮总数。调用者必须正确观察 `Pending`，不能把已经到手的尾批自动当作成功完成。
- **上限能结束昂贵计数，但也要说明比较关系。** 请求给的数是结构上的界限，关系是依据该界限发布的结论。向用户呈现“至少”时不能把大于等于说成精确值，剩余精确数不受承诺。
- **兼容 reader 有助适配，也限制丰富元数据。** 构建器可以沿历史或回退路径执行，包装仍给同一种序列消费入口；但重排、混合、远端与特殊路由不是都能由原生查询承诺总数。对支持的形状作出尽快拒绝，比在结束时凭空合成更可靠。

## 边界与常见误解

- **不是后台提前完成总数、`metadata()` 再阻塞等待它。** 本地 `metadata()` 在没有 Python 记录的结论时同步抛出 `MetadataPending`；真正等待的入口是继续拉取余批或调用 `finish()`，它们都会消耗余下流。就绪后读结果没有探索式重新计数。
- **不是已返回多少行就等于总数。** 条件过滤、offset、limit 与 batch 大小互不替代。计数用可见的不同行，达到请求上限可能给出 `gte`。测试还显示可以有一行结果而总数是三条，以及空页仍产出完整总数。
- **不是 `total_hits=None` 就必然代表取消。** 未请求跟踪或只是 reader 回退，正常结束后也可以是 `None`；待定发生在原句柄结束前，取消则是主动关闭或未结束的读取被丢弃。原生读取层抛弃待定 Future 后会释放执行，Python 的显式 `close` 还会先写取消标记。
- **不是只包装了 Python Arrow reader。** 原生 `QueryResultReader`、一旦写入的 `OnceLock` 终态和底层 `QueryResult` 衔接，流读与元数据句柄分权。Python 的非阻塞 `metadata` 仅此义，不意味着整个查询网络通信或所有数据读取没有等待。
- **不是 `to_result` 对每种查询形状都适用。** `_validate_result_scan` 对 fragment 选择拒绝，对向量或远端行地址等另作拒绝；远端和 namespace 下推的计数也各有检查。兼容回退与不支持计划并不等价。读到空页再读的事实，只是表示本轮交付受限，不能用它给执行是否到终点下结论。
- **不是最终结论只由客户端计数器决定。** 追加行的可见性与库的读版本、相关读取规则有关，批量求和也不能替代原生发布的关系。若要以结果核验另一计数，应当在相同快照与条件下核对，不能拿后来写入后的全表行数反推旧结果。

如果调用者在第二轮消费前退出 `with`，已收到的首批并非就消失。取消标记登记在还没有完成且尚未失败的位置，随后清流与资源。下一次读元数据应分别处理取消、待定和这次真的正常结束，不应当把取消误读成“总数是零”或“总数无从得知”。如果执行本来先抛过一个带请求信息的具体传输错误，它应被保留。页面既可能要显示进度，又须区分尚未确认与无法取得，更不能把 `gte` 当精确值。收到尾批后再触发正常退出，走向也可以不同：若终态已被正确写入，这个完成结果不应被清理操作替换。

另一个事实是来源可以提前取得一批而后人暂时不消费。此期间可以由别的协程计算页脚，但它的结果也不保证已就绪；读取度不以批存在来替代 EOF。返回数不仅看计数请求的值，还须看原生是否具备以及执行是否成功。明确显示“尚未得到”不是异常，但将失败伪装成未请求范围就会破坏后续判断。

一条批读取路径可以有多个持有点。例如原生层有 `QueryResultReader`，Python 层又有 `_native`；不需要原生句柄的对象走 `_legacy` 的结束发布。批数据不预先全部装在句柄中，重点在动态从生产者拉到批次、保留返回时的内容，然后由观察者读状态字段。这样后一条数据插进索引时不会替换前一条数组的内容；关闭批来源和清除终态也不是同一件事。

同步包装还保留了自身 `_metadata` 和 `_failure`。它面对的是异步来源时，推进和终态处理交给内层；这不是两份不同的总数，外层只转发读取。纯 Arrow reader 分支需要在本类记下代码能知道的结果，它给空元数据是明确表达“没有总数”。理解这两种持有，排查就应沿着本页的结果对象向前追到批次来源，而不是因为同名 `metadata` 去寻找一个不存在的字段。

## 源码落点

- [Python 结果、终态和取消处理](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/query_result.py)：`AsyncQueryResult`、`QueryResult`、`QueryMetadata`、`TotalHits`。
- [绑定适配](https://github.com/lancedb/lancedb/blob/main/python/src/query_result.rs)：`execute_with_metadata`、`NativeQueryResult`。
- [原生查询结果与共享终态](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/metadata.rs)：`MetadataHandle`、`QueryResultReader` 的拉取包装位于 [metadata_reader.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/query/metadata_reader.rs)。
- [结果入口与范围校验](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/query.py)：`_result_tracking`、`_validate_result_scan`、构建器的 `to_result`。
- [本地分页与上限测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_query.py)、[中断与关闭测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_remote_db.py)。

## 参考

- [Apache Arrow 批次](https://arrow.apache.org/docs/python/data.html)：表与批次数据的背景，理解为什么交出批次不等于确认 EOF。
- [PEP 492：异步迭代协议](https://peps.python.org/pep-0492/)：`StopAsyncIteration`、等待和协程取消的背景。
- [查询构建器与终端](f62-python-query-builders.md)、[混合查询](f54-execute-hybrid-two-leg-merge.md)、[版本与时间旅行](a02-version-time-travel.md)。

## 与主核 / AI 的关系

模型应用可以在流式结果到达时送入缓冲区，同时在浏览器页脚标出未知的匹配数，读完才显示精确或下界。这样做节省的是等待，不是免除读取该轮剩余数据的工作。给 AI 的检索上下文需保留所取窗口与原库条件的关系，不能把“已返回五条”写成库内仅有五条。如果不具备总数路线就应在规划阶段使用只支持已确认结果的界面，而不是在取消时猜出剩余页数。
